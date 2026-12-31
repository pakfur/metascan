"""Rewriting a storyboard forward from an edited step.

An edit is saved at once. After a short pause the shots behind it that nobody
wrote, locked or rendered are planned again around it, shots whose text changed
get new beats and lines, and prompts whose inputs changed are compiled again.
``storyboard_plan`` decides what is out of date and what must be left alone;
this module makes the calls and writes, through the ``StoryboardRunner`` that
owns it (its run lock, progress, pause and cancel points apply here too).

What an edit leaves behind is stored on the rows (``rewrite_from``, the
fingerprints), so a run that never starts, fails or is stopped loses nothing:
the board says what is out of date and "Rewrite from here" does the same work.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from metascan.core import storyboard_dialogue as talk
from metascan.core import storyboard_plan as plan
from metascan.core import storyboard_story as story
from metascan.core.gpu_guard import gpu_reserved

logger = logging.getLogger(__name__)

# How long after the last edit the work starts.
SETTLE_S = 4.0
_BUSY_POLL_S = 0.5


# (scene id, the shot after which shots may change; None = the whole scene)
Unit = Tuple[int, Optional[int]]


class _Pending:
    """Edits of one board that wait for the user to pause."""

    def __init__(self) -> None:
        self.panels: Set[int] = set()
        self.scenes: Set[int] = set()
        self.due = 0.0  # loop time
        self.task: Optional["asyncio.Task[None]"] = None


class StoryRewriter:
    def __init__(self, runner: Any) -> None:
        self._runner = runner
        self._db = runner.db
        self._pending: Dict[int, _Pending] = {}
        self._tasks: "set[asyncio.Task[None]]" = set()
        self.settle_s = SETTLE_S

    # ---- edits -------------------------------------------------------------

    def note_edit(
        self,
        storyboard_id: int,
        *,
        panel_id: Optional[int] = None,
        scene_id: Optional[int] = None,
    ) -> None:
        """Something on the board was edited. ``panel_id`` / ``scene_id`` name a
        plan step whose text changed; neither: only prompts can be stale."""
        pending = self._pending.get(storyboard_id)
        if pending is None:
            pending = self._pending[storyboard_id] = _Pending()
        if panel_id is not None:
            pending.panels.add(panel_id)
        if scene_id is not None:
            pending.scenes.add(scene_id)
        loop = asyncio.get_running_loop()
        pending.due = loop.time() + self.settle_s
        if pending.task is None:
            task = loop.create_task(self._when_settled(storyboard_id, pending))
            pending.task = task
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def rewriting(self, storyboard_id: int, automatic: bool) -> bool:
        """A rewrite of the board runs, or is about to (``automatic``: the board
        rewrites by itself)."""
        pending = self._pending.get(storyboard_id)
        waiting = pending is not None and bool(pending.panels or pending.scenes)
        return (automatic and waiting and self._runner.may_start_alone()) or any(
            r["kind"] == "rewrite" and r["storyboard_id"] == storyboard_id
            for r in self._runner.active_runs()
        )

    def drop_pending(self, storyboard_id: Optional[int] = None) -> None:
        """Forget waiting edits (a stop). What they left stays marked."""
        for sid in list(self._pending):
            if storyboard_id is None or sid == storyboard_id:
                pending = self._pending.pop(sid)
                if pending.task is not None:
                    pending.task.cancel()

    async def aclose(self) -> None:
        self._pending.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _when_settled(self, storyboard_id: int, pending: _Pending) -> None:
        loop = asyncio.get_running_loop()
        while True:
            # Edits made meanwhile push the time back; a run that holds the
            # model is waited for, and its result is what counts then.
            wait = pending.due - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
            elif self._runner.active_runs():
                await asyncio.sleep(_BUSY_POLL_S)
            else:
                break
        # From here on a new edit starts a new wait.
        if self._pending.get(storyboard_id) is pending:
            del self._pending[storyboard_id]
        try:
            await self._automatic(storyboard_id, pending)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The run has told the user; the board still says what is stale.
            logger.warning(
                "Automatic rewrite of storyboard %s stopped: %s",
                storyboard_id,
                type(exc).__name__,
            )

    async def _model_free(self) -> bool:
        """An automatic run never takes the GPU from a render or from training."""
        if gpu_reserved():
            return False
        if self._runner.get_vlm() is None or self._runner.chains_running():
            return False
        jobs = await asyncio.to_thread(
            self._db.list_generation_jobs, states=["queued", "running"], limit=1
        )
        return not jobs

    async def _automatic(self, storyboard_id: int, pending: _Pending) -> None:
        tree = await asyncio.to_thread(self._db.get_storyboard_tree, storyboard_id)
        if tree is None or not tree.get("auto_rewrite", 1):
            return
        if not self._runner.may_start_alone():
            return  # paused or stopped by the owner; the marks stay
        free = await self._model_free()
        # A board built by hand may have no outline, which beats are written from.
        if free and tree.get("outline") and (pending.panels or pending.scenes):
            units = self._units(tree, pending.panels, pending.scenes)
            unwritten = [
                p["id"]
                for s in tree["scenes"]
                if not s.get("template_id")
                for p in s["panels"]
                if p["id"] in pending.panels and self._unwritten(p)
            ]
            if units or unwritten:
                await self.rewrite(storyboard_id, units, unwritten=unwritten)
                return
        await self.refresh_prompts(storyboard_id, allow_model=free)

    @staticmethod
    def _unwritten(panel: Dict[str, Any]) -> bool:
        """A shot the user gave a text, and nothing else yet."""
        return bool(
            (panel.get("action") or "").strip()
            and not panel["beats"]
            and not panel.get("video_prompt_locked")
        )

    @staticmethod
    def _units(tree: Dict[str, Any], panels: Set[int], scenes: Set[int]) -> List[Unit]:
        """One unit for each scene with an edited step still not followed."""
        out: List[Unit] = []
        for scene in tree["scenes"]:
            if scene.get("template_id"):
                continue  # the template owns its structure
            if scene["id"] in scenes and scene.get("rewrite_from"):
                out.append((scene["id"], None))
                continue
            edited = [
                p["id"]
                for p in scene["panels"]
                if p["id"] in panels and p.get("rewrite_from")
            ]
            if edited:
                out.append((scene["id"], edited[0]))
        return out

    # ---- what the user asks for ----------------------------------------------

    async def plan_request(
        self,
        storyboard_id: int,
        *,
        panel_id: Optional[int] = None,
        scene_id: Optional[int] = None,
        scenes_after: bool = False,
    ) -> List[Unit]:
        """The units of a "rewrite from here"; ValueError when there is nothing
        it could mean."""
        tree = await asyncio.to_thread(self._db.get_storyboard_tree, storyboard_id)
        if tree is None:
            raise ValueError(f"no storyboard with id {storyboard_id}")
        if not tree.get("outline"):
            raise ValueError("rewriting needs an outline — compose one first")
        for i, scene in enumerate(tree["scenes"]):
            has_shot = any(p["id"] == panel_id for p in scene["panels"])
            if not has_shot and scene["id"] != scene_id:
                continue
            if scenes_after:
                units: List[Unit] = [
                    (s["id"], None)
                    for s in tree["scenes"][i + 1 :]
                    if s["panels"] and not s.get("template_id")
                ]
                if not units:
                    raise ValueError("no later scene has shots to rewrite")
                return units
            if scene.get("template_id"):
                raise ValueError(
                    "this scene is built from a template, which owns its shots — "
                    "rebuild the scene instead"
                )
            return [(scene["id"], panel_id if has_shot else None)]
        raise ValueError("that step is not on this storyboard")

    # ---- one shot --------------------------------------------------------------

    async def _shot(
        self, storyboard_id: int, panel_id: int
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        tree = await asyncio.to_thread(self._db.get_storyboard_tree, storyboard_id)
        for scene in (tree or {}).get("scenes") or []:
            for panel in scene["panels"]:
                if panel["id"] == panel_id:
                    return tree, panel
        raise ValueError("that shot is not on this storyboard")

    async def check_shot(
        self, storyboard_id: int, panel_id: int, only: str, replace_lines: bool
    ) -> Optional[str]:
        """What writing the shot again would cost the user, for them to confirm;
        None when nothing. ValueError when it cannot be done."""
        tree, panel = await self._shot(storyboard_id, panel_id)
        if not tree.get("outline"):
            raise ValueError("rewriting needs an outline — compose one first")
        beats = panel["beats"]
        if only == "dialogue":
            if not beats:
                raise ValueError("this shot has no beats to speak on yet")
            if not replace_lines and all(talk.kept_lines(b) for b in beats):
                raise ValueError(
                    "every beat of this shot has lines you wrote — replace them, "
                    "or clear one first"
                )
            return None
        if not (panel.get("action") or "").strip():
            raise ValueError("this shot has no text to write beats from yet")
        if any(b.get("images") for b in beats):
            return "This shot's beats have pictures. New beats start without them."
        if any(b.get("prompt_locked") for b in beats):
            return "You wrote picture prompts on this shot's beats. They will be lost."
        if panel.get("beats_source") == "user":
            return "You edited this shot's beats. They will be written again."
        return None

    async def rewrite_shot(
        self,
        storyboard_id: int,
        panel_id: int,
        only: str,
        *,
        wish: Optional[str] = None,
        replace_lines: bool = False,
    ) -> Dict[str, Any]:
        """Write one shot's beats and lines (``only="shot"``) or its lines
        (``"dialogue"``) again, as the user wishes. Its text stays, and so do lines
        the user wrote unless ``replace_lines``. Ends like ``rewrite``."""
        from metascan.core.storyboard_runner import OneShot

        runner = self._runner
        run = runner._begin_run(storyboard_id, "rewrite")
        run.careful = True
        run.one_shot = OneShot(wish, replace_lines)
        result = self._empty_result()
        result["only"] = only
        stages = ("beats", "dialogue") if only == "shot" else ("dialogue",)
        async with self._reported(run, result):
            async with runner._run_guard(run):
                vlm, sem = await runner._start_writer(run)
                _, panel = await self._shot(storyboard_id, panel_id)
                scene_id = panel["scene_id"]
                result["from"] = [{"scene_id": scene_id, "panel_id": panel_id}]
                await asyncio.to_thread(self._db.save_plan_version, scene_id, "rewrite")
                result["scene_ids"].append(scene_id)
                written = False
                try:
                    for stage in stages:
                        made, warnings, _ = await runner._run_stage(
                            stage,
                            vlm,
                            sem,
                            storyboard_id,
                            None,
                            [panel_id],
                            False,
                            run,
                        )
                        result["warnings"] += warnings
                        written = written or (stage == "beats" and made > 0)
                except BaseException:
                    if written:  # new beats, and no lines for them
                        await asyncio.to_thread(
                            self._db.set_fingerprints,
                            {panel_id: {"beats_input_hash": plan.OUTDATED}},
                        )
                    raise
                if written:
                    result["beats"] = 1
                    if wish:
                        # A render would write them again from the take before
                        # them, without the wish.
                        await asyncio.to_thread(
                            self._db.set_fingerprints,
                            {panel_id: {"beats_take": plan.KEEP_BEATS}},
                        )
        await self.refresh_prompts(storyboard_id, allow_model=True)
        return result

    # ---- a changed story ---------------------------------------------------------

    async def follow_plan(
        self, storyboard_id: int, scene_ids: Optional[Sequence[int]] = None
    ) -> List[Dict[str, Any]]:
        """What following the story as it is now would do to each scene that does
        not, or to ``scene_ids``: how many shots may be written again, how many of
        those are filmed, and which are kept and why. A template owns its scene's
        shots, so those are never rewritten."""
        tree = await asyncio.to_thread(self._db.get_storyboard_tree, storyboard_id)
        if tree is None:
            raise ValueError(f"no storyboard with id {storyboard_id}")
        if not tree.get("outline"):
            raise ValueError("rewriting needs an outline — compose one first")
        unknown = set(scene_ids or ()) - {s["id"] for s in tree["scenes"]}
        if unknown:
            raise ValueError("a scene is not on this storyboard")
        rendering = await self._rendering(
            storyboard_id, [p["id"] for s in tree["scenes"] for p in s["panels"]]
        )
        out: List[Dict[str, Any]] = []
        for scene in tree["scenes"]:
            if (
                scene["id"] not in scene_ids
                if scene_ids is not None
                else not scene.get("story_from")
            ):
                continue
            template = bool(scene.get("template_id"))
            kept: List[Dict[str, Any]] = []
            shots = filmed = 0
            for panel in scene["panels"]:
                reason = (
                    "template" if template else plan.shot_kept(panel, rendering, True)
                )
                if reason is not None:
                    kept.append({"panel_id": panel["id"], "reason": reason})
                    continue
                shots += 1
                filmed += bool(panel.get("videos"))
            out.append(
                {
                    "scene_id": scene["id"],
                    "name": scene["name"],
                    "template": template,
                    "shots": shots,
                    "filmed": filmed,
                    "kept": kept,
                }
            )
        return out

    async def leave_scenes(self, storyboard_id: int, scene_ids: Sequence[int]) -> None:
        """The user keeps these scenes as they are: they count as following the
        story as it is now."""
        await self.follow_plan(storyboard_id, scene_ids)  # they are on this board
        tree = await asyncio.to_thread(self._db.get_storyboard_tree, storyboard_id)
        if tree is None:
            return
        for scene_id in scene_ids:
            await asyncio.to_thread(
                self._db.set_story_followed, scene_id, plan.story_of(tree)
            )

    # ---- the run ------------------------------------------------------------------

    @staticmethod
    def _empty_result() -> Dict[str, Any]:
        return {
            "shots": 0,
            "beats": 0,
            "kept": [],
            "scene_ids": [],
            "ends_differently": None,
            "warnings": [],
            "from": [],
            "scenes_after": False,
            "only": None,
            "follow_story": False,
        }

    @contextlib.asynccontextmanager
    async def _reported(self, run: Any, result: Dict[str, Any]) -> Any:
        """A tracked run that ends with exactly one of ``rewrite_complete`` and
        ``rewrite_error``."""
        runner = self._runner
        sid = run.storyboard_id
        try:
            try:
                yield
            except Exception as exc:
                runner._emit(
                    "storyboard",
                    "rewrite_error",
                    {"storyboard_id": sid, "error": str(exc)},
                )
                raise
            runner._emit(
                "storyboard", "rewrite_complete", {"storyboard_id": sid, **result}
            )
        finally:
            runner._end_run(run)

    async def rewrite(
        self,
        storyboard_id: int,
        units: List[Unit],
        *,
        include_rendered: bool = False,
        scenes_after: bool = False,
        unwritten: Sequence[int] = (),
        follow_story: bool = False,
    ) -> Dict[str, Any]:
        """Plan the units again, then beats, lines and prompts of what changed.
        ``scenes_after``: the units are whole scenes that follow a changed one.
        ``follow_story``: they are whole scenes, in board order, to bring in line
        with the premise and outline as they are now.
        ``unwritten``: new shots, which get their first beats and lines."""
        runner = self._runner
        run = runner._begin_run(storyboard_id, "rewrite")
        run.careful = True
        result = self._empty_result()
        result["from"] = [{"scene_id": s, "panel_id": p} for s, p in units]
        result["scenes_after"] = scenes_after
        result["follow_story"] = follow_story
        async with self._reported(run, result):
            async with runner._run_guard(run):
                vlm, sem = await runner._start_writer(run)
                rebeat: List[int] = []
                changed: Set[int] = set()  # scenes with new text
                for n, (scene_id, after_shot) in enumerate(units):
                    runner._story_progress(run, "replan", n, len(units))
                    rebeat += await self._replan(
                        run,
                        vlm,
                        storyboard_id,
                        scene_id,
                        after_shot,
                        include_rendered,
                        scenes_after,
                        result,
                        follow_story,
                        changed,
                    )
                rebeat += await self._still_unwritten(storyboard_id, unwritten)
                if rebeat:
                    for stage in ("beats", "dialogue"):
                        _, warnings, _ = await runner._run_stage(
                            stage,
                            vlm,
                            sem,
                            storyboard_id,
                            None,
                            rebeat,
                            False,
                            run,
                        )
                        result["warnings"] += warnings
                    result["beats"] = len(rebeat)
        await self.refresh_prompts(storyboard_id, allow_model=True)
        return result

    async def _still_unwritten(
        self, storyboard_id: int, panel_ids: Sequence[int]
    ) -> List[int]:
        if not panel_ids:
            return []
        tree = await asyncio.to_thread(self._db.get_storyboard_tree, storyboard_id)
        return [
            p["id"]
            for s in (tree or {}).get("scenes") or []
            for p in s["panels"]
            if p["id"] in panel_ids and self._unwritten(p)
        ]

    async def _replan(
        self,
        run: Any,
        vlm: Any,
        storyboard_id: int,
        scene_id: int,
        after_shot: Optional[int],
        include_rendered: bool,
        after_rewrite: bool,
        result: Dict[str, Any],
        follow_story: bool = False,
        changed_scenes: Optional[Set[int]] = None,
    ) -> List[int]:
        """Rewrite one scene's open shots, all of them or those after
        ``after_shot``; returns the shots that need new beats.
        ``changed_scenes`` collects the scenes that got new text."""
        runner = self._runner
        tree = await asyncio.to_thread(self._db.get_storyboard_tree, storyboard_id)
        at, scene = next(
            (
                (i, s)
                for i, s in enumerate((tree or {}).get("scenes") or [])
                if s["id"] == scene_id
            ),
            (0, None),
        )
        if tree is None or scene is None:
            return []
        if follow_story:
            before = tree["scenes"][at - 1]["id"] if at else None
            after_rewrite = before in (changed_scenes or set())
        panels = scene["panels"]
        start = 0
        if after_shot is not None:
            ids = [p["id"] for p in panels]
            if after_shot not in ids:
                return []  # deleted meanwhile
            start = ids.index(after_shot) + 1
        rendering = await self._rendering(storyboard_id, [p["id"] for p in panels])
        numbers: List[int] = []
        for i, panel in enumerate(panels[start:], start + 1):
            reason = plan.shot_kept(panel, rendering, include_rendered)
            if reason is None:
                numbers.append(i)
            else:
                result["kept"].append({"panel_id": panel["id"], "reason": reason})
        with_brief = (after_rewrite or follow_story) and not scene.get("plan_locked")

        brief: Optional[str] = None
        changes: Dict[int, Dict[str, Any]] = {}
        if numbers:
            (brief, changes), warnings = await runner._generate_validated(
                vlm,
                run,
                f"rewrite (scene {scene_id})",
                lambda raw: plan.validate_replan(raw, scene, numbers, with_brief),
                lint=lambda res: plan.lint_replan(scene, res[1]),
                system_prompt=story.STORY_REPLAN_SYSTEM,
                user_prompt=plan.build_replan_user_prompt(
                    tree,
                    scene,
                    numbers,
                    with_brief=with_brief,
                    after_rewrite=after_rewrite,
                    follow_story=follow_story,
                ),
                grammar=plan.replan_grammar(numbers, with_brief),
                temperature=0.5,
                max_tokens=400 + 350 * len(numbers),
                timeout=300.0,
            )
            result["warnings"] += [f"scene {scene_id}: {w}" for w in warnings]

        edited = {
            p["id"]: plan.plan_of(p)
            for i, p in enumerate(panels)
            if p.get("rewrite_from") and (i < start or p.get("plan_locked"))
        }
        scene_edited = scene.get("rewrite_from") is not None and start == 0
        owed_before = any(p.get("beats_input_hash") == plan.OUTDATED for p in panels)
        if not (changes or brief or edited or scene_edited or owed_before):
            if follow_story:
                await asyncio.to_thread(
                    self._db.set_story_followed, scene_id, plan.story_of(tree)
                )
            return []
        await asyncio.to_thread(self._db.save_plan_version, scene_id, "rewrite")
        written = set(
            await asyncio.to_thread(
                self._db.apply_plan,
                scene_id,
                shots={
                    panels[n - 1]["id"]: (plan.plan_of(panels[n - 1]), new)
                    for n, new in changes.items()
                },
                followed=edited,
                brief=(scene.get("brief"), brief) if brief else None,
                scene_followed=plan.scene_plan_of(scene) if scene_edited else None,
            )
        )
        if follow_story:
            await asyncio.to_thread(
                self._db.set_story_followed, scene_id, plan.story_of(tree)
            )
        if changed_scenes is not None and (written or brief):
            changed_scenes.add(scene_id)
        result["shots"] += len(written)
        result["scene_ids"].append(scene_id)

        # A shot that still works for the changed story: its beats do too. Not
        # after a scene edit, where the place or mood they show may be another.
        now = await asyncio.to_thread(self._db.get_storyboard_tree, storyboard_id)
        now_scene = next(
            (s for s in (now or {}).get("scenes") or [] if s["id"] == scene_id), None
        )
        if now is None or now_scene is None:
            return []
        open_ids = {panels[n - 1]["id"] for n in numbers}
        after_ids = {p["id"] for p in panels[start:]}
        rebeat: List[int] = []
        still_good: Dict[int, Dict[str, str]] = {}
        for panel in now_scene["panels"]:
            pid = panel["id"]
            if not panel["beats"]:
                continue
            changed = pid in written or (pid in open_ids and scene_edited)
            stale = plan.beats_stale(now, now_scene, panel)
            # A locked shot keeps its text, but its beats start from the end of
            # the shot before. Beats of a filmed shot stay as they were filmed.
            held = (
                bool(panel.get("plan_locked"))
                and pid in after_ids
                and pid not in rendering
                and not panel.get("videos")
            )
            # An earlier rewrite was stopped before it reached these beats.
            owed = panel.get("beats_input_hash") == plan.OUTDATED
            if changed or (stale and (pid in edited or held or owed)):
                reason = plan.beats_kept(panel)
                if reason is None:
                    rebeat.append(pid)
                else:
                    result["kept"].append({"panel_id": pid, "reason": reason})
            elif pid in open_ids and stale:
                still_good[pid] = {
                    "beats_input_hash": plan.beats_hash(now, now_scene, panel)
                }
        marks = {
            **still_good,
            **{pid: {"beats_input_hash": plan.OUTDATED} for pid in rebeat},
        }
        if marks:
            await asyncio.to_thread(self._db.set_fingerprints, marks)

        # Only the last shot decides what the next scene starts from.
        last = now_scene["panels"][-1]
        was = plan.parse_plan(panels[-1].get("rewrite_from"))
        if any(s["panels"] for s in tree["scenes"][at + 1 :]) and not (
            after_rewrite or follow_story
        ):
            old = was if was else plan.plan_of(panels[-1])
            if any((old.get(k) or None) != (last.get(k) or None) for k in _ENDING):
                result["ends_differently"] = scene_id
        return rebeat

    async def _rendering(self, storyboard_id: int, panel_ids: List[int]) -> Set[int]:
        """Shots with a clip queued, running or waiting for the one before."""
        out = set(self._runner.waiting_video_panels(storyboard_id))
        if panel_ids:
            jobs = await asyncio.to_thread(
                self._db.list_generation_jobs,
                states=["queued", "running"],
                panel_ids=panel_ids,
                limit=10000,
            )
            out.update(j["panel_id"] for j in jobs)
        return out

    # ---- prompts -------------------------------------------------------------

    async def refresh_prompts(
        self,
        storyboard_id: int,
        *,
        allow_model: bool,
        panel_ids: Optional[Set[int]] = None,
    ) -> None:
        """Compile again the unlocked prompts that are out of date. One whose
        sound still holds needs no model; the others wait when it is not free."""
        tree = await asyncio.to_thread(self._db.get_storyboard_tree, storyboard_id)
        if tree is None or tree.get("video_target") != "minimax":
            return
        stale = [
            panel["id"]
            for scene in tree["scenes"]
            for panel in scene["panels"]
            if (panel_ids is None or panel["id"] in panel_ids)
            and not panel.get("video_prompt_locked")
            and plan.prompt_stale(tree, scene, panel)
            and (allow_model or plan.kept_sound(scene, panel) is not None)
        ]
        if stale:
            await self._runner.compile_video(
                storyboard_id, panel_ids=stale, reuse_sound=True
            )


_ENDING = ("action", "end_state")
