"""Update film: bring every clip in line with the board in one action.

``plan`` says which shots need filming, why, and what stands in the way of each.
``update`` then writes the beats and lines a shot lacks, compiles the prompts that
are missing or out of date, and hands the shots that can be filmed to
``StoryboardRunner.generate_video``. A shot that cannot be filmed is reported and
does not stop the others. Nothing here starts by itself: the user asks for it.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Set, Tuple

from metascan.core import clip_joins as joins
from metascan.core import storyboard_film as film
from metascan.core import storyboard_plan as plan

logger = logging.getLogger(__name__)

_POLL_S = 0.5

_Placed = Tuple[Dict[str, Any], Dict[str, Any]]


class _Update:
    """One Update film run, from the click to the last submit."""

    def __init__(self, storyboard_id: int) -> None:
        self.storyboard_id = storyboard_id
        self.cancelled = False


def _needs_beats(tree: Dict[str, Any], panel: Dict[str, Any]) -> bool:
    """A shot whose beats the model can write. Without an outline, or with a
    prompt the user wrote, the shot is filmed from what it has."""
    return bool(
        not panel.get("beats")
        and not panel.get("video_prompt_locked")
        and (panel.get("action") or "").strip()
        and tree.get("outline")
    )


class FilmUpdater:
    def __init__(self, runner: Any) -> None:
        self._runner = runner
        self._db = runner.db
        self._updates: List[_Update] = []
        self.poll_s = _POLL_S

    def updating(self, storyboard_id: int) -> bool:
        return any(u.storyboard_id == storyboard_id for u in self._updates)

    def cancel(self, storyboard_id: Optional[int] = None) -> int:
        """Stop the updates, and what they are writing now."""
        hit = [
            u
            for u in self._updates
            if storyboard_id is None or u.storyboard_id == storyboard_id
        ]
        for update in hit:
            update.cancelled = True
            for run in self._runner._runs:
                if run.storyboard_id == update.storyboard_id:
                    run.cancelled = True
        return len(hit)

    # ---- what needs filming ------------------------------------------------

    async def _tree(self, storyboard_id: int) -> Dict[str, Any]:
        from metascan.core.storyboard_runner import StoryboardError

        tree = await asyncio.to_thread(self._db.get_storyboard_tree, storyboard_id)
        if tree is None:
            raise StoryboardError(f"no storyboard with id {storyboard_id}")
        result: Dict[str, Any] = tree
        return result

    async def plan(
        self,
        storyboard_id: int,
        panel_ids: Optional[Set[int]] = None,
        confirm: bool = False,
        again: bool = False,
    ) -> Dict[str, Any]:
        """``{"problem", "shots": [{panel_id, number, state, reason, blockers,
        own_prompt}]}`` in board order, for the shots that need filming.

        ``problem`` stops the whole board (no workflow). ``own_prompt``: its
        prompt was written by the user for an older version of the story, which
        needs ``confirm``. ``panel_ids`` limits the shots; ``again`` takes those
        whose clip is up to date too."""
        tree = await self._tree(storyboard_id)
        shots, problem = await self._plan(tree, panel_ids, confirm, again)
        return {"problem": problem, "shots": shots}

    async def _plan(
        self,
        tree: Dict[str, Any],
        panel_ids: Optional[Set[int]],
        confirm: bool,
        again: bool,
        written: bool = False,
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """``written``: beats and prompts were written; what lacks one now has
        failed."""
        runner = self._runner
        placed: List[_Placed] = [(s, p) for s in tree["scenes"] for p in s["panels"]]
        films = film.film_states(tree)
        busy = await runner.rewriter._rendering(
            tree["id"], [p["id"] for _, p in placed]
        )
        problem: Optional[str] = None
        bindings: Any = None
        try:
            bindings = await runner._video_bindings(tree)
        except (RuntimeError, ValueError) as exc:
            problem = str(exc)

        shots: List[Dict[str, Any]] = []
        chosen: Set[int] = set()  # needs filming, asked for or not
        going: Set[int] = set()  # and can be filmed
        for i, (scene, panel) in enumerate(placed):
            pid = panel["id"]
            state = films[pid]
            previous = joins.board_join(tree, scene, panel).previous
            before = previous["id"] if previous is not None else None
            reason = state.reason
            if pid in busy or (panel_ids is not None and pid not in panel_ids):
                continue
            if state.state == film.UP_TO_DATE:
                if before in chosen:
                    # Its clip will start from another one.
                    reason = (
                        f"It continues from shot {films[before].number}, "
                        "which will be filmed again."
                    )
                elif panel_ids is None or not again:
                    continue
            chosen.add(pid)
            blockers: List[str] = []
            own_prompt = bool(
                panel.get("video_prompt_locked")
                and plan.prompt_stale(tree, scene, panel)
            )
            if bindings is not None:
                blockers = self._writing_problems(tree, scene, panel, written)
                if own_prompt and not confirm:
                    blockers.append(
                        "you wrote its prompt for an older version of the story"
                    )
                if before in busy:
                    blockers.append(
                        f"it continues from shot {films[before].number}, which is "
                        "being filmed"
                    )
                elif before in chosen and before not in going:
                    blockers.append(
                        f"it continues from shot {films[before].number}, which "
                        "cannot be filmed"
                    )
                else:
                    blockers += runner._shot_problems(
                        tree,
                        scene,
                        panel,
                        placed[i - 1][1] if i else None,
                        bindings,
                        going,
                    )
                if not blockers:
                    going.add(pid)
            shots.append(
                {
                    "panel_id": pid,
                    "number": state.number,
                    "state": state.state,
                    "reason": reason,
                    "blockers": blockers,
                    "own_prompt": own_prompt,
                }
            )
        return shots, problem

    def _writing_problems(
        self,
        tree: Dict[str, Any],
        scene: Dict[str, Any],
        panel: Dict[str, Any],
        written: bool,
    ) -> List[str]:
        """Why a shot's text cannot be written ([] when it can, or is)."""
        has_prompt = bool((panel.get("video_prompt") or "").strip())
        if has_prompt and not self._runner._must_compile(tree, scene, panel):
            return []
        if not panel.get("beats") and not (panel.get("action") or "").strip():
            return ["it has no text yet"]
        if written:
            why = "; ".join(panel.get("video_prompt_warnings") or [])
            return ["its prompt could not be written" + (f": {why}" if why else "")]
        if self._runner.get_vlm() is None and (
            _needs_beats(tree, panel) or plan.kept_sound(scene, panel) is None
        ):
            return ["no language model is set up to write its prompt"]
        return []

    # ---- the run -----------------------------------------------------------

    async def update(
        self,
        storyboard_id: int,
        panel_ids: Optional[List[int]] = None,
        confirm: bool = False,
        again: bool = False,
    ) -> Dict[str, Any]:
        """Write what is missing, then film. Ends with exactly one of
        ``film_update_complete`` and ``film_update_error``. ``confirm``: film
        prompts the user wrote for an older version of the story as they are.
        ``again``: film the shots of ``panel_ids`` even if they are up to date."""
        from metascan.core.storyboard_runner import StoryboardError

        if self.updating(storyboard_id):
            raise StoryboardError("the film is already being updated")
        update = _Update(storyboard_id)
        self._updates.append(update)
        try:
            result = await self._update(
                update,
                set(panel_ids) if panel_ids is not None else None,
                confirm,
                again,
            )
        except Exception as exc:
            self._emit("film_update_error", storyboard_id, error=str(exc))
            raise
        finally:
            self._updates.remove(update)
        self._emit("film_update_complete", storyboard_id, **result)
        return result

    def _emit(self, event: str, storyboard_id: int, **data: Any) -> None:
        self._runner._emit(
            "storyboard", event, {"storyboard_id": storyboard_id, **data}
        )

    async def _update(
        self,
        update: _Update,
        panel_ids: Optional[Set[int]],
        confirm: bool,
        again: bool,
    ) -> Dict[str, Any]:
        from metascan.core.storyboard_runner import StoryboardError

        runner = self._runner
        sid = update.storyboard_id
        await self._wait_for_writing(update)
        tree = await self._tree(sid)
        shots, problem = await self._plan(tree, panel_ids, confirm, again)
        if problem is not None:
            raise StoryboardError(problem)
        asked = {s["panel_id"] for s in shots}

        wanted = {s["panel_id"] for s in shots if not s["blockers"]}
        beatless = [
            p["id"]
            for s in tree["scenes"]
            for p in s["panels"]
            if p["id"] in wanted and _needs_beats(tree, p)
        ]
        if beatless:
            self._emit("film_update_progress", sid, step="beats", shots=beatless)
            await self._wait_for_gpu(update)
            await runner.compose_story(
                sid, stages=("beats", "dialogue"), panel_ids=beatless
            )
            self._check(update)
            tree = await self._tree(sid)

        unwritten = [
            (s, p)
            for s in tree["scenes"]
            for p in s["panels"]
            if p["id"] in wanted
            and (
                not (p.get("video_prompt") or "").strip()
                or runner._must_compile(tree, s, p)
            )
        ]
        if unwritten:
            ids = [p["id"] for _, p in unwritten]
            self._emit("film_update_progress", sid, step="prompts", shots=ids)
            if any(plan.kept_sound(s, p) is None for s, p in unwritten):
                await self._wait_for_gpu(update)
            await runner.compile_video(sid, panel_ids=ids, reuse_sound=True)
            self._check(update)

        # An edit made meanwhile is written first as well.
        await self._wait_for_writing(update)
        tree = await self._tree(sid)
        shots, problem = await self._plan(tree, asked, confirm, again, True)
        if problem is not None:
            raise StoryboardError(problem)
        ready = [s["panel_id"] for s in shots if not s["blockers"]]
        skipped = [
            {"panel_id": s["panel_id"], "error": "; ".join(s["blockers"])}
            for s in shots
            if s["blockers"]
        ]
        result: Dict[str, Any] = {"jobs": [], "waiting": [], "skipped": skipped}
        if ready:
            self._emit("film_update_progress", sid, step="filming", shots=ready)
            made = await runner.generate_video(
                sid, panel_ids=ready, confirm=confirm, replace_pick=True
            )
            result["jobs"] = made["jobs"]
            result["waiting"] = made.get("waiting") or []
            result["skipped"] = skipped + made["skipped"]
            if update.cancelled:
                await runner.cancel(sid)  # stopped while the shots were handed over
        self._check(update)
        return result

    @staticmethod
    def _check(update: _Update) -> None:
        from metascan.core.storyboard_runner import RunCancelled

        if update.cancelled:
            raise RunCancelled()

    async def _wait_for_writing(self, update: _Update) -> None:
        """Let a rewrite that follows the last edit, and any other run, finish."""
        runner = self._runner
        while True:
            self._check(update)
            tree = await self._tree(update.storyboard_id)
            if not runner.active_runs() and not runner.rewriter.rewriting(
                update.storyboard_id, bool(tree.get("auto_rewrite"))
            ):
                return
            await asyncio.sleep(self.poll_s)

    async def _wait_for_gpu(self, update: _Update) -> None:
        """The model that writes and the one that renders do not fit side by
        side: clips already under way come first."""
        runner = self._runner
        while await asyncio.to_thread(
            self._db.list_generation_jobs, states=["queued", "running"], limit=1
        ):
            self._check(update)
            await asyncio.sleep(self.poll_s)
        self._check(update)
        if runner.unload_vlm_during_generation:
            await runner.comfy.free_memory()
