"""Storyboard orchestration: parse, synthesize, generate, ingest.

Composes VlmClient + ComfyClient + DatabaseManager. Knows nothing about
FastAPI: events go out through on_event callbacks as
(channel, event, data) tuples that the lifespan bridges onto the
multiplexed WebSocket.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import re
import shutil
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)
from uuid import uuid4

from metascan.core import clip_endings as endings
from metascan.core import clip_joins as joins
from metascan.core.clip_latents import latent_file
from metascan.core.comfy_bindings import Bindings, GenerationParams, resolve_bindings
from metascan.core.database_sqlite import infer_subject_type
from metascan.core import h3_compiler as h3
from metascan.core import ref_describe
from metascan.core import shot_templates as templates
from metascan.core import storyboard_context as context
from metascan.core import storyboard_dialogue as talk
from metascan.core import storyboard_film as film
from metascan.core import storyboard_plan as plan
from metascan.core import storyboard_story as story
from metascan.core import storyboard_wording as wording
from metascan.core.storyboard_rewrite import StoryRewriter
from metascan.core.storyboard_export import FilmExporter
from metascan.core.storyboard_update import FilmUpdater
from metascan.core.storyboard_brief import (
    beat_seed,
    bucket_dims,
    compose_brief,
    storyboard_slug,
)
from metascan.core.storyboard_parse import (
    PARSE_GRAMMAR,
    PARSE_SYSTEM_PROMPT,
    build_parse_user_prompt,
    validate_parse_response,
)
from metascan.core.storyboard_synthesis import build_render_messages, finalize_prompt
from metascan.core.video_targets import shot_cap
from metascan.core.training_archive import purge_keeping_signal
from metascan.utils.trash import remove_files_to_trash
from metascan.core.vlm_client import VlmError
from metascan.core.vlm_models import REGISTRY
from metascan.utils.clip_concat import save_last_moments
from metascan.utils.ffmpeg_utils import extract_last_frame
from metascan.utils.path_utils import to_native_path, to_posix_path

logger = logging.getLogger(__name__)

EventCb = Callable[[str, str, Dict[str, Any]], None]

# Video file suffixes recognized throughout the storyboard pipeline (matches
# Scanner.SUPPORTED_EXTENSIONS' video subset / media.py's Media.is_video /
# duplicate_detection.VIDEO_EXTENSIONS -- there's no single shared constant
# for this across the codebase, so this mirrors the existing precedent).
_VIDEO_EXTS = frozenset({".mp4", ".webm", ".mov"})

# Characters that may not appear in an expanded filename prefix (Windows
# filename rules plus path separators and control characters).
_PREFIX_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def expand_name_template(template: Optional[str]) -> Optional[str]:
    """Expand strftime tokens (%m, %d, %y, ...) in a filename-prefix
    template and sanitize the result to a single safe filename fragment.

    Returns None for a missing/blank template so callers can pass the
    result straight through as an optional job field.
    """
    if not template or not template.strip():
        return None
    expanded = datetime.now().strftime(template.strip())
    return _PREFIX_ILLEGAL.sub("-", expanded)


def _utc_now_sql() -> str:
    """UTC timestamp in SQLite's ``datetime('now')`` shape, so
    ``panels.video_compiled_at`` compares lexically against the
    ``beats.updated_at`` defaults the frontend's stale-compile chip reads."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _format_panel_issues(issues: List[Tuple[int, str]], tree: Dict[str, Any]) -> str:
    """One line per distinct reason, shots grouped -- a board-wide
    problem reads as one sentence instead of one line per shot."""
    numbers = joins.shot_numbers(tree)
    grouped: Dict[str, List[int]] = {}
    for pid, reason in issues:
        grouped.setdefault(reason, []).append(numbers[pid])
    lines: List[str] = []
    for reason, shots in grouped.items():
        if len(shots) == 1:
            lines.append(f"shot {shots[0]}: {reason}")
        else:
            listed = ", ".join(str(n) for n in shots)
            lines.append(f"{len(shots)} shots ({listed}): {reason}")
    return "\n".join(lines)


def _first_beat_keeper(panel: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The keeper image of the shot's first beat (lowest sort_order) --
    the resolution of video_anchor='keeper' since keyframes moved to
    beats. None when there is no beat or no keeper."""
    beats = panel.get("beats") or []
    if not beats:
        return None
    first = beats[0]  # tree orders beats by sort_order, id
    image_id = first.get("selected_image_id")
    if image_id is None:
        return None
    images: List[Dict[str, Any]] = first.get("images") or []
    for img in images:
        if img.get("id") == image_id:
            return img
    return None


def _is_video_file(path: str) -> bool:
    return Path(path).suffix.lower() in _VIDEO_EXTS


class StoryboardError(RuntimeError):
    """A storyboard operation could not be completed."""


class ConfirmRequiredError(StoryboardError):
    """A destructive operation needs explicit confirmation from the caller."""


class RunCancelled(StoryboardError):
    """The owner stopped the run at a cancel point (between beats or panels).
    The terminal ``*_error`` event carries its text, ``cancelled``."""

    def __init__(self) -> None:
        super().__init__("cancelled")


# How often a chain re-reads the job it waits for, in case its event was lost.
_TAKE_POLL_S = 30.0
# How often a chain looks whether ComfyUI is idle, to use the GPU for a reading.
_IDLE_POLL_S = 2.0


class _VideoChain:
    """Continued shots that wait for one another's takes."""

    __slots__ = ("storyboard_id", "waiting", "cancelled", "task", "run", "versioned")

    def __init__(self, storyboard_id: int, waiting: List[int]) -> None:
        self.storyboard_id = storyboard_id
        self.waiting = waiting  # panel ids not submitted yet, in order
        self.cancelled = False
        self.task: Optional["asyncio.Task[None]"] = None
        self.run: Optional["_Run"] = None  # writing the next shot's beats
        self.versioned: Set[int] = set()  # scenes saved before that


async def _nothing_to_wait_for() -> None:
    return None


@dataclass(frozen=True)
class OneShot:
    """What the user asks for when they have one shot written again."""

    wish: Optional[str] = None
    replace_lines: bool = False  # their own lines too


class _Run:
    """One tracked synthesis, compile or compose run (Background activity)."""

    __slots__ = (
        "storyboard_id",
        "kind",
        "done",
        "total",
        "cancelled",
        "calls",
        "holds_lock",
        "relock",
        "reensure",
        "careful",
        "one_shot",
    )

    def __init__(self, storyboard_id: int, kind: str) -> None:
        self.storyboard_id = storyboard_id
        self.kind = kind
        self.done = 0
        self.total = 0
        self.cancelled = False
        self.calls = 0  # VLM calls in flight
        self.holds_lock = False  # holds the runner's _synth_lock
        self.relock = asyncio.Lock()  # serialises re-taking it after a pause
        # Brings the run's VLM back after a pause (resume may have unloaded it).
        self.reensure: Optional[Callable[[], Awaitable[None]]] = None
        # Not confirmed by the user: never replaces beats edited meanwhile.
        self.careful = False
        self.one_shot: Optional[OneShot] = None


def _replaces_everything(scenes: Sequence[Dict[str, Any]]) -> str:
    """What writing all scenes again costs, for the user to agree to."""
    shots = [p for s in scenes for p in s["panels"]]
    clips = sum(len(p.get("videos") or []) for p in shots)
    pictures = sum(
        len(b.get("images") or []) for p in shots for b in p.get("beats") or []
    )

    def count(n: int, noun: str) -> str:
        return f"{n} {noun}{'' if n == 1 else 's'}"

    gone = [count(n, x) for n, x in ((clips, "clip"), (pictures, "picture")) if n]
    text = (
        f"This deletes {count(len(scenes), 'scene')} and "
        f"{count(len(shots), 'shot')}, also text you wrote, and writes new ones."
    )
    return f"{text} {' and '.join(gone)} will move to the trash." if gone else text


class StoryboardRunner:
    """Orchestrates the storyboard lifecycle: parse -> synthesize -> generate.

    ``db`` and ``comfy`` are typed ``Any`` — runtime duck-typing, mirroring
    ``ComfyClient``'s ``db: Any``. ``get_vlm`` is called fresh at every use
    site (never cached) so the caller can swap/tear down the VlmClient
    between calls without this object going stale.
    """

    def __init__(
        self,
        db: Any,
        comfy: Any,
        get_vlm: Callable[[], Optional[Any]],
        output_root: Path,
        unload_vlm_during_generation: bool = True,
        get_all_vlms: Optional[Callable[[], List[Any]]] = None,
    ) -> None:
        self.db = db
        self.comfy = comfy
        # The general-role client; ``get_all_vlms`` lists every distinct
        # VLM client (writer and general) so unloading frees them all.
        self.get_vlm = get_vlm
        self.get_all_vlms = get_all_vlms
        self.output_root = Path(output_root)
        self.unload_vlm_during_generation = unload_vlm_during_generation
        self._listeners: List[EventCb] = []
        # Output-ingest tasks spawned by handle_job_event. A bare
        # asyncio.create_task result is only weakly referenced by the event
        # loop and can be garbage-collected mid-flight -- holding a strong
        # reference here (and self-evicting once done) keeps them alive
        # until aclose() drains them. Mirrors ComfyClient._collect_tasks.
        self._ingest_tasks: "set[asyncio.Task[None]]" = set()
        # One synthesis run at a time -- a second concurrent run against
        # the same (or another) storyboard would double-write prompts if
        # interleaved with itself; simplest safe answer is a single lock.
        self._synth_lock = asyncio.Lock()
        # Runs are serialised by _run_lock, which a paused run keeps. A run
        # holds _synth_lock (the VLM-unload exclusion generate() relies on)
        # except while it waits out a pause with no VLM call in flight: an
        # owner's generate() must never wait on a paused background run.
        self._run_lock = asyncio.Lock()
        # Guards the folder-ensure read-check-create-update sequence in
        # generate(). Two concurrent generate() calls for the same
        # storyboard would otherwise both observe folder_id is None, both
        # create a folder (distinct uuid4 ids, so no DB collision), and
        # race the update_storyboard(folder_id=...) write -- the loser's
        # folder becomes a permanent orphan nothing ever references again.
        # Folder creation is rare (once per storyboard's lifetime), so one
        # runner-wide lock is fine; a per-storyboard lock map would be
        # over-engineering for this.
        self._folder_lock = asyncio.Lock()
        self._chains: List[_VideoChain] = []
        # job id -> resolved with its new panel_videos id, or None.
        self._take_waiters: Dict[int, "asyncio.Future[Optional[int]]"] = {}
        # Runs of synthesize / compile_video / compose_story, from the call
        # to its end (queued behind _synth_lock included). The Storyboard
        # background process reads them and injects the pause gate; this
        # module never imports backend.
        self._runs: List[_Run] = []
        self.wait_unpaused: Callable[[], Awaitable[None]] = _nothing_to_wait_for
        self.on_runs_changed: Callable[[], None] = lambda: None
        self.is_paused: Callable[[], bool] = lambda: False
        # Whether a run nobody asked for may start (not while paused or stopped).
        self.may_start_alone: Callable[[], bool] = lambda: True
        self.rewriter = StoryRewriter(self)
        self.updater = FilmUpdater(self)
        self.exporter = FilmExporter(self)

    def note_edit(
        self,
        storyboard_id: int,
        *,
        panel_id: Optional[int] = None,
        scene_id: Optional[int] = None,
    ) -> None:
        """The user edited the board (see ``StoryRewriter.note_edit``)."""
        self.rewriter.note_edit(storyboard_id, panel_id=panel_id, scene_id=scene_id)

    def busy(self) -> bool:
        """A run, or continued shots that wait for the clip before them."""
        return bool(self._runs) or self.chains_running()

    # ---- run tracking ----------------------------------------------------

    def active_runs(self) -> List[Dict[str, Any]]:
        return [
            {
                "storyboard_id": r.storyboard_id,
                "kind": r.kind,
                "done": r.done,
                "total": r.total,
            }
            for r in list(self._runs)
        ]

    def cancel_runs(self, storyboard_id: Optional[int] = None) -> int:
        """Ask the runs (of one storyboard, or all) to stop at their next cancel
        point. Synchronous, so a stop cannot be outrun by a gate opening."""
        hit = 0
        self.rewriter.drop_pending(storyboard_id)
        for r in list(self._runs):
            if storyboard_id is None or r.storyboard_id == storyboard_id:
                r.cancelled = True
                hit += 1
        hit += self.updater.cancel(storyboard_id)
        hit += self.exporter.cancel(storyboard_id)
        # A continued shot must not follow a clip that is being stopped.
        for chain in self._chains:
            if storyboard_id is None or chain.storyboard_id == storyboard_id:
                chain.cancelled = True
        return hit

    def is_writing(self) -> bool:
        """True while a VLM call of a run is in flight."""
        return any(r.calls > 0 for r in list(self._runs))

    async def unload_vlms(self) -> None:
        await self._unload_vlms()

    def _begin_run(self, storyboard_id: int, kind: str) -> _Run:
        run = _Run(storyboard_id, kind)
        self._runs.append(run)
        self._runs_changed()
        return run

    def _end_run(self, run: _Run) -> None:
        if run in self._runs:
            self._runs.remove(run)
        self._runs_changed()

    def _runs_changed(self) -> None:
        try:
            self.on_runs_changed()
        except Exception:
            logger.debug("storyboard runs listener raised", exc_info=True)

    def _progress(self, run: _Run, done: int, total: int) -> None:
        run.done, run.total = done, total
        self._runs_changed()

    async def _checkpoint(self, run: _Run) -> None:
        """The cancel point: between beats and panels, never mid-call. Also
        where a pause waits: with no call of the run in flight it lets go of
        _synth_lock for the wait, then re-takes it and brings the VLM back
        (a resume may have unloaded it)."""
        if run.cancelled:
            raise RunCancelled()
        paused = self.is_paused()
        self._release_if_idle(run)
        await self.wait_unpaused()
        retaken = False
        async with run.relock:
            if not run.holds_lock:
                await self._synth_lock.acquire()
                run.holds_lock = True
                retaken = True
        if run.cancelled:
            raise RunCancelled()
        if (paused or retaken) and run.reensure is not None:
            await run.reensure()

    def _release_if_idle(self, run: _Run) -> None:
        """While paused, let go of _synth_lock once no call of the run is in
        flight. The flag flips beside the release, with no await between."""
        if self.is_paused() and run.holds_lock and run.calls == 0:
            self._synth_lock.release()
            run.holds_lock = False

    def _call_done(self, run: _Run) -> None:
        """A VLM call ended. A run that paused around it and has nobody left
        mid-call frees the lock now: its waiters may never reach another
        checkpoint (the last beats), and generate() must not hang on them."""
        run.calls -= 1
        self._release_if_idle(run)

    @contextlib.asynccontextmanager
    async def _run_guard(self, run: _Run) -> Any:
        """One run at a time, holding _synth_lock (see _checkpoint). The first
        cancel point comes before any work, so a run stopped while queued
        never reads the tree or loads the VLM."""
        async with self._run_lock:
            await self._synth_lock.acquire()
            run.holds_lock = True
            try:
                await self._checkpoint(run)
                yield
            finally:
                if run.holds_lock:
                    self._synth_lock.release()
                    run.holds_lock = False

    @staticmethod
    async def _gather_run(coros: Sequence[Any]) -> List[Any]:
        """``asyncio.gather``, except that a cancelled run takes its siblings
        down with it instead of leaving them to finish in the background."""
        tasks = [asyncio.ensure_future(c) for c in coros]
        try:
            return list(await asyncio.gather(*tasks))
        except RunCancelled:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    # ---- events ----------------------------------------------------------

    def on_event(self, cb: EventCb) -> None:
        self._listeners.append(cb)

    def _emit(self, channel: str, event: str, data: Dict[str, Any]) -> None:
        for cb in list(self._listeners):
            try:
                cb(channel, event, data)
            except Exception:
                logger.debug("storyboard event listener raised", exc_info=True)

    # ---- VLM model selection -----------------------------------------

    async def _unload_vlms(self) -> None:
        """Shut down each distinct VLM client with a model loaded, once."""
        clients: List[Any] = (
            list(self.get_all_vlms()) if self.get_all_vlms is not None else []
        )
        vlm = self.get_vlm()
        if vlm is not None and not any(c is vlm for c in clients):
            clients.insert(0, vlm)
        for c in clients:
            if c is not None and c.model_id:
                await c.shutdown()

    def _pick_vlm_model(self, vlm: Any) -> str:
        """Pick a model id to pass to ``vlm.ensure_started``.

        Prefers whatever the client already has loaded (idempotent restart
        of the same model); otherwise picks the first hardware-recommended
        ``qwen3vl-*`` gate.
        """
        from metascan.core.vlm_select import VlmSelectError, pick_vlm_model

        try:
            return pick_vlm_model(vlm)
        except VlmSelectError as e:
            raise StoryboardError(str(e)) from e

    # ---- parse -------------------------------------------------------

    async def parse(
        self, storyboard_id: int, text: str, confirm: bool = False
    ) -> Dict[str, Any]:
        vlm = self.get_vlm()
        if vlm is None:
            raise StoryboardError("no VLM client — parsing requires a VLM")

        tree = await asyncio.to_thread(self.db.get_storyboard_tree, storyboard_id)
        if tree is None:
            raise StoryboardError(f"no storyboard with id {storyboard_id}")
        if tree["scenes"] and not confirm:
            raise ConfirmRequiredError(_replaces_everything(tree["scenes"]))

        model_id = self._pick_vlm_model(vlm)
        await vlm.ensure_started(model_id)
        raw = await vlm.generate_text(
            system_prompt=PARSE_SYSTEM_PROMPT,
            user_prompt=build_parse_user_prompt(text),
            grammar=PARSE_GRAMMAR,
            temperature=0.2,
            max_tokens=4096,
            timeout=600.0,
        )
        # ParseError propagates to the caller (the route maps it to a 4xx).
        parsed = validate_parse_response(raw)

        # A confirmed re-parse is a user-accepted destructive operation:
        # the old tree's generated media is purged (files to the OS
        # trash), not released into the library -- graded images archived
        # first (purge_keeping_signal).
        purged = await asyncio.to_thread(
            purge_keeping_signal,
            self.db,
            "storyboard",
            storyboard_id,
            confirm,
            lambda thumbs: self.db.replace_storyboard_structure(
                storyboard_id, parsed, confirm, thumbs
            ),
        )
        if purged:
            await asyncio.to_thread(remove_files_to_trash, purged)
        await asyncio.to_thread(
            self.db.update_storyboard, storyboard_id, source_text=text
        )
        fresh: Optional[Dict[str, Any]] = await asyncio.to_thread(
            self.db.get_storyboard_tree, storyboard_id
        )
        if fresh is None:
            raise StoryboardError(f"storyboard {storyboard_id} vanished during parse")
        return fresh

    # ---- compose (story engine) --------------------------------------

    async def check_compose_gates(
        self,
        storyboard_id: int,
        stages: Sequence[str],
        scene_ids: Optional[List[int]],
        panel_ids: Optional[List[int]],
        confirm: bool,
    ) -> None:
        """Synchronous-shaped gate check so the route can 409 before the
        202 fire-and-forget task starts. Small TOCTOU window accepted.

        Every raise stamps ``exc._compose_stage`` with the stage the gate
        failure actually concerns, so a direct ``compose_story(...,
        stages=(...))`` call (which never enters the per-stage loop in
        ``_compose_locked`` before this gate fires) still reports the
        correct stage on the ``story_error`` event -- not the "outline"
        fallback ``compose_story`` initializes ``stage`` to.
        """
        unknown = set(stages) - set(story.STAGES)
        if unknown:
            raise StoryboardError(f"unknown stages: {', '.join(sorted(unknown))}")
        tree = await asyncio.to_thread(self.db.get_storyboard_tree, storyboard_id)
        if tree is None:
            raise StoryboardError(f"no storyboard with id {storyboard_id}")
        if "outline" in stages and not (tree.get("source_text") or "").strip():
            exc: StoryboardError = StoryboardError(
                "storyboard has no premise (source_text)"
            )
            exc._compose_stage = "outline"  # type: ignore[attr-defined]
            raise exc
        if "shots" in stages and "scenes" not in stages:
            # A bad template selection is a hard error, not a confirmable
            # one -- checked before the confirm short-circuit so
            # confirm=true can't bypass it. Skipped when the scenes stage
            # runs too ("Compose all"): it recreates every scene row with
            # template_id NULL, so the selections being validated here are
            # about to be discarded anyway.
            castable = story.castable_subjects(tree["subjects"])
            share = templates.scene_share_s(tree)
            problems: List[str] = []
            for s in tree["scenes"]:
                if scene_ids is not None and s["id"] not in scene_ids:
                    continue
                errs, _ = templates.validate_assignment(
                    s.get("template_id"), s, castable, share
                )
                problems.extend(errs)
            if problems:
                exc = StoryboardError(
                    "fix these template selections before building shots: "
                    + "; ".join(problems)
                )
                exc._compose_stage = "shots"  # type: ignore[attr-defined]
                raise exc
        if confirm:
            return
        if "scenes" in stages and tree["scenes"]:
            exc = ConfirmRequiredError(_replaces_everything(tree["scenes"]))
            exc._compose_stage = "scenes"  # type: ignore[attr-defined]
            raise exc
        if "outline" in stages and tree.get("outline"):
            exc = ConfirmRequiredError("This replaces the outline of the story.")
            exc._compose_stage = "outline"  # type: ignore[attr-defined]
            raise exc
        if "shots" in stages:
            targets = [
                s for s in tree["scenes"] if scene_ids is None or s["id"] in scene_ids
            ]
            if any(s["panels"] for s in targets):
                exc = ConfirmRequiredError(
                    "This replaces all shots there. Their clips and pictures "
                    "move to the trash."
                )
                exc._compose_stage = "shots"  # type: ignore[attr-defined]
                raise exc
        if "beats" in stages:
            target_panels = [
                p
                for s in tree["scenes"]
                if scene_ids is None or s["id"] in scene_ids
                for p in s["panels"]
                if panel_ids is None or p["id"] in panel_ids
            ]
            dirty = any(
                beat.get("images")
                or beat.get("prompt_locked")
                or talk.has_user_lines(beat)
                for p in target_panels
                for beat in (p.get("beats") or [])
            )
            if dirty:
                exc = ConfirmRequiredError(
                    "This replaces beats that have pictures, prompts or lines "
                    "you wrote. The pictures move to the trash."
                )
                exc._compose_stage = "beats"  # type: ignore[attr-defined]
                raise exc

    async def compose_story(
        self,
        storyboard_id: int,
        *,
        stages: Sequence[str] = story.STAGES,
        scene_ids: Optional[List[int]] = None,
        panel_ids: Optional[List[int]] = None,
        confirm: bool = False,
    ) -> Dict[str, int]:
        stage = "outline"
        run = self._begin_run(storyboard_id, "compose")
        try:
            try:
                counts = await self._compose_locked(
                    storyboard_id,
                    run,
                    stages=stages,
                    scene_ids=scene_ids,
                    panel_ids=panel_ids,
                    confirm=confirm,
                )
            except Exception as exc:
                stage = getattr(exc, "_compose_stage", stage)
                self._emit(
                    "storyboard",
                    "story_error",
                    {"storyboard_id": storyboard_id, "stage": stage, "error": str(exc)},
                )
                raise
            self._emit(
                "storyboard",
                "story_complete",
                {"storyboard_id": storyboard_id, "counts": counts},
            )
            return counts
        finally:
            self._end_run(run)

    async def _compose_locked(
        self,
        storyboard_id: int,
        run: _Run,
        *,
        stages: Sequence[str],
        scene_ids: Optional[List[int]],
        panel_ids: Optional[List[int]],
        confirm: bool,
    ) -> Dict[str, int]:
        vlm = self.get_vlm()
        if vlm is None:
            raise StoryboardError("no VLM client — composing requires a VLM")
        await self.check_compose_gates(
            storyboard_id, stages, scene_ids, panel_ids, confirm
        )

        run_stages = [s for s in story.STAGES if s in set(stages)]
        counts: Dict[str, int] = {}
        current = "outline"
        try:
            async with self._run_guard(run):
                vlm, sem = await self._start_writer(run)
                for current in run_stages:
                    n, stage_warnings, extra = await self._run_stage(
                        current,
                        vlm,
                        sem,
                        storyboard_id,
                        scene_ids,
                        panel_ids,
                        confirm,
                        run,
                    )
                    counts[current] = n
                    self._emit(
                        "storyboard",
                        "story_stage_complete",
                        {
                            "storyboard_id": storyboard_id,
                            "stage": current,
                            "warnings": stage_warnings,
                            **extra,
                        },
                    )
        except Exception as exc:
            exc._compose_stage = current  # type: ignore[attr-defined]
            raise
        return counts

    async def _start_writer(self, run: _Run) -> Tuple[Any, asyncio.Semaphore]:
        """The model, loaded, and as many call slots as it has."""
        vlm = self.get_vlm()
        if vlm is None:
            raise StoryboardError("no VLM client — composing requires a VLM")
        model_id = self._pick_vlm_model(vlm)
        await vlm.ensure_started(model_id)
        run.reensure = lambda: vlm.ensure_started(model_id)
        spec = REGISTRY.get(model_id)
        return vlm, asyncio.Semaphore(spec.parallel_slots if spec is not None else 2)

    def _story_progress(self, run: _Run, stage: str, done: int, total: int) -> None:
        self._progress(run, done, total)
        self._emit(
            "storyboard",
            "story_progress",
            {
                "storyboard_id": run.storyboard_id,
                "stage": stage,
                "done": done,
                "total": total,
            },
        )

    async def _generate_validated(
        self,
        vlm: Any,
        run: _Run,
        unit: str,
        validate: Any,
        lint: Optional[Any] = None,
        **gen_kwargs: Any,
    ) -> Any:
        """One VLM call + validation (retried once on StoryError), then an
        optional cinematic lint with ONE targeted re-roll: the violations are
        appended verbatim to the user turn (spec §6). Style rules never
        hard-fail — leftovers return as warnings.
        """
        await self._checkpoint(run)
        run.calls += 1
        try:
            return await self._validated(vlm, unit, validate, lint, gen_kwargs)
        finally:
            self._call_done(run)

    @staticmethod
    async def _validated(
        vlm: Any,
        unit: str,
        validate: Any,
        lint: Optional[Any],
        gen_kwargs: Dict[str, Any],
    ) -> Any:
        raw = await vlm.generate_text(**gen_kwargs)
        try:
            result = validate(raw)
        except story.StoryError as exc:
            logger.warning(
                "compose %s: invalid response (%s); retrying once. "
                "Response tail: %r",
                unit,
                exc,
                raw[-300:],
            )
            result = validate(await vlm.generate_text(**gen_kwargs))
        if lint is None:
            return result, []
        violations = lint(result)
        if not violations:
            return result, []
        logger.info(
            "compose %s: %d style violation(s); targeted re-roll",
            unit,
            len(violations),
        )
        retry_kwargs = dict(gen_kwargs)
        retry_kwargs["user_prompt"] = gen_kwargs[
            "user_prompt"
        ] + "\n\nYour previous response violated these rules — regenerate " "the full JSON, fixing each:\n" + "\n".join(
            f"- {v}" for v in violations
        )
        try:
            second = validate(await vlm.generate_text(**retry_kwargs))
        except story.StoryError:
            return result, violations
        return second, lint(second)

    async def _describe_pictures(
        self,
        vlm: Any,
        run: _Run,
        tree: Dict[str, Any],
        progress: Any,
    ) -> Tuple[List[Dict[str, Any]], List[str]]:
        """Give each subject that is only a picture its description, so that the
        story is written about somebody. Only an empty text is ever filled in.
        Returns what was filled, for the Undo, and what to tell the user."""
        waiting = [
            s
            for s in tree["subjects"]
            if not (s["description"] or "").strip() and ref_describe.subject_pictures(s)
        ]
        total = len(waiting) + 1
        filled: List[Dict[str, Any]] = []
        notes: List[str] = []
        for done, subject in enumerate(waiting):
            progress(done, total)
            await self._checkpoint(run)
            run.calls += 1
            try:
                seen = await ref_describe.describe_subject(vlm, subject)
            except (VlmError, TimeoutError, RuntimeError, OSError, ValueError) as exc:
                logger.warning(
                    "Could not describe subject %s: %s",
                    subject["id"],
                    type(exc).__name__,
                )
                notes.append(f"The picture of {subject['name']} was not described.")
                continue
            finally:
                self._call_done(run)
            now = await asyncio.to_thread(self.db.get_subject, subject["id"])
            if now is None or (now["description"] or "").strip():
                continue  # deleted or written meanwhile
            new = {"description": seen["description"]}
            is_person = (now.get("subject_type") or "character") == "character"
            if is_person and seen["voice"] and not now.get("voice"):
                new["voice"] = seen["voice"]
            await asyncio.to_thread(self.db.update_subject, subject["id"], **new)
            subject.update(new)
            filled.append({"id": subject["id"], "name": subject["name"], **new})
        progress(len(waiting), total)
        return filled, notes

    async def _beats_touched(self, panel: Dict[str, Any]) -> bool:
        """The shot's beats are not the ones a run read any more."""
        now = await asyncio.to_thread(self.db.list_beats, panel["id"])
        read = [{k: v for k, v in b.items() if k != "images"} for b in panel["beats"]]
        return bool(now != read)

    async def _run_stage(
        self,
        stage: str,
        vlm: Any,
        sem: asyncio.Semaphore,
        storyboard_id: int,
        scene_ids: Optional[List[int]],
        panel_ids: Optional[List[int]],
        purge: bool,
        run: _Run,
    ) -> Tuple[int, List[str], Dict[str, Any]]:
        # `purge` mirrors the compose call's `confirm`: a user-confirmed
        # destructive recompose purges the destroyed tree's generated
        # media (files to the OS trash) instead of releasing it into the
        # library. When no gate fired, confirm is false and the replace
        # calls purge nothing anyway.
        tree = await asyncio.to_thread(self.db.get_storyboard_tree, storyboard_id)
        assert tree is not None
        # Spec Phase C1: only character subjects are castable into a
        # beat's subject_ids; a location/prop name the model emits is
        # dropped by validate_beats_response with the usual warning.
        castable = story.castable_subjects(tree["subjects"])
        roster = {s["name"].strip().lower(): int(s["id"]) for s in castable}
        # The length moves the outline, scenes and shots stages together: grammar
        # caps, the numbers in the prompts and max_tokens. Beats do not scale: the
        # clip cap bounds them.
        count = tree.get("shot_count")
        scale = story.scale_of(str(tree.get("story_scale") or "standard"), count)

        progress = functools.partial(self._story_progress, run, stage)
        generate_validated = functools.partial(self._generate_validated, vlm, run)

        if stage == "outline":
            described, notes = await self._describe_pictures(vlm, run, tree, progress)
            cap = float(shot_cap(tree.get("video_target")))
            outline, outline_warnings = await generate_validated(
                "outline",
                story.validate_outline_response,
                lint=story.lint_outline,
                system_prompt=story.STORY_OUTLINE_SYSTEM,
                user_prompt=story.build_outline_user_prompt(
                    tree["source_text"], tree["subjects"], scale, count, cap
                ),
                grammar=story.outline_grammar(scale, count),
                temperature=0.7,
                max_tokens=story.stage_max_tokens("outline", scale),
                timeout=600.0,
            )
            outline = story.settle_plan(outline, cap)
            outline = story.settle_language(outline, str(tree["source_text"] or ""))
            notes += [
                f"{name} is in none of the planned shots."
                for name in story.missing_cast(outline, tree["subjects"])
            ]
            await asyncio.to_thread(
                self.db.update_storyboard,
                storyboard_id,
                outline=json.dumps(outline),
                pacing=outline["pacing"],
            )
            # Dedupe against the WHOLE roster, not the castable one: the
            # outline prompt lists every existing subject (locations and
            # props included) and the model echoes them back verbatim.
            # Checking only characters re-created a location as a
            # duplicate character on every outline rebuild.
            existing_names = {s["name"].strip().lower() for s in tree["subjects"]}
            created = 0
            for i, subj in enumerate(outline["subjects"]):
                key = subj["name"].strip().lower()
                if key in existing_names:
                    continue  # user's existing description wins
                existing_names.add(key)
                await asyncio.to_thread(
                    self.db.create_subject,
                    storyboard_id,
                    name=subj["name"],
                    description=subj["description"],
                    voice=subj.get("voice"),
                    sort_order=len(tree["subjects"]) + created,
                    subject_type=infer_subject_type(subj["name"], subj["description"]),
                )
                created += 1
            self._progress(run, run.total, run.total)
            # ``notes`` are for the user, the warnings for the log.
            return 1, outline_warnings, {"described": described, "notes": notes}

        outline_json = tree.get("outline") or ""
        if not outline_json:
            raise StoryboardError(f"stage {stage!r} needs an outline first")
        outline_data = context.outline_of(tree)

        if stage == "scenes":
            progress(0, 1)
            arc = outline_data.get("arc") or []
            planned = outline_data.get("shots") or []

            def _lint_scenes(sc: List[Dict[str, Any]]) -> List[str]:
                # The plan says which stages a scene covers, so only the charges
                # are left to check.
                out = (
                    story.lint_scene_shots(sc, len(planned))
                    + story.lint_scene_charges(story.assign_shots(sc, planned), [])
                    if planned
                    else story.lint_scene_charges(sc, arc)
                )
                for i, s in enumerate(sc, 1):
                    out += wording.lint_choices(
                        f"scene {i}", s, ("setting", "lighting")
                    )
                return out

            scenes, stage_warnings = await generate_validated(
                "scenes",
                story.validate_scenes_response,
                lint=_lint_scenes,
                system_prompt=story.STORY_SCENES_SYSTEM,
                user_prompt=story.build_scenes_user_prompt(
                    outline_data, tree.get("source_text") or ""
                ),
                grammar=story.scenes_grammar(scale, len(planned)),
                temperature=0.7,
                max_tokens=story.stage_max_tokens("scenes", scale),
                timeout=300.0,
            )
            if planned:
                scenes = story.assign_shots(scenes, planned)
            new_ids, purged_files = await asyncio.to_thread(
                purge_keeping_signal,
                self.db,
                "storyboard",
                storyboard_id,
                purge,
                lambda thumbs: self.db.replace_storyboard_scenes(
                    storyboard_id, scenes, purge, thumbs
                ),
            )
            if purged_files:
                await asyncio.to_thread(remove_files_to_trash, purged_files)
            stamp = {
                "stage": "scenes",
                "template_id": None,
                "outline_hash": templates.outline_hash(outline_json),
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            for sid in new_ids:
                await asyncio.to_thread(self.db.update_scene, sid, composed_from=stamp)
            progress(1, 1)
            return len(scenes), stage_warnings, {}

        if stage == "shots":
            # spec §10.3: the shots stage's per-shot duration guidance is
            # coupled to the storyboard's video target so H3 (max ~15s per
            # clip) and future dialects with a different cap both steer the
            # LLM toward shots the compiler can actually render as one clip.
            pacing = str(tree.get("pacing") or "standard")
            guidance = story.pacing_guidance(
                pacing, shot_cap(tree.get("video_target")), scale
            )
            targets = [
                (i, s)
                for i, s in enumerate(tree["scenes"])
                if scene_ids is None or s["id"] in scene_ids
            ]
            total = len(targets)
            shots_warnings: List[str] = []
            template_scenes: List[int] = []
            stamp_hash = templates.outline_hash(outline_json)

            def _stamp(template_id: Optional[str]) -> Dict[str, Any]:
                return {
                    "stage": "shots",
                    "template_id": template_id,
                    "outline_hash": stamp_hash,
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }

            async def _shots_for(idx: int, scene: Dict[str, Any]) -> int:
                tid = scene.get("template_id")
                if tid:
                    # A user-selected shot-list template owns this scene's
                    # whole shots+beats tree; the free-form VLM path below
                    # never runs for it (and the beats stage skips it).
                    template = templates.get_template(str(tid))
                    await self._checkpoint(run)
                    async with sem:
                        run.calls += 1
                        try:
                            n_panels, _ = await self._template_scene(
                                tree, scene, template, vlm, purge
                            )
                        finally:
                            self._call_done(run)
                    await asyncio.to_thread(
                        self.db.update_scene,
                        scene["id"],
                        composed_from=_stamp(str(tid)),
                    )
                    template_scenes.append(scene["id"])
                    now = await asyncio.to_thread(
                        self.db.get_storyboard_tree, storyboard_id
                    )
                    if now is not None:  # the next scene reads how this one ends
                        scene["panels"] = next(
                            (
                                s["panels"]
                                for s in now["scenes"]
                                if s["id"] == scene["id"]
                            ),
                            [],
                        )
                    return n_panels
                planned = scene["story_shots"]
                panels: List[Dict[str, Any]] = scene["panels"]
                earlier = [
                    str(p["action"]) for s in tree["scenes"][:idx] for p in s["panels"]
                ]
                is_turn_scene = (
                    any(p.get("stage") == "turn" for p in planned)
                    if planned
                    else "turn" in (scene.get("arc_beats") or [])
                )
                parts = [
                    planned[i : i + story.SHOTS_PER_CALL]
                    for i in range(0, len(planned), story.SHOTS_PER_CALL)
                ] or [[]]
                for part in parts:
                    written = [*earlier, *(str(p["action"]) for p in panels)]
                    turn_now = (
                        any(p.get("stage") == "turn" for p in part)
                        if part
                        else is_turn_scene
                    )

                    def _lint_shots(
                        ps: List[Dict[str, Any]],
                        turn: bool = turn_now,
                        written: List[str] = written,
                    ) -> List[str]:
                        return story.lint_shots(ps, turn, written)

                    async with sem:
                        new, warns = await generate_validated(
                            f"shots (scene {scene['id']})",
                            functools.partial(
                                story.validate_shots_response, planned=part
                            ),
                            lint=_lint_shots,
                            system_prompt=story.STORY_SHOTS_SYSTEM,
                            user_prompt=story.build_shots_user_prompt(
                                context.tell(
                                    tree,
                                    scene,
                                    before=len(panels),
                                    after=len(panels),
                                    about=" ".join(
                                        [scene.get("brief") or ""]
                                        + [p["happens"] for p in part]
                                    ),
                                ),
                                scene,
                                guidance,
                                is_turn_scene,
                                planned,
                                len(panels),
                                len(part),
                            ),
                            grammar=story.shots_grammar(scale, len(part)),
                            temperature=0.6,
                            max_tokens=(
                                400 + 250 * len(part)
                                if part
                                else story.stage_max_tokens("shots", scale)
                            ),
                            timeout=300.0,
                        )
                    panels.extend(new)
                    shots_warnings.extend(f"scene {idx + 1}: {w}" for w in warns)
                if not is_turn_scene:
                    for p in panels:
                        p["is_turn"] = 0
                new_ids, purged_files = await asyncio.to_thread(
                    purge_keeping_signal,
                    self.db,
                    "scene",
                    int(scene["id"]),
                    purge,
                    lambda thumbs: self.db.replace_scene_panels(
                        scene["id"], panels, purge, thumbs
                    ),
                )
                if purged_files:
                    await asyncio.to_thread(remove_files_to_trash, purged_files)
                for p, pid in zip(panels, new_ids):
                    p["id"] = pid
                await asyncio.to_thread(
                    self.db.update_scene, scene["id"], composed_from=_stamp(None)
                )
                return len(panels)

            # The shots about to be replaced are no longer part of the story; what
            # they were planned as is.
            for _, s in targets:
                s["story_shots"], s["panels"] = context.scene_plan(s), []
            # In story order: each scene starts from how the one before it ends.
            made = 0
            for done, (i, s) in enumerate(targets):
                progress(done, total)
                made += await _shots_for(i, s)
            progress(total, total)
            return made, shots_warnings, {"template_scenes": template_scenes}

        # The beats stage is sequential within a scene (each call sees how the
        # previous shot ended) and parallel across scenes; the dialogue stage
        # goes through the whole story in order.
        pacing = str(tree.get("pacing") or "standard")
        guidance = story.pacing_guidance(pacing, shot_cap(tree.get("video_target")))
        scene_work = [
            (
                scene,
                [
                    p["id"]
                    for p in scene["panels"]
                    if panel_ids is None or p["id"] in panel_ids
                ],
            )
            for scene in tree["scenes"]
            if scene_ids is None or scene["id"] in scene_ids
        ]

        def _template_done(scene: Dict[str, Any]) -> bool:
            """A template-built scene already has its beats -- the shots
            stage wrote them. An explicit panel_ids (the "Rewrite"
            button) always overrides."""
            return bool(scene.get("template_id")) and all(
                p.get("beats") for p in scene["panels"]
            )

        scene_work = [
            (s, ids)
            for s, ids in scene_work
            if ids and not (panel_ids is None and _template_done(s))
        ]
        if stage == "dialogue":
            return await self._dialogue_stage(
                tree,
                scene_work,
                outline_data,
                generate_validated,
                progress,
                run.one_shot,
            )

        total = sum(len(ids) for _, ids in scene_work)
        done = 0
        lock = asyncio.Lock()
        names = {int(s["id"]): str(s["name"]) for s in castable}
        # Where each scene leaves people, for the next scene's first shot.
        closing: Dict[int, Optional[str]] = {}
        before: Optional[str] = None
        for s in tree["scenes"]:
            closing[s["id"]] = before
            if s["panels"]:
                before = story.closing_state(s["panels"][-1])
        beats_warnings: List[str] = []
        numbers = joins.shot_numbers(tree)
        written_ids = {pid for _, ids in scene_work for pid in ids}
        # Lines this run writes again are not part of the story so far.
        heard = {
            p["id"]: [
                talk.said(ln, names)
                for b in p.get("beats") or []
                for ln in b.get("dialog") or []
            ]
            for s in tree["scenes"]
            for p in s["panels"]
            if p["id"] not in written_ids
        }

        async def _beats_for_scene(scene: Dict[str, Any], target_ids: List[int]) -> int:
            nonlocal done
            made = 0
            prev_action: Optional[str] = None
            prev_summary: Optional[str] = None
            prev_sizes: List[Optional[str]] = []
            prev_end = closing[scene["id"]]
            prev_actions: List[str] = []
            for idx, panel in enumerate(scene["panels"]):
                if panel["id"] not in target_ids:
                    # Skipped panel: its existing beats still feed continuity.
                    existing = panel.get("beats") or []
                    prev_action = panel.get("action")
                    prev_end = story.closing_state(panel)
                    prev_actions.extend(str(b["action"]) for b in existing)
                    if existing:
                        prev_summary = story.describe_beat_framing(existing[-1])
                        prev_sizes = [b.get("shot_size") for b in existing[-2:]]
                    continue
                is_opener = idx == 0
                # A clip that carries on without a cut starts inside the last
                # moment of the shot before it, which may be in another scene.
                join = joins.board_join(tree, scene, panel)
                held_beat: Optional[Dict[str, Any]] = None
                seen_take: Optional[int] = None
                continues: Optional[Dict[str, Any]] = None
                if join.previous is not None and not join.new_place:
                    # A shot this run writes anew will be filmed anew as well.
                    rewritten = join.previous["id"] in written_ids
                    take = joins.chosen_take(join.previous)
                    if (
                        take is not None
                        and not rewritten
                        and endings.stored_reading(tree, take) is None
                    ):
                        async with sem:
                            unread = await self._try_reading(
                                vlm, tree, panel, join, take, judge=False
                            )
                        if unread is not None:
                            beats_warnings.append(
                                f"shot {numbers[panel['id']]}: the end of the take "
                                f"before could not be looked at ({unread}), so its "
                                "beats follow the plan"
                            )
                    opening = endings.opening_of(
                        tree, scene, panel, join, planned=rewritten
                    )
                    if take is not None and opening is not None and opening.seen:
                        seen_take = int(take["id"])
                    held_beat = dict((join.previous.get("beats") or [{}])[-1])
                    continues = {
                        "action": join.previous.get("action"),
                        "moment": opening.moment if opening else "",
                        "seen": bool(opening and opening.seen),
                        "beat": held_beat,
                    }
                    if idx == 0:  # the scene before is part of what happened
                        prev_actions.extend(
                            str(b["action"]) for b in join.previous.get("beats") or []
                        )
                is_turn_panel = bool(panel.get("is_turn"))
                old_beats = panel.get("beats") or []
                asked = run.one_shot
                # The user's own lines stay when they have a shot written again.
                keeps_lines = asked is not None and not asked.replace_lines
                spoken = [
                    talk.said(ln, names)
                    for b in (old_beats if keeps_lines else [])
                    for ln in talk.kept_lines(b)
                ]
                async with sem:

                    def _lint(res: Any) -> List[str]:
                        return story.lint_beats(
                            res[0],
                            is_turn_panel=is_turn_panel,
                            is_scene_opener=is_opener,
                            prev_shot_sizes=prev_sizes,
                            prev_actions=prev_actions,
                            continues_from=held_beat,
                            # The author's wish may be that nobody speaks.
                            planned_talk=(
                                None
                                if asked is not None and asked.wish
                                else (panel.get("story_shot") or {}).get("talk")
                            ),
                        )

                    (beats, roster_warns), lint_warns = await generate_validated(
                        f"beats (panel {panel['id']})",
                        lambda raw: story.validate_beats_response(raw, roster),
                        lint=_lint,
                        system_prompt=story.STORY_BEATS_SYSTEM,
                        user_prompt=story.build_beats_user_prompt(
                            context.tell(
                                tree,
                                scene,
                                before=idx,
                                after=idx + 1,
                                spoken=heard,
                                cast_only=True,
                                about=str(panel["action"]),
                            ),
                            outline_data,
                            scene,
                            panel,
                            guidance,
                            prev_action,
                            prev_summary,
                            prev_end,
                            continues,
                            wish=asked.wish if asked else None,
                            spoken=spoken,
                            note=context.note_lines(panel),
                        ),
                        grammar=story.BEATS_GRAMMAR,
                        temperature=0.6,
                        max_tokens=1600,
                        timeout=300.0,
                    )
                if held_beat is not None:
                    beats = story.hold_framing(beats, held_beat)
                    if lint_warns:
                        lint_warns = _lint((beats, roster_warns))
                for w in roster_warns:
                    logger.warning("compose beats (panel %s): %s", panel["id"], w)
                story.rescale_beat_durations(
                    beats, float(panel.get("duration_s") or 12.0)
                )
                if run.careful and await self._beats_touched(panel):
                    # Edited while the model wrote: the user's version stays,
                    # and the shot stays marked.
                    beats_warnings.append(
                        f"shot {numbers[panel['id']]}: its beats were edited meanwhile "
                        "and were kept"
                    )
                    continue
                if spoken:
                    beats = [{**b, "dialog": []} for b in beats]
                    panel["beats"] = beats
                    fit = talk.carry_lines(
                        old_beats, self._shot_rooms(tree, scene)[idx], names
                    )
                    if fit is not None:
                        for beat, lines, seconds in zip(
                            beats, fit.dialog, fit.durations
                        ):
                            beat["dialog"], beat["duration_s"] = lines, seconds
                        beats_warnings.extend(
                            f"shot {numbers[panel['id']]}: {p}" for p in fit.problems
                        )
                _, purged_files = await asyncio.to_thread(
                    purge_keeping_signal,
                    self.db,
                    "panel",
                    int(panel["id"]),
                    purge,
                    lambda thumbs: self.db.replace_panel_beats(
                        panel["id"], beats, purge, thumbs
                    ),
                )
                if purged_files:
                    await asyncio.to_thread(remove_files_to_trash, purged_files)
                await asyncio.to_thread(
                    self.db.set_fingerprints,
                    {
                        panel["id"]: {
                            "beats_input_hash": plan.beats_hash(tree, scene, panel),
                            "beats_take": seen_take,
                        }
                    },
                )
                panel["beats"] = beats  # a shot that continues reads them
                prev_action = panel.get("action")
                prev_end = story.closing_state({**panel, "beats": beats})
                prev_actions.extend(str(b["action"]) for b in beats)
                if beats:
                    prev_summary = story.describe_beat_framing(beats[-1])
                    prev_sizes = [b.get("shot_size") for b in beats[-2:]]
                made += len(beats)
                async with lock:
                    done += 1
                    progress(done, total)
                    beats_warnings.extend(
                        f"shot {numbers[panel['id']]}: {w}" for w in lint_warns
                    )
            return made

        async def _in_order(items: List[Tuple[Dict[str, Any], List[int]]]) -> int:
            return sum([await _beats_for_scene(s, ids) for s, ids in items])

        # A scene whose first shot continues waits for the scene before it.
        groups: List[List[Tuple[Dict[str, Any], List[int]]]] = []
        for s, ids in scene_work:
            first = s["panels"][0] if s["panels"] else None
            if (
                groups
                and first is not None
                and joins.board_join(tree, s, first).previous is not None
            ):
                groups[-1].append((s, ids))
            else:
                groups.append([(s, ids)])
        results = await self._gather_run([_in_order(g) for g in groups])
        return sum(results), beats_warnings, {}

    # ---- dialogue ---------------------------------------------------------

    @staticmethod
    def _shot_rooms(tree: Dict[str, Any], scene: Dict[str, Any]) -> List[talk.ShotRoom]:
        """The time each of the scene's shots has for speech, from the same
        numbers its clip is rendered with."""
        cap = shot_cap(tree.get("video_target"))
        rooms = []
        for panel in scene["panels"]:
            t = joins.board_join(tree, scene, panel).timing
            rooms.append(
                talk.ShotRoom(
                    beats=panel.get("beats") or [],
                    clip_s=t.end_s - t.start_s,
                    max_s=min(cap, joins.max_shot_s(t.held, t.opening, t.dropped)),
                )
            )
        return rooms

    async def _dialogue_stage(
        self,
        tree: Dict[str, Any],
        scene_work: List[Tuple[Dict[str, Any], List[int]]],
        outline: Dict[str, Any],
        generate_validated: Any,
        progress: Any,
        asked: Optional[OneShot] = None,
    ) -> Tuple[int, List[str], Dict[str, Any]]:
        """Write the lines of the target shots, one call per scene in story
        order, and fit them into the clips. Returns the number of lines."""
        storyboard_id = int(tree["id"])
        targets = {scene["id"]: set(ids) for scene, ids in scene_work}
        characters = story.castable_subjects(tree["subjects"])
        roster = {s["name"].strip().lower(): int(s["id"]) for s in characters}
        name_by_id = {int(s["id"]): str(s["name"]) for s in characters}
        if not any(
            p.get("beats")
            for s, ids in scene_work
            for p in s["panels"]
            if p["id"] in ids
        ):
            raise StoryboardError("the dialogue stage needs beats first")

        warnings: List[str] = []
        earlier: List[Dict[str, Any]] = []
        heard: Dict[int, List[str]] = {}  # panel id -> what is said in it
        made = done = 0
        progress(0, len(targets))
        for scene in tree["scenes"]:
            wanted_ids = targets.get(scene["id"], set())
            open_shots = {
                i for i, p in enumerate(scene["panels"]) if p["id"] in wanted_ids
            }
            current = [
                talk.said(ln, name_by_id)
                for i in sorted(open_shots)
                for b in scene["panels"][i]["beats"]
                for ln in b.get("dialog") or []
            ]
            replaced: Dict[int, List[Dict[str, Any]]] = {}  # beat id -> its lines
            if asked is not None and asked.replace_lines:
                for i in open_shots:
                    for b in scene["panels"][i]["beats"]:
                        replaced[b["id"]], b["dialog"] = b.get("dialog") or [], []
            rooms = self._shot_rooms(tree, scene)
            plan = talk.SceneTalk.build(rooms, open_shots)
            # The author's wish may be that nobody speaks.
            by_plan = asked is None or not asked.wish
            planned = {
                i: str((scene["panels"][i].get("story_shot") or {}).get("talk") or "")
                for i in (sorted(open_shots) if by_plan else [])
            }
            written: Dict[str, List[Dict[str, Any]]] = {}
            if plan.labels and characters:

                def _as_panels(
                    lines: Dict[str, List[Dict[str, Any]]],
                    plan: talk.SceneTalk = plan,
                ) -> List[Dict[str, Any]]:
                    """The scene's beats as they would be with ``lines``."""
                    by_pos = {plan.labels[k]: v for k, v in lines.items()}
                    return [
                        {
                            "beats": [
                                {
                                    **b,
                                    "dialog": talk.kept_lines(b)
                                    or by_pos.get((si, bi), []),
                                }
                                for bi, b in enumerate(shot.beats)
                            ]
                        }
                        for si, shot in enumerate(plan.shots)
                    ]

                def _lint(
                    lines: Dict[str, List[Dict[str, Any]]],
                    plan: talk.SceneTalk = plan,
                    scene: Dict[str, Any] = scene,
                    planned: Dict[int, str] = planned,
                ) -> List[str]:
                    out = talk.lint_dialogue(
                        lines, plan, [e["text"] for e in earlier], name_by_id, planned
                    )
                    # Balance is judged on a whole scene, never on one shot.
                    if len(plan.shots) == len(open_shots):
                        out += story.lint_scene_dialogue(
                            _as_panels(lines), tree["subjects"], scene.get("function")
                        )
                    return out

                written, lint_warns = await generate_validated(
                    f"dialogue (scene {scene['id']})",
                    lambda raw: talk.validate_dialogue_response(
                        raw, plan.labels, roster
                    ),
                    lint=_lint,
                    system_prompt=talk.STORY_DIALOGUE_SYSTEM,
                    user_prompt=talk.build_dialogue_user_prompt(
                        context.tell(
                            tree,
                            scene,
                            before=0,
                            after=len(scene["panels"]),
                            spoken=heard,
                            cast_only=True,
                            about=" ".join(str(p["action"]) for p in scene["panels"]),
                        ),
                        outline,
                        scene,
                        scene["panels"],
                        plan,
                        characters,
                        wish=asked.wish if asked else None,
                        current=current,
                    ),
                    grammar=talk.dialogue_grammar(
                        list(plan.labels),
                        [s["name"] for s in characters],
                        plan.owed() if by_plan else (),
                    ),
                    temperature=0.7,
                    max_tokens=2000,
                    timeout=300.0,
                )
                # Told once and still there: a silent person's line is dropped.
                allowed = talk.drop_silenced(written, plan, name_by_id)
                if allowed != written:
                    written, lint_warns = allowed, _lint(allowed)
                warnings.extend(f"scene {scene['id']}: {w}" for w in lint_warns)
                warnings.extend(
                    await self._store_lines(
                        storyboard_id, scene, plan, written, name_by_id, replaced
                    )
                )
                made += sum(len(v) for v in written.values())
            # What later scenes hear: this scene in order, fixed lines too.
            label_of = {pos: label for label, pos in plan.labels.items()}
            for si, shot in enumerate(plan.shots):
                said = [
                    line
                    for bi, beat in enumerate(shot.beats)
                    for line in (
                        written.get(label_of[(si, bi)], [])
                        if (si, bi) in label_of
                        else beat.get("dialog") or []
                    )
                ]
                earlier.extend(said)
                heard[scene["panels"][si]["id"]] = [
                    talk.said(line, name_by_id) for line in said
                ]
            if scene["id"] in targets:
                done += 1
                progress(done, len(targets))
        return made, warnings, {}

    async def _store_lines(
        self,
        storyboard_id: int,
        scene: Dict[str, Any],
        plan: talk.SceneTalk,
        written: Dict[str, List[Dict[str, Any]]],
        names: Dict[int, str],
        replaced: Mapping[int, Sequence[Mapping[str, Any]]],
    ) -> List[str]:
        """Fit the scene's new lines and write them, on the beats as they are
        now: the user may have edited them while the model was writing.
        ``replaced``: the user's lines, by beat, that the new ones stand in for."""
        tree = await asyncio.to_thread(self.db.get_storyboard_tree, storyboard_id)
        now = next(
            (s for s in (tree or {}).get("scenes", []) if s["id"] == scene["id"]), None
        )
        if tree is None or now is None:
            return []
        lines_by_beat = {
            scene["panels"][si]["beats"][bi]["id"]: written.get(label, [])
            for label, (si, bi) in plan.labels.items()
        }
        open_panels = {scene["panels"][si]["id"] for si, _ in plan.labels.values()}
        warnings: List[str] = []
        for i, panel in enumerate(now["panels"]):
            if panel["id"] not in open_panels:
                continue
            stored = [b["dialog"] for b in panel["beats"]]
            for b in panel["beats"]:
                b["dialog"] = talk.drop_lines(b["dialog"], replaced.get(b["id"], []))
            # Room is read again for each shot: a longer shot before it does
            # not change it, but its own edits do.
            fit = talk.fit_shot(
                self._shot_rooms(tree, now)[i],
                {
                    bi: lines_by_beat.get(b["id"], [])
                    for bi, b in enumerate(panel["beats"])
                },
                names,
            )
            for beat, old, dialog, duration in zip(
                panel["beats"], stored, fit.dialog, fit.durations
            ):
                changed: Dict[str, Any] = {}
                if dialog != old:
                    changed["dialog"] = dialog
                if abs(duration - float(beat["duration_s"])) > 0.01:
                    changed["duration_s"] = duration
                if changed:
                    await asyncio.to_thread(self.db.update_beat, beat["id"], **changed)
            number = joins.shot_numbers(tree)[panel["id"]]
            warnings.extend(f"shot {number}: {p}" for p in fit.problems)
        return warnings

    # ---- shot-list templates (spec Phase E) --------------------------------

    async def _template_scene(
        self,
        tree: Dict[str, Any],
        scene: Dict[str, Any],
        template: templates.ShotTemplate,
        vlm: Any,
        purge: bool,
    ) -> Tuple[int, int]:
        """Build one scene's shots + beats from its selected template:
        bind roles (one grammar-constrained VLM call), instantiate, fill
        prose per section (sequential so later sections see the earlier
        exchange), conform (hard-fails), write. Called from the shots
        stage under _synth_lock; returns (panels, beats)."""
        scene_id = int(scene["id"])
        characters = story.castable_subjects(tree["subjects"])
        roster = {s["name"].strip().lower(): int(s["id"]) for s in characters}
        outline: Dict[str, Any] = {}
        try:
            outline = json.loads(tree.get("outline") or "{}") or {}
        except (TypeError, ValueError):
            pass

        # 1. Bind roles.
        bind_kwargs: Dict[str, Any] = dict(
            system_prompt=templates.TEMPLATE_BIND_SYSTEM,
            user_prompt=templates.build_role_bind_user_prompt(
                template, scene, characters, outline
            ),
            grammar=templates.role_bind_grammar(
                template, [s["name"] for s in characters]
            ),
            temperature=0.2,
            max_tokens=200,
            timeout=120.0,
        )
        try:
            role_map = templates.validate_role_bind_response(
                await vlm.generate_text(**bind_kwargs), template, roster
            )
        except templates.TemplateError as exc:
            logger.warning("template scene: bad role binding (%s); retrying", exc)
            role_map = templates.validate_role_bind_response(
                await vlm.generate_text(**bind_kwargs), template, roster
            )
        name_by_id = {int(s["id"]): str(s["name"]) for s in characters}
        role_names = {rid: name_by_id[sid] for rid, sid in role_map.items()}
        voices = {int(s["id"]): s.get("voice") for s in characters}

        # 2. Instantiate; 3. fill section by section.
        panels = templates.instantiate(template, role_map)
        previous: List[Tuple[templates.Section, List[Dict[str, Any]]]] = []
        for i, section in enumerate(template.sections):
            fill_kwargs: Dict[str, Any] = dict(
                system_prompt=templates.TEMPLATE_FILL_SYSTEM,
                user_prompt=templates.build_fill_user_prompt(
                    template,
                    section,
                    role_names,
                    scene,
                    characters,
                    outline,
                    previous,
                ),
                grammar=templates.fill_grammar(section),
                temperature=0.6,
                max_tokens=1600,
                timeout=300.0,
            )
            try:
                fill = templates.validate_fill_response(
                    await vlm.generate_text(**fill_kwargs), section
                )
            except templates.TemplateError as exc:
                logger.warning(
                    "template scene: section %r invalid (%s); retrying once",
                    section.label,
                    exc,
                )
                fill = templates.validate_fill_response(
                    await vlm.generate_text(**fill_kwargs), section
                )
            templates.apply_fill(panels[i], section, fill, role_map, voices)
            previous.append((section, fill))

        # 4. Conform -- hard-fails by design.
        templates.conform(template, panels, role_map)

        # 5. Write (the confirmed destructive path purges like a
        # confirmed shots recompose).
        panel_ids, purged_files = await asyncio.to_thread(
            purge_keeping_signal,
            self.db,
            "scene",
            scene_id,
            purge,
            lambda thumbs: self.db.replace_scene_panels(
                scene_id, panels, purge, thumbs
            ),
        )
        if purged_files:
            await asyncio.to_thread(remove_files_to_trash, purged_files)
        n_beats = 0
        for pid, panel in zip(panel_ids, panels):
            await asyncio.to_thread(
                self.db.replace_panel_beats, pid, panel["beats"], False
            )
            n_beats += len(panel["beats"])
        if not scene.get("function"):
            await asyncio.to_thread(
                self.db.update_scene, scene_id, function=template.function
            )
        return len(panel_ids), n_beats

    # ---- shared panel helpers --------------------------------------------

    def _panel_subjects(
        self, tree: Dict[str, Any], panel: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        """The subjects a panel's H3 compile -- and video generation --
        must account for: the union of every beat's ``subject_ids`` and
        every subject a beat's dialog names, in the board's subject
        ``sort_order``. Beats are the single source of casting truth since
        the shot/beat reorg -- computing the union here (compile AND
        upload both call this) makes the document/upload agreement
        structural.

        Beat dialog subject_ids are picked from the whole board roster
        (BeatForm's picker + validate_beats_response), not just this
        panel's beats' subject_ids -- so an off-beat speaker still needs a
        real ``<Subject N>`` definition/refplan entry. Factored out of
        ``_compile_locked`` so compile's prompt text and
        ``generate_video``'s uploaded pixels can never disagree about who's
        in the shot.
        """
        return plan.panel_subjects(tree, panel)

    # ---- compile (H3 video-prompt) --------------------------------------

    async def compile_video(
        self,
        storyboard_id: int,
        panel_ids: Optional[List[int]] = None,
        force: bool = False,
        deterministic_only: bool = False,
        reuse_sound: bool = False,
    ) -> Dict[str, int]:
        """Compile per-panel H3 video prompts, emitting a terminal WS event.

        Mirrors ``synthesize``'s contract: fires ``compile_complete`` with
        the same counts this returns on success, or ``compile_error`` (and
        re-raises, for a direct caller not going through a fire-and-forget
        route) on failure. Unlike ``compose_story``, compile has no
        sub-stages, so the error event stamps nothing beyond the message.

        ``reuse_sound``: a prompt whose sound sections still hold keeps them,
        and a run of such prompts only never loads the model.
        """
        run = self._begin_run(storyboard_id, "compile")
        try:
            try:
                counts = await self._compile_locked(
                    storyboard_id,
                    run,
                    panel_ids,
                    force,
                    deterministic_only,
                    reuse_sound,
                )
            except Exception as exc:
                self._emit(
                    "storyboard",
                    "compile_error",
                    {"storyboard_id": storyboard_id, "error": str(exc)},
                )
                raise
            self._emit(
                "storyboard",
                "compile_complete",
                {"storyboard_id": storyboard_id, **counts},
            )
            return counts
        finally:
            self._end_run(run)

    async def _compile_locked(
        self,
        storyboard_id: int,
        run: _Run,
        panel_ids: Optional[List[int]],
        force: bool,
        deterministic_only: bool,
        reuse_sound: bool,
    ) -> Dict[str, int]:
        async with self._run_guard(run):
            tree = await asyncio.to_thread(self.db.get_storyboard_tree, storyboard_id)
            if tree is None:
                raise StoryboardError(f"no storyboard with id {storyboard_id}")
            if tree.get("video_target") != "minimax":
                raise StoryboardError(
                    f"storyboard {storyboard_id} has video_target "
                    f"{tree.get('video_target')!r} -- the H3 compiler only "
                    "supports 'minimax'"
                )

            vlm = None if deterministic_only else self.get_vlm()
            if vlm is None and not deterministic_only and not reuse_sound:
                raise StoryboardError(
                    "no VLM client — compiling requires a VLM unless "
                    "deterministic_only=True"
                )

            explicit_ids = set(panel_ids) if panel_ids is not None else None
            candidates: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
            for scene in tree["scenes"]:
                for panel in scene["panels"]:
                    if explicit_ids is not None and panel["id"] not in explicit_ids:
                        continue
                    candidates.append((scene, panel))

            work: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
            skipped_locked = 0
            for scene, panel in candidates:
                forced_override = (
                    force and explicit_ids is not None and panel["id"] in explicit_ids
                )
                if panel["video_prompt_locked"] and not forced_override:
                    skipped_locked += 1
                    continue
                work.append((scene, panel))

            counts: Dict[str, int] = {
                "compiled": 0,
                "failed": 0,
                "skipped_locked": skipped_locked,
            }
            total = len(work)
            if total == 0:
                return counts

            mode = tree.get("video_mode") or "ref2va"
            kept: Dict[int, Tuple[str, str]] = {}
            if reuse_sound:
                for scene, panel in work:
                    sound = plan.kept_sound(scene, panel)
                    if sound is not None:
                        kept[panel["id"]] = sound
                if len(kept) == total:
                    vlm = None
                elif vlm is None:
                    raise StoryboardError("no VLM client — compiling requires a VLM")

            sem: Optional[asyncio.Semaphore] = None
            if vlm is not None:
                model_id = self._pick_vlm_model(vlm)
                await vlm.ensure_started(model_id)
                run.reensure = lambda: vlm.ensure_started(model_id)
                slots = REGISTRY[model_id].parallel_slots if model_id in REGISTRY else 2
                sem = asyncio.Semaphore(slots)

            progress_lock = asyncio.Lock()
            done = 0
            self._progress(run, 0, total)

            async def _one(scene: Dict[str, Any], panel: Dict[str, Any]) -> None:
                nonlocal done
                await self._checkpoint(run)
                subjects = self._panel_subjects(tree, panel)
                try:
                    if sem is not None:
                        async with sem:
                            await self._checkpoint(run)
                            run.calls += 1
                            try:
                                doc, issues = await self._compile_panel(
                                    vlm,
                                    tree,
                                    scene,
                                    panel,
                                    subjects,
                                    mode,
                                    deterministic_only,
                                    kept.get(panel["id"]),
                                )
                            finally:
                                self._call_done(run)
                    else:
                        doc, issues = await self._compile_panel(
                            vlm,
                            tree,
                            scene,
                            panel,
                            subjects,
                            mode,
                            deterministic_only,
                            kept.get(panel["id"]),
                        )
                except RunCancelled:
                    raise
                except Exception as exc:
                    if not isinstance(
                        exc, (VlmError, TimeoutError, RuntimeError, h3.H3Error)
                    ):
                        logger.warning(
                            "compile_video: panel %s failed with an unexpected "
                            "error: %s",
                            panel["id"],
                            exc,
                        )
                    now = await asyncio.to_thread(self.db.get_panel, panel["id"])
                    if now is not None and (
                        panel["video_prompt_locked"] or not now["video_prompt_locked"]
                    ):
                        await asyncio.to_thread(
                            self.db.update_panel,
                            panel["id"],
                            video_prompt_source="compiled",
                            video_prompt_locked=0,
                            video_prompt_warnings=json.dumps([str(exc)]),
                        )
                    async with progress_lock:
                        done += 1
                        counts["failed"] += 1
                        done_snapshot = done
                    self._progress(run, done_snapshot, total)
                    self._emit(
                        "storyboard",
                        "compile_progress",
                        {
                            "storyboard_id": storyboard_id,
                            "panel_id": panel["id"],
                            "done": done_snapshot,
                            "total": total,
                        },
                    )
                    return

                now = await asyncio.to_thread(self.db.get_panel, panel["id"])
                if now is None or (
                    now["video_prompt_locked"] and not panel["video_prompt_locked"]
                ):
                    # Deleted, or the user wrote the prompt meanwhile.
                    async with progress_lock:
                        done += 1
                        counts["skipped_locked"] += 1
                    return
                panel["video_prompt"] = doc  # the next shot reads its sound
                has_error = any(i.severity == "error" for i in issues)
                await asyncio.to_thread(
                    self.db.update_panel,
                    panel["id"],
                    video_prompt=doc,
                    video_prompt_source="compiled",
                    video_prompt_locked=0,
                    video_prompt_warnings=json.dumps([i.message for i in issues]),
                    video_compiled_anchor=panel.get("video_anchor"),
                    video_compiled_at=_utc_now_sql(),
                    video_compiled_join=joins.board_join(
                        tree, scene, panel
                    ).timing.signature,
                    video_input_hash=plan.video_hash(tree, scene, panel),
                    video_sound_hash=plan.sound_hash(scene, panel),
                )
                async with progress_lock:
                    done += 1
                    counts["failed" if has_error else "compiled"] += 1
                    done_snapshot = done
                self._progress(run, done_snapshot, total)
                self._emit(
                    "storyboard",
                    "compile_progress",
                    {
                        "storyboard_id": storyboard_id,
                        "panel_id": panel["id"],
                        "done": done_snapshot,
                        "total": total,
                    },
                )

            # A scene's shots go in order: each one's sound follows on from the
            # one before, and the first chooses the scene's music.
            async def _in_order(
                items: List[Tuple[Dict[str, Any], Dict[str, Any]]],
            ) -> None:
                for scene, panel in items:
                    await _one(scene, panel)

            by_scene: Dict[int, List[Tuple[Dict[str, Any], Dict[str, Any]]]] = {}
            for scene, panel in work:
                by_scene.setdefault(scene["id"], []).append((scene, panel))
            await self._gather_run([_in_order(v) for v in by_scene.values()])
            return counts

    async def _compile_panel(
        self,
        vlm: Optional[Any],
        tree: Dict[str, Any],
        scene: Dict[str, Any],
        panel: Dict[str, Any],
        subjects: List[Dict[str, Any]],
        mode: str,
        deterministic_only: bool,
        kept_sound: Optional[Tuple[str, str]] = None,
    ) -> Tuple[str, List[h3.LintError]]:
        """Compile one panel's H3 video prompt.

        The ``detailed_description`` is rendered deterministically from
        the beat script (a cut opens a [Shot n], see ``h3.compute_timeline``) —
        the VLM never paraphrases the shot structure. The only VLM call
        left is the grammar-constrained sound stage (soundscape + music),
        with a deterministic fallback when no VLM is available.

        This is the ONLY place in the runner that imports/uses
        ``h3_compiler`` symbols (spec §8 dialect seam) -- a future ``ltx``
        dialect adds one dispatch branch inside this method; the rest of
        the runner, the API, storage, and UI stay untouched.
        """
        beats: List[Dict[str, Any]] = list(panel.get("beats") or [])
        if not beats:
            # No beats yet: fall back to a single beat-equivalent group
            # built straight from the panel's own action/duration_s.
            beats = [
                {
                    "duration_s": panel.get("duration_s") or 12.0,
                    "action": panel.get("action") or "",
                    "camera_motion": None,
                    "camera_amplitude": None,
                    "camera_speed": None,
                    "is_cut": 0,
                    "sound": None,
                    "dialog": [],
                }
            ]

        join = joins.board_join(tree, scene, panel)
        timing = join.timing
        opening = endings.opening_of(tree, scene, panel, join)
        if opening is not None and opening.first_action:
            # The take did not end quite as planned: the first beat is told from
            # where it left everyone. The beat itself keeps the plan.
            beats[0] = {**beats[0], "action": opening.first_action}
        refplan = h3.assign_reference_labels(subjects, scene)
        speakers = h3.assign_speakers(beats, subjects, refplan)
        # A pov_ref subject with a reference picture flips the whole panel
        # into POV compilation: single merged [Shot 1] with in-shot beat
        # timestamps (the renderers detect the POV subject themselves).
        pov = h3.pov_subject(subjects, refplan) is not None
        prev_beats = list((join.previous or {}).get("beats") or [{}])
        timeline = h3.compute_timeline(
            beats,
            timing.duration_s,
            mode,
            refplan,
            pov=pov,
            start_s=timing.start_s,
            end_s=timing.end_s if timing.dropped else None,
            opening_framing=(
                h3.framing_phrase(prev_beats[-1]) if timing.opening else None
            ),
            opening_cast=(
                prev_beats[-1].get("subject_ids") or [] if timing.opening else []
            ),
            opening_elsewhere=join.new_place,
            opening_moment=opening.moment if opening else "",
        )

        subject_definitions = h3.render_subject_definitions(refplan, subjects, scene)
        summary = h3.render_summary(refplan, panel, subjects, mode, scene)
        retention_analysis = h3.render_retention_analysis(
            refplan, subjects, scene, timeline, beats=beats
        )

        audio_definition_lines = h3.render_audio_definition_lines(
            refplan, speakers, subjects
        )
        if audio_definition_lines:
            subject_definitions = "\n".join(
                [subject_definitions, *audio_definition_lines]
            )
        audio_retention_lines = h3.render_audio_retention_lines(
            refplan, speakers, subjects
        )
        if audio_retention_lines:
            retention_analysis = "\n".join([retention_analysis, *audio_retention_lines])

        # POV suppresses the beats' camera-motion sentences, so the
        # camera_vocab expectations must not demand their phrases.
        expect = h3.build_expectations(
            refplan, speakers, timeline, mode, beats=None if pov else beats
        )

        def _describe(with_timeline: h3.Timeline) -> str:
            return h3.render_detailed_description(
                tree.get("style_block") or "cinematic, live-action",
                beats,
                with_timeline,
                speakers,
                subjects,
                refplan,
                scene,
            )

        def _fallback_sound() -> Tuple[str, str]:
            events = [str(b["sound"]) for b in beats if b.get("sound")]
            if events:
                soundscape = " ".join(f"{e}." for e in events)
            else:
                soundscape = "The scene carries quiet ambient room tone throughout."
            return soundscape, scene.get("music") or "N/A"

        if kept_sound is not None:
            overall_soundscape, non_diegetic_music = kept_sound
        elif deterministic_only or vlm is None:
            overall_soundscape, non_diegetic_music = _fallback_sound()
        else:
            sound_raw = await vlm.generate_text(
                system_prompt=h3.H3_SOUND_SYSTEM,
                user_prompt=h3.build_sound_user_prompt(
                    beats,
                    scene,
                    previous_soundscape=self._previous_soundscape(scene, panel),
                ),
                grammar=h3.SOUND_GRAMMAR,
                temperature=0.4,
                max_tokens=250,
                timeout=120.0,
            )
            sound = h3.validate_sound_response(sound_raw)
            overall_soundscape = sound["overall_soundscape"]
            non_diegetic_music = scene.get("music") or sound["non_diegetic_music"]
            if not scene.get("music"):
                scene["music"] = non_diegetic_music
                await asyncio.to_thread(
                    self.db.set_scene_music_if_unset, scene["id"], non_diegetic_music
                )

        def _document(with_timeline: h3.Timeline) -> str:
            return h3.assemble(
                timeline.alignment_line,
                subject_definitions,
                summary,
                retention_analysis,
                _describe(with_timeline),
                overall_soundscape,
                non_diegetic_music,
            )

        doc = _document(timeline)
        # The opening moment is about the clip before: its camera and wording
        # are not held against this shot's beats.
        issues = h3.lint_h3_prompt(
            _document(replace(timeline, opening_moment="")), expect
        )
        if opening is not None and opening.conflict:
            issues.append(
                h3.LintError(
                    "ending_conflict",
                    "warning",
                    "the take before ends differently from what this shot needs: "
                    f"{opening.conflict}",
                )
            )
        issues.extend(h3.pov_warnings(subjects, refplan))
        names = {s["id"]: s["name"] for s in subjects}
        issues.extend(
            h3.LintError("ambiguous_choice", "warning", problem)
            for problem in wording.lint_choices("the prompt", {"text": doc}, ("text",))
        )
        issues.extend(
            h3.LintError("speech_mismatch", "warning", problem)
            for i, beat in enumerate(beats, 1)
            for problem in wording.lint_speech(
                f"beat {i}", beat, beat.get("dialog") or [], names
            )
        )
        if timing.over_s > 0:
            issues.append(
                h3.LintError(
                    "clip_too_long",
                    "warning",
                    f"the shot is {timing.over_s:.1f}s longer than one clip "
                    "joined this way can be, so its beats are squeezed",
                )
            )
        if pov and join.previous is not None:
            issues.append(
                h3.LintError(
                    "pov_continues",
                    "warning",
                    "a first-person shot starts from its own picture, so it "
                    "should not also continue from the previous shot",
                )
            )
        return doc, issues

    @staticmethod
    def _previous_soundscape(
        scene: Dict[str, Any], panel: Dict[str, Any]
    ) -> Optional[str]:
        """The ambience of the shot before this one in its scene, from its
        compiled prompt."""
        previous: Optional[Dict[str, Any]] = None
        for p in scene["panels"]:
            if p["id"] == panel["id"]:
                break
            previous = p
        if previous is None or not previous.get("video_prompt"):
            return None
        return h3.soundscape_of(previous["video_prompt"])

    # ---- synthesize ----------------------------------------------------

    async def synthesize(
        self,
        storyboard_id: int,
        beat_ids: Optional[List[int]] = None,
        force: bool = False,
    ) -> Dict[str, int]:
        """Compose per-beat prompts, emitting a terminal WS event.

        The route fires this as a fire-and-forget background task (202
        response), so a failure here (e.g. the VLM won't load) would
        otherwise be completely silent to the client. Emits
        ``synthesis_complete`` with the same counts this returns on
        success, or ``synthesis_error`` (and re-raises, for any direct
        caller that isn't going through the fire-and-forget route) on
        failure.
        """
        run = self._begin_run(storyboard_id, "synthesis")
        try:
            try:
                counts = await self._synthesize_locked(
                    storyboard_id, run, beat_ids, force
                )
            except Exception as exc:
                self._emit(
                    "storyboard",
                    "synthesis_error",
                    {"storyboard_id": storyboard_id, "error": str(exc)},
                )
                raise
            self._emit(
                "storyboard",
                "synthesis_complete",
                {"storyboard_id": storyboard_id, **counts},
            )
            return counts
        finally:
            self._end_run(run)

    async def _synthesize_locked(
        self,
        storyboard_id: int,
        run: _Run,
        beat_ids: Optional[List[int]] = None,
        force: bool = False,
    ) -> Dict[str, int]:
        async with self._run_guard(run):
            tree = await asyncio.to_thread(self.db.get_storyboard_tree, storyboard_id)
            if tree is None:
                raise StoryboardError(f"no storyboard with id {storyboard_id}")
            subjects_by_id = {s["id"]: s for s in tree["subjects"]}

            explicit_ids = set(beat_ids) if beat_ids is not None else None
            candidates: List[Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]] = []
            for scene in tree["scenes"]:
                for panel in scene["panels"]:
                    for beat in panel.get("beats") or []:
                        if explicit_ids is not None and beat["id"] not in explicit_ids:
                            continue
                        candidates.append((scene, panel, beat))

            work: List[Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]] = []
            skipped_locked = 0
            for scene, panel, beat in candidates:
                forced_override = (
                    force and explicit_ids is not None and beat["id"] in explicit_ids
                )
                if beat["prompt_locked"] and not forced_override:
                    skipped_locked += 1
                    continue
                work.append((scene, panel, beat))

            counts: Dict[str, int] = {
                "synthesized": 0,
                "fallback": 0,
                "skipped_locked": skipped_locked,
            }
            total = len(work)
            if total == 0:
                return counts

            vlm = self.get_vlm()
            sem: Optional[asyncio.Semaphore] = None
            if vlm is not None:
                model_id = self._pick_vlm_model(vlm)
                await vlm.ensure_started(model_id)
                run.reensure = lambda: vlm.ensure_started(model_id)
                slots = REGISTRY[model_id].parallel_slots if model_id in REGISTRY else 2
                sem = asyncio.Semaphore(slots)

            progress_lock = asyncio.Lock()
            done = 0
            self._progress(run, 0, total)

            async def _one(
                scene: Dict[str, Any], panel: Dict[str, Any], beat: Dict[str, Any]
            ) -> None:
                nonlocal done
                await self._checkpoint(run)
                subjects = [
                    subjects_by_id[sid]
                    for sid in beat["subject_ids"]
                    if sid in subjects_by_id
                ]
                brief = compose_brief(tree, scene, panel, beat, subjects)
                text = brief
                source = "brief"
                if vlm is not None:
                    assert sem is not None
                    system, user = build_render_messages(brief, tree["target_model"])
                    async with sem:
                        await self._checkpoint(run)
                        run.calls += 1
                        try:
                            text = await vlm.generate_text(
                                system_prompt=system,
                                user_prompt=user,
                                temperature=0.6,
                                max_tokens=400,
                                timeout=180.0,
                            )
                            source = "llm"
                        except VlmError:
                            text = brief
                            source = "brief"
                        finally:
                            self._call_done(run)
                prompt = finalize_prompt(text, tree.get("style_block"))
                await asyncio.to_thread(
                    self.db.update_beat,
                    beat["id"],
                    brief=brief,
                    prompt=prompt,
                    prompt_source=source,
                    prompt_locked=0,
                )
                async with progress_lock:
                    done += 1
                    counts["synthesized" if source == "llm" else "fallback"] += 1
                    done_snapshot = done
                self._progress(run, done_snapshot, total)
                self._emit(
                    "storyboard",
                    "synthesis_progress",
                    {
                        "storyboard_id": storyboard_id,
                        "panel_id": panel["id"],
                        "beat_id": beat["id"],
                        "done": done_snapshot,
                        "total": total,
                        "prompt_source": source,
                    },
                )

            await self._gather_run(
                [_one(scene, panel, beat) for scene, panel, beat in work]
            )
            return counts

    # ---- generate ------------------------------------------------------

    async def generate(
        self,
        storyboard_id: int,
        beat_ids: Optional[List[int]] = None,
        only_failed: bool = False,
    ) -> List[int]:
        tree = await asyncio.to_thread(self.db.get_storyboard_tree, storyboard_id)
        if tree is None:
            raise StoryboardError(f"no storyboard with id {storyboard_id}")
        preset_id = tree.get("preset_id")
        if preset_id is None:
            raise StoryboardError("storyboard has no workflow preset")
        preset = await asyncio.to_thread(self.db.get_workflow_preset, preset_id)
        if preset is None:
            raise StoryboardError(f"no workflow preset with id {preset_id}")
        kind = preset["kind"]
        # Resolve from workflow_json rather than the stored bindings
        # snapshot (mirrors generate_video): a preset registered before a
        # newer optional MS_* title existed would otherwise never see the
        # node without re-registration.
        bindings = resolve_bindings(json.loads(preset["workflow_json"]), kind)

        subjects_by_id = {s["id"]: s for s in tree["subjects"]}
        all_beats: List[Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]] = [
            (scene, panel, beat)
            for scene in tree["scenes"]
            for panel in scene["panels"]
            for beat in (panel.get("beats") or [])
        ]
        if beat_ids is not None:
            wanted = set(beat_ids)
            all_beats = [(s, p, b) for s, p, b in all_beats if b["id"] in wanted]
        targets = [(s, p, b) for s, p, b in all_beats if b.get("prompt")]

        if only_failed:
            ids = [b["id"] for _, _, b in targets]
            latest = await asyncio.to_thread(self.db.latest_jobs_for_beats, ids)
            targets = [
                (s, p, b)
                for s, p, b in targets
                if (latest.get(b["id"]) or {}).get("state") == "failed"
            ]

        if not targets:
            return []

        def _primary_subject(beat: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            subject_ids = beat.get("subject_ids") or []
            if not subject_ids:
                return None
            return subjects_by_id.get(subject_ids[0])

        # Negative is now storyboard-level only (beats/panels carry none),
        # so this is checked exactly once rather than per-target.
        effective_negative = tree.get("negative")
        if effective_negative is not None and bindings.negative is None:
            raise StoryboardError(
                f"storyboard {storyboard_id} has a negative prompt but "
                f"preset {preset_id} has no MS_NEGATIVE node"
            )

        # Validate everything before submitting anything (spec §9: half-run
        # avoidance). A bad binding discovered mid-loop would leave earlier
        # beats already queued in ComfyUI with no way to undo that.
        for scene, panel, beat in targets:
            primary = _primary_subject(beat)
            if (
                primary is not None
                and primary.get("lora_name")
                and bindings.lora is None
            ):
                raise StoryboardError(
                    f"beat {beat['id']}'s subject {primary.get('name')!r} has "
                    f"a LoRA but preset {preset_id} has no MS_LORA node"
                )
            if panel.get("image_loras") and bindings.lora_stack is None:
                raise StoryboardError(
                    f"panel {panel['id']} has "
                    f"{len(panel['image_loras'])} image lora(s) but preset "
                    f"{preset_id} has no MS_LORA_STACK node"
                )
            if kind == "ref" and (primary is None or not primary.get("reference_path")):
                raise StoryboardError(
                    f"beat {beat['id']} has no subject reference image for "
                    f"a 'ref' kind preset"
                )

        if tree.get("folder_id") is None:
            async with self._folder_lock:
                # Re-read inside the lock: another generate() call for this
                # storyboard may have created (and published) the folder
                # while this one was waiting to acquire it.
                current = await asyncio.to_thread(self.db.get_storyboard, storyboard_id)
                if current is None:
                    raise StoryboardError(
                        f"storyboard {storyboard_id} vanished during generate"
                    )
                folder_id = current.get("folder_id")
                if folder_id is None:
                    folder = await asyncio.to_thread(
                        self.db.create_folder,
                        str(uuid4()),
                        "manual",
                        f"Storyboard: {tree['name']}",
                    )
                    folder_id = folder["id"] if folder else None
                    await asyncio.to_thread(
                        self.db.update_storyboard,
                        storyboard_id,
                        folder_id=folder_id,
                    )
                    if folder is not None:
                        self._emit("folders", "folder_created", {"folder": folder})
                tree["folder_id"] = folder_id

        if self.unload_vlm_during_generation:
            # Hold the synth lock only around the unload check+call itself
            # -- never across the submit loop below -- so a synthesize()
            # in progress finishes (or at least isn't torn out from under
            # itself) before generate() rips the VLM out from under it.
            # synthesize() acquires the same lock for its whole run, so
            # this simply waits for it to finish rather than racing.
            async with self._synth_lock:
                await self._unload_vlms()

        width, height = bucket_dims(tree["aspect_ratio"], tree["target_model"])
        slug = storyboard_slug(storyboard_id, tree["name"])
        priority = beat_ids is not None and len(beat_ids) == 1

        job_ids: List[int] = []
        for scene, panel, beat in targets:
            committed = await asyncio.to_thread(self.db.count_beat_images, beat["id"])
            # count_beat_images only sees rows already ingested from a
            # finished job. Two generate() calls for the same beat before
            # the first has ingested (e.g. two rerolls back-to-back) would
            # otherwise both read the same committed count and submit an
            # identical seed. Fold in batch_size for every still-pending
            # (queued/running) job against this beat so a second reroll
            # advances the seed even before the first one's outputs land.
            pending_jobs = await asyncio.to_thread(
                self.db.list_generation_jobs,
                states=["queued", "running"],
                beat_ids=[beat["id"]],
                limit=10000,
            )
            variant_base = committed + tree["batch_size"] * len(pending_jobs)
            seed = beat_seed(
                tree["base_seed"], panel["sort_order"], beat["sort_order"], variant_base
            )
            primary = _primary_subject(beat)

            ref_name: Optional[str] = None
            if kind == "ref" and primary is not None:
                ref_path = primary.get("reference_path")
                if ref_path:
                    ref_name = await self.comfy.upload_image(
                        Path(to_native_path(ref_path))
                    )

            params = GenerationParams(
                positive=beat["prompt"],
                seed=seed,
                width=width,
                height=height,
                batch_size=tree["batch_size"],
                negative=effective_negative,
                lora_name=primary.get("lora_name") if primary is not None else None,
                lora_strength=(
                    primary.get("lora_strength") if primary is not None else None
                ),
                loras=panel.get("image_loras") or [],
                ref_image=ref_name,
            )
            output_dir = (
                self.output_root
                / slug
                / f"scene_{scene['sort_order']:02d}"
                / f"panel_{panel['sort_order']:02d}"
                / f"beat_{beat['sort_order']:02d}"
            )
            job_id = await self.comfy.submit(
                preset_id,
                params,
                panel_id=panel["id"],
                beat_id=beat["id"],
                priority=priority,
                output_dir=output_dir,
                output_prefix=expand_name_template(tree.get("image_name_template")),
            )
            job_ids.append(job_id)
        return job_ids

    # ---- generate video --------------------------------------------------

    async def _video_bindings(self, tree: Dict[str, Any]) -> Bindings:
        """The nodes of the board's video workflow; raises when none of its shots
        can be rendered."""
        storyboard_id = tree["id"]
        if tree.get("video_target") != "minimax":
            raise StoryboardError(
                f"storyboard {storyboard_id} has video_target "
                f"{tree.get('video_target')!r} -- video generation only "
                "supports 'minimax'"
            )
        video_preset_id = tree.get("video_preset_id")
        if video_preset_id is None:
            raise StoryboardError(
                "This storyboard has no video workflow. Choose one in "
                "Advanced settings, or register one on the Storyboards page."
            )
        preset = await asyncio.to_thread(self.db.get_workflow_preset, video_preset_id)
        if preset is None:
            raise StoryboardError(f"no workflow preset with id {video_preset_id}")
        if preset["kind"] != "ref2v":
            raise StoryboardError(
                f"preset {video_preset_id} has kind {preset['kind']!r}, "
                "expected 'ref2v'"
            )
        # A preset explicitly tagged for a dialect/mode must match the
        # storyboard's -- an untagged (legacy) preset passes. This is what
        # makes the workflow_presets.video_target/video_mode association
        # binding rather than informational.
        for column, expected in (
            ("video_target", tree.get("video_target")),
            ("video_mode", tree.get("video_mode")),
        ):
            tagged = preset.get(column)
            if tagged and expected and tagged != expected:
                raise StoryboardError(
                    f"preset {video_preset_id} is tagged {column}="
                    f"{tagged!r} but the storyboard uses {expected!r}; pick "
                    "a matching preset in Advanced settings"
                )
        return resolve_bindings(json.loads(preset["workflow_json"]), "ref2v")

    def _shot_problems(
        self,
        tree: Dict[str, Any],
        scene: Dict[str, Any],
        panel: Dict[str, Any],
        before: Optional[Dict[str, Any]],
        bindings: Bindings,
        target_ids: Set[int],
    ) -> List[str]:
        """Why a shot cannot be rendered, its prompt aside ([] when it can).
        ``before``: the shot before it on the board. ``target_ids``: the shots
        rendered in the same run."""
        out: List[str] = []
        video_preset_id = tree["video_preset_id"]
        mode = tree.get("video_mode") or "ref2va"
        picture_slots = [bindings.ref_image, bindings.ref_image_2, bindings.ref_image_3]
        ref_slots = sum(b is not None for b in picture_slots)
        audio_slots = sum(b is not None for b in (bindings.audio, bindings.audio_2))
        if panel.get("video_loras") and bindings.lora_stack is None:
            out.append(
                f"{len(panel['video_loras'])} video lora(s) but preset "
                f"{video_preset_id} has no MS_LORA_STACK node"
            )
        subjects = self._panel_subjects(tree, panel)
        refplan = h3.assign_reference_labels(subjects, scene)
        if len(refplan.picture_labels) > ref_slots:
            out.append(
                f"{len(refplan.picture_labels)} reference picture(s) but preset "
                f"{video_preset_id} provides {ref_slots} ref-image slot(s)"
            )
        speakers = h3.assign_speakers(panel.get("beats") or [], subjects, refplan)
        active_audio = h3.active_audio_refs(refplan, speakers, subjects)
        if len(active_audio) > audio_slots:
            out.append(
                f"{len(active_audio)} active audio reference(s) but preset "
                f"{video_preset_id} provides {audio_slots} audio slot(s)"
            )
        out.extend(
            f"voice reference for {audio_label} ({voice_path}) does not exist on disk"
            for voice_path, audio_label in active_audio
            if not Path(to_native_path(voice_path)).exists()
        )

        previous = joins.board_join(tree, scene, panel).previous
        if previous is not None:
            return out + self._continue_problems(
                panel, previous, bindings, mode, target_ids
            )

        anchor = panel.get("video_anchor")
        if mode in ("i2va", "fl2va") and not anchor:
            out.append(f"video_mode {mode!r} requires a video_anchor")
        if (anchor or mode in ("i2va", "fl2va")) and bindings.first_frame is None:
            out.append("anchor set but the video preset has no MS_FIRST_FRAME node")
        if anchor == "keeper":
            image = _first_beat_keeper(panel)
            if image is None:
                out.append(
                    "video_anchor 'keeper' requires the shot's first beat to have a "
                    "selected keeper image"
                )
            elif _is_video_file(image["file_path"]):
                out.append(
                    "video_anchor 'keeper' requires the shot's first beat's selected "
                    "image to be a still, not a video"
                )
        elif anchor == "prev_last":
            if before is None:
                out.append("video_anchor 'prev_last' requires a previous panel")
            elif joins.chosen_take(before) is None:
                out.append(
                    "video_anchor 'prev_last' requires the previous shot to have a "
                    "rendered take"
                )
        return out

    async def generate_video(
        self,
        storyboard_id: int,
        panel_ids: Optional[List[int]] = None,
        only_failed: bool = False,
        confirm: bool = False,
        replace_pick: bool = False,
    ) -> Dict[str, Any]:
        """Submit ``ref2v`` (H3/MiniMax) jobs for a storyboard's panels.

        Returns ``{"jobs": [job_id, ...], "skipped": [{"panel_id",
        "error"}, ...]}``. Everything statically checkable (missing
        prompt/preset/ref-audio-slot arithmetic/anchor prerequisites) is
        validated upfront -- spec §8/§9 half-run avoidance -- and raised as
        ONE ``StoryboardError`` listing every failing panel. The only
        runtime-only failures (frame extraction, upload I/O) happen inside
        the submit loop and skip just that panel instead of aborting the
        whole run, since the upfront gate already caught everything else.

        A prompt that is out of date is compiled again first. One the user wrote
        is never replaced: rendering it needs ``confirm``
        (``ConfirmRequiredError``), after which it counts as up to date.

        ``replace_pick``: the new takes replace the ones the user picked.
        """
        tree = await asyncio.to_thread(self.db.get_storyboard_tree, storyboard_id)
        if tree is None:
            raise StoryboardError(f"no storyboard with id {storyboard_id}")
        bindings = await self._video_bindings(tree)

        # Full board order (scene sort_order, then panel sort_order) --
        # unfiltered by panel_ids/only_failed -- so a 'prev_last' anchor can
        # always look one panel back regardless of what this call targets.
        flat_panels: List[Tuple[Dict[str, Any], Dict[str, Any]]] = [
            (scene, panel) for scene in tree["scenes"] for panel in scene["panels"]
        ]
        panel_index = {panel["id"]: i for i, (_, panel) in enumerate(flat_panels)}

        targets = flat_panels
        if panel_ids is not None:
            wanted = set(panel_ids)
            targets = [(s, p) for s, p in targets if p["id"] in wanted]

        if only_failed:
            ids = [p["id"] for _, p in targets]
            latest = await asyncio.to_thread(self.db.latest_jobs_for_panels, ids)
            targets = [
                (s, p)
                for s, p in targets
                if (latest.get(p["id"]) or {}).get("state") == "failed"
            ]

        if not targets:
            return {"jobs": [], "skipped": []}

        if await self._freshen_prompts(tree, targets, confirm):
            tree = await asyncio.to_thread(self.db.get_storyboard_tree, storyboard_id)
            if tree is None:
                raise StoryboardError(f"no storyboard with id {storyboard_id}")
            wanted = {p["id"] for _, p in targets}
            flat_panels = [(s, p) for s in tree["scenes"] for p in s["panels"]]
            panel_index = {p["id"]: i for i, (_, p) in enumerate(flat_panels)}
            targets = [(s, p) for s, p in flat_panels if p["id"] in wanted]

        # Validate every target panel before submitting anything. ALL
        # failures are collected -- not just the first -- so a bad batch
        # fails loudly, naming every affected panel in one error.
        # (panel_id, reason) pairs -- identical reasons are grouped into
        # one line at raise time so a board-wide problem ("no compiled
        # video_prompt" x 17 panels) reads as one sentence, not a wall.
        issues: List[Tuple[int, str]] = []
        target_ids = {p["id"] for _, p in targets}
        already_waiting = set(self.waiting_video_panels(storyboard_id))
        for scene, panel in targets:
            pid = panel["id"]
            if not (panel.get("video_prompt") or "").strip():
                issues.append((pid, "it has no video prompt yet"))

            if pid in already_waiting:
                issues.append((pid, "it is already waiting for the shot before it"))
                continue
            if self._must_compile(tree, scene, panel):
                issues.append(
                    (
                        pid,
                        "the shot changed after its prompt was compiled — "
                        "compile it again",
                    )
                )
            idx = panel_index[pid]
            issues.extend(
                (pid, reason)
                for reason in self._shot_problems(
                    tree,
                    scene,
                    panel,
                    flat_panels[idx - 1][1] if idx else None,
                    bindings,
                    target_ids,
                )
            )

        if issues:
            raise StoryboardError(_format_panel_issues(issues, tree))

        await self._ensure_folder(tree)

        if self.unload_vlm_during_generation:
            # See generate()'s identical block: hold the synth lock only
            # around the unload check+call, never across the submit loop.
            async with self._synth_lock:
                await self._unload_vlms()

        # A shot that continues from another shot of this run waits for that
        # shot's new take, so the targets fall into chains. Only the first of
        # each is submitted here; _run_chain submits the rest one by one.
        chains: List[List[Tuple[Dict[str, Any], Dict[str, Any]]]] = []
        for scene, panel in targets:
            previous = joins.board_join(tree, scene, panel).previous
            if previous is not None and previous["id"] in target_ids:
                # Board order: the previous shot is the last one placed.
                chains[-1].append((scene, panel))
            else:
                chains.append([(scene, panel)])

        jobs: List[int] = []
        skipped: List[Dict[str, Any]] = []
        waiting: List[int] = []
        for members in chains:
            scene, panel = members[0]
            pid = panel["id"]
            idx = panel_index[pid]
            prev_panel = flat_panels[idx - 1][1] if idx else None
            ready = joins.chosen_take(prev_panel) if prev_panel else None
            if (
                prev_panel
                and ready
                and (
                    self._must_look(tree, scene, panel, ready)
                    or self._must_rebeat(tree, scene, panel)
                )
            ):
                # Looking at a take and writing from it needs the GPU for a while:
                # not in a request.
                ids = [p["id"] for _, p in members]
                waiting.extend(ids)
                self._start_chain(
                    storyboard_id,
                    bindings,
                    prev_panel["id"],
                    None,
                    ids,
                    take_id=ready["id"],
                )
                continue
            try:
                inputs = await self._video_inputs(
                    tree,
                    scene,
                    panel,
                    ready,
                )
            except Exception as exc:
                logger.warning(
                    "generate_video: panel %s upload/extraction failed: %s", pid, exc
                )
                skipped.append({"panel_id": pid, "error": str(exc)})
                skipped.extend(
                    {
                        "panel_id": p["id"],
                        "error": "the shot it continues from was not rendered",
                    }
                    for _, p in members[1:]
                )
                continue
            if replace_pick:
                inputs["meta"] = {**(inputs.get("meta") or {}), "replace_pick": True}
            job_id = await self._submit_video(tree, scene, panel, bindings, inputs)
            jobs.append(job_id)
            if len(members) > 1:
                rest = [p["id"] for _, p in members[1:]]
                waiting.extend(rest)
                self._start_chain(storyboard_id, bindings, pid, job_id, rest)

        return {"jobs": jobs, "skipped": skipped, "waiting": waiting}

    @staticmethod
    def _must_compile(
        tree: Dict[str, Any], scene: Dict[str, Any], panel: Dict[str, Any]
    ) -> bool:
        """An unlocked prompt that no longer matches its shot. Without a
        fingerprint only the join is known, and age alone is no proof."""
        if panel.get("video_prompt_locked"):
            return False
        if not panel.get("video_input_hash"):
            return joins.join_stale(panel, joins.board_join(tree, scene, panel))
        return plan.prompt_stale(tree, scene, panel)

    async def _freshen_prompts(
        self,
        tree: Dict[str, Any],
        targets: List[Tuple[Dict[str, Any], Dict[str, Any]]],
        confirm: bool,
    ) -> bool:
        """The last check before a render; True when a prompt was written."""
        storyboard_id = int(tree["id"])
        if self.rewriter.rewriting(storyboard_id, bool(tree.get("auto_rewrite"))):
            raise StoryboardError(
                "the story is being rewritten after your last edit — render again "
                "when that is done"
            )
        written_for_older = {
            panel["id"]: {"video_input_hash": plan.video_hash(tree, scene, panel)}
            for scene, panel in targets
            if panel.get("video_prompt_locked")
            and panel.get("video_input_hash")
            and plan.prompt_stale(tree, scene, panel)
        }
        if written_for_older:
            if not confirm:
                n = len(written_for_older)
                raise ConfirmRequiredError(
                    f"{n} shot{'s have a prompt' if n > 1 else ' has a prompt'} you "
                    "wrote for an older version of the story. Render with it as it "
                    "is? (To write a new one instead, unlock the prompt.)"
                )
            await asyncio.to_thread(self.db.set_fingerprints, written_for_older)
        stale = {p["id"] for s, p in targets if self._must_compile(tree, s, p)}
        if stale:
            if self._runs:
                raise StoryboardError(
                    "a prompt is out of date and another storyboard run is still "
                    "going — render again when it is done"
                )
            await self.rewriter.refresh_prompts(
                storyboard_id,
                allow_model=self.get_vlm() is not None,
                panel_ids=stale,
            )
        return bool(stale or written_for_older)

    @staticmethod
    def _continue_problems(
        panel: Dict[str, Any],
        previous: Mapping[str, Any],
        bindings: Bindings,
        mode: str,
        target_ids: Set[int],
    ) -> List[str]:
        """Why a shot cannot continue from the previous one ([] when it can)."""
        out: List[str] = []
        if not bindings.can_continue:
            out.append(
                "it continues from the previous shot but the video preset has "
                "no MS_CONTEXT_LATENT, MS_CONTEXT and MS_SAVE_LATENT nodes "
                "(register data/workflows/minimax_ref2va_continue_api.json)"
            )
        if mode in ("i2va", "fl2va") or panel.get("video_anchor"):
            out.append(
                "it continues from the previous shot, so it cannot also start "
                "from an anchor picture"
            )
        if previous["id"] not in target_ids:
            take = joins.chosen_take(previous)
            if take is None:
                out.append("the previous shot has no take to continue from")
            elif not take.get("latent_path") or not (
                latent_file(take["latent_path"]).is_file()
            ):
                out.append(
                    "the previous shot's chosen take has no saved latent to "
                    "continue from — render that shot again with this preset"
                )
        return out

    async def _ensure_folder(self, tree: Dict[str, Any]) -> None:
        """Give the storyboard its library folder if it has none yet."""
        if tree.get("folder_id") is not None:
            return
        storyboard_id = tree["id"]
        async with self._folder_lock:
            # Re-read inside the lock: another run for this storyboard may
            # have created (and published) the folder while this one waited.
            current = await asyncio.to_thread(self.db.get_storyboard, storyboard_id)
            if current is None:
                raise StoryboardError(f"storyboard {storyboard_id} no longer exists")
            folder_id = current.get("folder_id")
            if folder_id is None:
                folder = await asyncio.to_thread(
                    self.db.create_folder,
                    str(uuid4()),
                    "manual",
                    f"Storyboard: {tree['name']}",
                )
                folder_id = folder["id"] if folder else None
                await asyncio.to_thread(
                    self.db.update_storyboard, storyboard_id, folder_id=folder_id
                )
                if folder is not None:
                    self._emit("folders", "folder_created", {"folder": folder})
            tree["folder_id"] = folder_id

    def _video_dir(self, tree: Dict[str, Any]) -> Path:
        """Rendered clips land under the storyboard's configured library
        directory when one is set (validated against config at PATCH time),
        else under comfy.output_root."""
        root = (
            Path(to_native_path(tree["video_output_dir"]))
            if tree.get("video_output_dir")
            else self.output_root
        )
        slug = storyboard_slug(tree["id"], tree["name"])
        return root / slug

    def _scene_video_dir(self, tree: Dict[str, Any], scene: Dict[str, Any]) -> Path:
        return self._video_dir(tree) / f"scene_{scene['sort_order']:02d}"

    async def _video_inputs(
        self,
        tree: Dict[str, Any],
        scene: Dict[str, Any],
        panel: Dict[str, Any],
        prev_take: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Upload what one clip needs; returns GenerationParams fields.
        ``prev_take`` is the previous shot's take, used only by a shot that
        continues or that starts from its last frame."""
        subjects = self._panel_subjects(tree, panel)
        refplan = h3.assign_reference_labels(subjects, scene)
        speakers = h3.assign_speakers(panel.get("beats") or [], subjects, refplan)
        out: Dict[str, Any] = {
            # Stored POSIX (/mnt/d/...), like every media path.
            "ref_images": [
                await self.comfy.upload_file(Path(to_native_path(path)))
                for path, _label in refplan.picture_labels
            ],
            "audio_refs": [
                await self.comfy.upload_file(Path(to_native_path(path)))
                for path, _label in h3.active_audio_refs(refplan, speakers, subjects)
            ],
        }

        join = joins.board_join(tree, scene, panel)
        if join.previous is not None:
            if prev_take is None or not prev_take.get("latent_path"):
                raise StoryboardError(
                    "the previous shot's take has no saved latent to continue from"
                )
            drop = joins.drops_tail(tree, prev_take)
            out["context_latent"] = await self.comfy.upload_file(
                latent_file(prev_take["latent_path"])
            )
            out["context_frames"] = joins.HELD_FRAMES
            out["geiru_drop"] = drop
            out["meta"] = {
                "continued_from_video_id": prev_take["id"],
                "geiru_drop": drop,
            }
            return out

        anchor = panel.get("video_anchor")
        if anchor == "keeper":
            image = _first_beat_keeper(panel)
            assert image is not None  # validated by generate_video
            out["first_frame"] = await self.comfy.upload_file(Path(image["file_path"]))
        elif anchor == "prev_last":
            assert prev_take is not None  # validated by generate_video
            # Outside any scanned folder, and gone right after the upload.
            tmp_dir = Path(tempfile.mkdtemp(prefix="ms-videogen-"))
            try:
                frame_path = tmp_dir / f"panel_{panel['id']}_frame.png"
                # extract_last_frame shells out to ffmpeg via a blocking
                # subprocess.run -- run it off the event loop.
                await asyncio.to_thread(
                    extract_last_frame, Path(prev_take["file_path"]), frame_path
                )
                out["first_frame"] = await self.comfy.upload_file(frame_path)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
        return out

    async def _submit_video(
        self,
        tree: Dict[str, Any],
        scene: Dict[str, Any],
        panel: Dict[str, Any],
        bindings: Bindings,
        inputs: Dict[str, Any],
    ) -> int:
        pid = panel["id"]
        # Rendered clips ingest as panel_videos rows (see
        # _ingest_video_outputs) -- count committed takes there.
        committed = await asyncio.to_thread(self.db.count_panel_videos, pid)
        pending_jobs = await asyncio.to_thread(
            self.db.list_generation_jobs,
            states=["queued", "running"],
            panel_ids=[pid],
            limit=10000,
        )
        width, height = bucket_dims(tree["aspect_ratio"], tree["target_model"])
        timing = joins.board_join(tree, scene, panel).timing
        timed = bindings.duration is not None
        meta = inputs.get("meta") or {}
        inputs = {
            **inputs,
            "meta": {
                **meta,
                "made_from": film.made_from(
                    tree, scene, panel, meta.get("continued_from_video_id")
                ),
                "tail_frames": timing.dropped if timed else 0,
            },
        }
        params = GenerationParams(
            positive=panel["video_prompt"],
            seed=beat_seed(
                tree["base_seed"],
                panel["sort_order"],
                0,
                committed + len(pending_jobs),
            ),
            width=width,
            height=height,
            batch_size=1,
            loras=panel.get("video_loras") or [],
            # On H3's own frame grid, so the workflow has nothing to round and
            # the prompt's timestamps stay true.
            duration_s=timing.duration_s if timed else None,
            **inputs,
        )
        return int(
            await self.comfy.submit(
                tree["video_preset_id"],
                params,
                panel_id=pid,
                output_dir=self._scene_video_dir(tree, scene)
                / f"panel_{panel['sort_order']:02d}",
                output_prefix=expand_name_template(tree.get("video_name_template")),
            )
        )

    # ---- chains of continued shots ----------------------------------------

    def _start_chain(
        self,
        storyboard_id: int,
        bindings: Bindings,
        panel_id: int,
        job_id: Optional[int],
        rest: List[int],
        take_id: Optional[int] = None,
    ) -> None:
        """``rest`` follow on from ``panel_id``: from what ``job_id`` renders, or
        from its take ``take_id``."""
        chain = _VideoChain(storyboard_id, list(rest))
        self._chains.append(chain)
        chain.task = asyncio.get_running_loop().create_task(
            self._run_chain(chain, bindings, panel_id, job_id, take_id)
        )

    def chains_running(self) -> bool:
        return bool(self._chains)

    def film_updating(self, storyboard_id: int) -> bool:
        return self.updater.updating(storyboard_id)

    def film_export(self, storyboard_id: int) -> Optional[Dict[str, int]]:
        """How far a running Export film is; None when there is none."""
        return self.exporter.progress(storyboard_id)

    def waiting_video_panels(self, storyboard_id: int) -> List[int]:
        """Shots that wait for the shot they continue from."""
        return [
            pid
            for c in self._chains
            if c.storyboard_id == storyboard_id
            for pid in c.waiting
        ]

    def _chain_progress(self, storyboard_id: int, error: Optional[str] = None) -> None:
        self._emit(
            "storyboard",
            "video_chain_progress",
            {
                "storyboard_id": storyboard_id,
                "waiting": self.waiting_video_panels(storyboard_id),
                "error": error,
            },
        )

    async def _run_chain(
        self,
        chain: _VideoChain,
        bindings: Bindings,
        panel_id: int,
        job_id: Optional[int],
        ready_take_id: Optional[int] = None,
    ) -> None:
        """Submit a chain's shots one after another, each once the take it
        continues from is in. A problem stops this chain only."""
        error: Optional[str] = None
        try:
            while True:
                if job_id is None:
                    take_id = ready_take_id  # rendered before; its pick stays
                else:
                    take_id = await self._await_take(job_id, panel_id)
                if chain.cancelled:
                    return
                if take_id is None:
                    assert job_id is not None
                    job = await asyncio.to_thread(self.db.get_generation_job, job_id)
                    if job is not None and job["state"] == "cancelled":
                        return
                    if chain.waiting:
                        reason = (job or {}).get("error") or "it produced no video"
                        error = f"the shot before was not rendered ({reason})"
                    return
                # The chain was made from its own new takes: an older pick
                # would no longer match its neighbours.
                if job_id is not None:
                    await asyncio.to_thread(
                        self.db.update_panel, panel_id, selected_video_id=None
                    )
                if not chain.waiting:
                    return
                next_id = chain.waiting[0]
                job_id = await self._submit_next(chain, bindings, panel_id, take_id)
                if chain.cancelled:
                    await self.comfy.cancel(job_id)
                    return
                panel_id = next_id
                chain.waiting.pop(0)
                self._chain_progress(chain.storyboard_id)
        except asyncio.CancelledError:
            raise
        except RunCancelled:
            pass
        except Exception as exc:
            logger.warning(
                "Video chain of storyboard %s stopped: %s", chain.storyboard_id, exc
            )
            error = str(exc)
        finally:
            left = len(chain.waiting)
            if chain in self._chains:
                self._chains.remove(chain)
            if left and error:
                error = (
                    f"{left} shot{'s' if left > 1 else ''} not rendered: {error}. "
                    "Render the next shot to go on from there."
                )
            self._chain_progress(chain.storyboard_id, error if left else None)

    def _must_look(
        self,
        tree: Dict[str, Any],
        scene: Dict[str, Any],
        panel: Dict[str, Any],
        take: Dict[str, Any],
    ) -> bool:
        """Whether a continued shot's prompt still has to learn how the take it
        starts from really ends. A prompt the user wrote is left as it is."""
        return (
            self.get_vlm() is not None
            and not panel.get("video_prompt_locked")
            and joins.board_join(tree, scene, panel).previous is not None
            and endings.needs_reading(tree, panel, take)
        )

    def _must_rebeat(
        self, tree: Dict[str, Any], scene: Dict[str, Any], panel: Dict[str, Any]
    ) -> bool:
        return self.get_vlm() is not None and plan.rebeat_due(tree, scene, panel)

    async def _make_room(self, chain: _VideoChain) -> bool:
        """Whether the model may have the GPU now; the caller holds _synth_lock,
        so no render of this runner is submitted meanwhile."""
        if chain.cancelled:
            raise RunCancelled()
        if await asyncio.to_thread(
            self.db.list_generation_jobs, states=["queued", "running"], limit=1
        ):
            return False
        if self.unload_vlm_during_generation:
            # The video model fills the GPU: it makes room and comes back with
            # the next render.
            await self.comfy.free_memory()
        return True

    async def _rebeat_from_take(
        self, chain: _VideoChain, panel_id: int, take_id: int
    ) -> Tuple[Optional[str], bool]:
        """Write a continued shot's beats and lines again from how the take it
        starts from really ends. Returns a warning, if any, and whether the
        ending is known. A shot whose beats cannot be written keeps the old ones;
        one left without its lines stops the chain."""
        while True:
            while await asyncio.to_thread(
                self.db.list_generation_jobs, states=["queued", "running"], limit=1
            ):
                if chain.cancelled:
                    raise RunCancelled()
                await asyncio.sleep(_IDLE_POLL_S)
            run = self._begin_run(chain.storyboard_id, "compose")
            run.careful = True
            run.cancelled = chain.cancelled
            chain.run = run
            try:
                async with self._run_guard(run):
                    if await self._make_room(chain):
                        return await self._write_from_take(
                            chain, run, panel_id, take_id
                        )
            finally:
                chain.run = None
                self._end_run(run)

    async def _write_from_take(
        self, chain: _VideoChain, run: _Run, panel_id: int, take_id: int
    ) -> Tuple[Optional[str], bool]:
        storyboard_id = chain.storyboard_id
        # The board may have changed while this waited.
        tree, scene, panel = await self._chain_target(storyboard_id, panel_id)
        join = joins.board_join(tree, scene, panel)
        take = joins.chosen_take(join.previous) if join.previous else None
        if (
            take is None
            or take["id"] != take_id
            or not plan.rebeat_due(tree, scene, panel)
        ):
            return None, True
        if endings.stored_reading(tree, take) is None:
            unread = await self._try_reading(
                self.get_vlm(), tree, panel, join, take, judge=False
            )
            if unread is not None:
                return (
                    "the end of the take before could not be looked at "
                    f"({unread}), so the beats and the opening follow the plan",
                    False,
                )
        if scene["id"] not in chain.versioned:
            await asyncio.to_thread(self.db.save_plan_version, scene["id"], "rewrite")
            chain.versioned.add(scene["id"])
        stage = "beats"
        try:
            vlm, sem = await self._start_writer(run)
            for stage in ("beats", "dialogue"):
                made, warnings, extra = await self._run_stage(
                    stage, vlm, sem, storyboard_id, None, [panel_id], False, run
                )
                self._emit(
                    "storyboard",
                    "story_stage_complete",
                    {
                        "storyboard_id": storyboard_id,
                        "stage": stage,
                        "warnings": warnings,
                        **extra,
                    },
                )
                if stage == "beats" and not made:
                    break  # edited meanwhile: the user's beats stay
        except BaseException as exc:
            if stage == "dialogue":
                # Beats without their lines: the next render writes both again.
                await asyncio.shield(
                    asyncio.to_thread(
                        self.db.set_fingerprints, {panel_id: {"beats_take": None}}
                    )
                )
            if isinstance(exc, RunCancelled) or not isinstance(
                exc, (VlmError, TimeoutError, RuntimeError, OSError, ValueError)
            ):
                raise
            logger.warning(
                "Could not write the %s of panel %s from the take before it: %s",
                stage,
                panel_id,
                type(exc).__name__,
            )
            why = str(exc) or type(exc).__name__
            if stage == "dialogue":
                raise StoryboardError(
                    f"the next shot's dialogue could not be written ({why})"
                ) from exc
            return (
                "the beats could not be written again from the end of the take "
                f"before ({why}), so they are the old ones",
                True,
            )
        finally:
            self._emit(
                "storyboard",
                "story_complete",
                {"storyboard_id": storyboard_id, "counts": {}},
            )
        return None, True

    async def _look_at_ending(
        self,
        chain: _VideoChain,
        tree: Dict[str, Any],
        scene: Dict[str, Any],
        panel: Dict[str, Any],
        take: Dict[str, Any],
    ) -> Optional[str]:
        """Have the vision model describe the take's last moment and store it.
        Returns why that did not work; the plan then stands in for it."""
        join = joins.board_join(tree, scene, panel)
        previous = join.previous
        vlm = self.get_vlm()
        if vlm is None or previous is None:
            return "no vision model is set up"
        while True:
            async with self._synth_lock:
                if await self._make_room(chain):
                    return await self._try_reading(vlm, tree, panel, join, take)
            await asyncio.sleep(_IDLE_POLL_S)

    async def _try_reading(
        self,
        vlm: Any,
        tree: Dict[str, Any],
        panel: Dict[str, Any],
        join: joins.ShotJoin,
        take: Dict[str, Any],
        judge: bool = True,
    ) -> Optional[str]:
        """Read the take's ending; the caller holds the model. Returns why it
        did not work. ``judge``: compare the shot's first beat with it, which is
        no use when the beats are about to be written anew."""
        try:
            await self._read_ending(
                vlm, tree, panel, join.previous or {}, take, join.new_place, judge
            )
            return None
        except (VlmError, TimeoutError, RuntimeError, OSError, ValueError) as exc:
            logger.warning(
                "Could not read the ending of take %s: %s",
                take["id"],
                type(exc).__name__,
            )
            return str(exc) or type(exc).__name__

    async def _read_ending(
        self,
        vlm: Any,
        tree: Dict[str, Any],
        panel: Dict[str, Any],
        previous: Mapping[str, Any],
        take: Dict[str, Any],
        elsewhere: bool,
        judge: bool = True,
    ) -> None:
        # What a take shows does not change: beats and prompt follow one reading.
        known = endings.stored_reading(tree, take)
        dropped = joins.DROP_FRAMES if joins.drops_tail(tree, take) else 0
        tmp_dir = Path(tempfile.mkdtemp(prefix="ms-ending-"))
        try:
            frames = await asyncio.to_thread(
                save_last_moments,
                Path(take["file_path"]),
                tmp_dir,
                dropped,
                endings.FRAME_COUNT,
                endings.SPAN_S,
            )
            await vlm.ensure_started(self._pick_vlm_model(vlm))
            cast = endings.ending_cast(tree, previous, panel)
            seconds = [s for _, s in frames]
            looking: Dict[str, Any] = {
                "image_paths": [path for path, _ in frames],
                "temperature": 0.2,
                "max_tokens": 800,
                "timeout": 300.0,
            }

            async def _ask(check: Callable[[str], Any], **prompts: str) -> Any:
                try:
                    return check(await vlm.generate_text(**prompts, **looking))
                except endings.EndingError:
                    return check(await vlm.generate_text(**prompts, **looking))

            if known is not None:
                moment = str(known["moment"])
            else:
                moment = await _ask(
                    endings.validate_ending,
                    system_prompt=endings.CLIP_ENDING_SYSTEM,
                    user_prompt=endings.build_ending_user_prompt(
                        previous, cast, seconds
                    ),
                    grammar=endings.ENDING_GRAMMAR,
                )
            answer: Dict[str, Optional[str]] = {"moment": moment}
            if judge and not elsewhere:
                answer.update(
                    await _ask(
                        lambda raw: endings.validate_bridge(raw, panel),
                        system_prompt=endings.CLIP_BRIDGE_SYSTEM,
                        user_prompt=endings.build_bridge_user_prompt(
                            panel, moment, cast, seconds
                        ),
                        grammar=endings.BRIDGE_GRAMMAR,
                    )
                )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        take["ending"] = endings.pack_reading(
            tree, panel, take, answer, judged=judge or elsewhere
        )
        await asyncio.to_thread(self.db.set_take_ending, take["id"], take["ending"])

    async def _chain_target(
        self, storyboard_id: int, panel_id: int
    ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        """The board as it is now, and one shot of it with its scene."""
        tree = await asyncio.to_thread(self.db.get_storyboard_tree, storyboard_id)
        for scene in (tree or {}).get("scenes") or []:
            for panel in scene["panels"]:
                if tree is not None and panel["id"] == panel_id:
                    return tree, scene, panel
        raise StoryboardError("the next shot was deleted")

    async def _submit_next(
        self, chain: _VideoChain, bindings: Bindings, prev_id: int, take_id: int
    ) -> int:
        """Submit the chain's next shot, as the board is now: the user may
        have edited it while the previous clip rendered."""
        next_id = chain.waiting[0]
        tree, scene, panel = await self._chain_target(chain.storyboard_id, next_id)
        warning: Optional[str] = None
        readable, rewritten = True, False
        if self._must_rebeat(tree, scene, panel):
            warning, readable = await self._rebeat_from_take(chain, next_id, take_id)
            rewritten = readable
            tree, scene, panel = await self._chain_target(chain.storyboard_id, next_id)
        before = joins.board_join(tree, scene, panel).previous
        made = next(
            (v for v in (before or {}).get("videos") or [] if v["id"] == take_id), None
        )
        unread: Optional[str] = None
        looked = (
            readable and made is not None and self._must_look(tree, scene, panel, made)
        )
        if made is not None and looked:
            unread = await self._look_at_ending(chain, tree, scene, panel, made)
            # The board may have changed meanwhile, and the take has its reading.
            tree, scene, panel = await self._chain_target(chain.storyboard_id, next_id)
        if self._must_compile(tree, scene, panel) or (
            looked and unread is None and not panel.get("video_prompt_locked")
        ):
            # ComfyUI was idle when the ending was read, so the model may write a
            # sound section too; otherwise none is loaded beside a render.
            if looked or rewritten or plan.kept_sound(scene, panel) is not None:
                await self.compile_video(
                    chain.storyboard_id, panel_ids=[next_id], reuse_sound=True
                )
            tree, scene, panel = await self._chain_target(chain.storyboard_id, next_id)
        notes = [warning] if warning is not None else []
        if unread is not None:
            notes.append(
                "the end of the take before could not be looked at "
                f"({unread}), so the opening is written from the plan"
            )
        # A prompt that was not compiled again still carries them.
        said = panel.get("video_prompt_warnings") or []
        if any(note not in said for note in notes):
            await asyncio.to_thread(
                self.db.update_panel,
                next_id,
                video_prompt_warnings=json.dumps(
                    [*said, *(note for note in notes if note not in said)]
                ),
            )
        if chain.cancelled:
            raise RunCancelled()
        join = joins.board_join(tree, scene, panel)
        if join.previous is None or join.previous["id"] != prev_id:
            raise StoryboardError("the next shot no longer continues from this one")
        if not (panel.get("video_prompt") or "").strip() or self._must_compile(
            tree, scene, panel
        ):
            raise StoryboardError("the next shot's prompt must be compiled again")
        take = next((v for v in join.previous["videos"] if v["id"] == take_id), None)
        if take is None:
            raise StoryboardError("the take to continue from was deleted")
        if self.unload_vlm_during_generation:
            async with self._synth_lock:
                await self._unload_vlms()
        inputs = await self._video_inputs(tree, scene, panel, take)
        return await self._submit_video(tree, scene, panel, bindings, inputs)

    async def _await_take(self, job_id: int, panel_id: int) -> Optional[int]:
        """The panel_videos id a job produced, or None when it produced none.

        The job may have ended before this is called, or its row may go while
        it waits, so the database is read as well as the events."""
        future = asyncio.get_running_loop().create_future()
        self._take_waiters[job_id] = future
        try:
            while True:
                job = await asyncio.to_thread(self.db.get_generation_job, job_id)
                if job is None or job["state"] in ("failed", "cancelled"):
                    return None
                if job["state"] == "done" and job.get("comfy_prompt_id"):
                    videos = await asyncio.to_thread(
                        self.db.list_panel_videos, panel_id
                    )
                    for video in videos:
                        if video["comfy_prompt_id"] == job["comfy_prompt_id"]:
                            return int(video["id"])
                try:
                    result: Optional[int] = await asyncio.wait_for(
                        asyncio.shield(future), _TAKE_POLL_S
                    )
                    return result
                except asyncio.TimeoutError:
                    continue
        finally:
            self._take_waiters.pop(job_id, None)

    def _take_ready(self, job_id: Any, take_id: Optional[int]) -> None:
        future = self._take_waiters.get(job_id)
        if future is not None and not future.done():
            future.set_result(take_id)

    # ---- joined scene ------------------------------------------------------

    # ---- job-output ingest ----------------------------------------------

    def handle_job_event(self, event: str, payload: Dict[str, Any]) -> None:
        """Registered via ``comfy_client.on_job_event``. Sync; schedules an
        ingest task. Never raises -- mirrors ComfyClient._emit's contract
        that a listener error must not break the event source."""
        if event == "job_update" and payload.get("state") in ("failed", "cancelled"):
            self._take_ready(payload.get("job_id"), None)
        if event != "job_outputs":
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("handle_job_event: no running event loop", exc_info=True)
            return
        task = loop.create_task(self._ingest_outputs(payload))
        self._ingest_tasks.add(task)
        task.add_done_callback(self._ingest_tasks.discard)

    async def _ingest_outputs(self, payload: Dict[str, Any]) -> None:
        job_id = payload.get("job_id")
        if job_id is None:
            return
        job = await asyncio.to_thread(self.db.get_generation_job, job_id)
        if job is None:
            return

        beat_id = job.get("beat_id")
        if beat_id is None:
            # Video jobs carry panel_id only (no beat_id): a rendered clip
            # covers the whole shot, so it ingests as a panel_videos row,
            # not into any beat's candidate list.
            take_id: Optional[int] = None
            try:
                take_id = await self._ingest_video_outputs(job, payload)
            finally:
                self._take_ready(job_id, take_id)
            return

        beat = await asyncio.to_thread(self.db.get_beat, beat_id)
        if beat is None:
            return
        panel_id = beat["panel_id"]

        storyboard_id = await asyncio.to_thread(
            self.db.storyboard_id_for_panel, panel_id
        )
        folder_id: Optional[str] = None
        if storyboard_id is not None:
            storyboard = await asyncio.to_thread(self.db.get_storyboard, storyboard_id)
            if storyboard is not None:
                folder_id = storyboard.get("folder_id")

        try:
            params = json.loads(job["params"])
        except (TypeError, ValueError):
            params = {}
        base = await asyncio.to_thread(self.db.count_beat_images, beat_id)

        # POSIX-normalized paths, used for every internal DB write
        # (set_media_hidden / create_beat_image / add_folder_items all
        # expect -- and themselves normalize to -- the stored form). Kept
        # separate from the WS-facing list below so a to_native_path
        # conversion never leaks into an FK lookup.
        inserted: List[str] = []
        for i, f in enumerate(payload.get("files") or []):
            posix_path = to_posix_path(f)
            try:
                await asyncio.to_thread(self.db.set_media_hidden, posix_path, True)
                await asyncio.to_thread(
                    self.db.create_beat_image,
                    beat_id,
                    file_path=posix_path,
                    seed=params.get("seed"),
                    variant_index=base + i,
                    prompt_used=params.get("positive"),
                    preset_id=job.get("preset_id"),
                    comfy_prompt_id=job.get("comfy_prompt_id"),
                )
                inserted.append(posix_path)
            except Exception:
                logger.warning(
                    "Could not ingest beat image %s for job %s",
                    f,
                    job_id,
                    exc_info=True,
                )

        if not inserted:
            return

        if folder_id is not None:
            await asyncio.to_thread(self.db.add_folder_items, folder_id, inserted)
            self._emit("folders", "folder_items_changed", {"folder_id": folder_id})

        # The WS payload reflects the SAME normalized values that were
        # inserted, converted with to_native_path -- mirroring get_folder's
        # precedent -- rather than the raw, pre-conversion strings from the
        # comfy job_outputs event.
        self._emit(
            "storyboard",
            "beat_images_changed",
            {
                "storyboard_id": storyboard_id,
                "panel_id": panel_id,
                "beat_id": beat_id,
                "files": [to_native_path(p) for p in inserted],
            },
        )

    async def _ingest_video_outputs(
        self, job: Dict[str, Any], payload: Dict[str, Any]
    ) -> Optional[int]:
        """Ingest a video job's rendered clips as panel_videos rows; returns
        the first one's id.

        Mirrors _ingest_outputs' beat-image path, panel-scoped: clips
        ingest hidden like images do — the frontend surfaces hidden clips
        only inside the storyboard's folder view, keeping the main library
        grid clean — with the same folder membership and its own
        ``panel_videos_changed`` WS event.
        """
        panel_id = job.get("panel_id")
        if panel_id is None:
            return None
        job_id = job.get("job_id") or job.get("id")

        storyboard_id = await asyncio.to_thread(
            self.db.storyboard_id_for_panel, panel_id
        )
        folder_id: Optional[str] = None
        if storyboard_id is not None:
            storyboard = await asyncio.to_thread(self.db.get_storyboard, storyboard_id)
            if storyboard is not None:
                folder_id = storyboard.get("folder_id")

        try:
            params = json.loads(job["params"])
        except (TypeError, ValueError):
            params = {}
        base = await asyncio.to_thread(self.db.count_panel_videos, panel_id)
        meta = params.get("meta") or {}
        latent = payload.get("latent")
        first_id: Optional[int] = None

        inserted: List[str] = []
        for i, f in enumerate(payload.get("files") or []):
            posix_path = to_posix_path(f)
            try:
                await asyncio.to_thread(self.db.set_media_hidden, posix_path, True)
                video_id = await asyncio.to_thread(
                    self.db.create_panel_video,
                    panel_id,
                    file_path=posix_path,
                    seed=params.get("seed"),
                    variant_index=base + i,
                    prompt_used=params.get("positive"),
                    preset_id=job.get("preset_id"),
                    comfy_prompt_id=job.get("comfy_prompt_id"),
                    latent_path=Path(latent).name if latent and i == 0 else None,
                    continued_from_video_id=meta.get("continued_from_video_id"),
                    geiru_drop=bool(meta.get("geiru_drop")),
                    tail_frames=meta.get("tail_frames"),
                    made_from=meta.get("made_from"),
                )
                if first_id is None:
                    first_id = int(video_id)
                inserted.append(posix_path)
            except Exception:
                logger.warning(
                    "Could not ingest panel video %s for job %s",
                    f,
                    job_id,
                    exc_info=True,
                )

        if not inserted:
            return None

        if meta.get("replace_pick"):
            await asyncio.to_thread(
                self.db.update_panel, panel_id, selected_video_id=None
            )
        if folder_id is not None:
            await asyncio.to_thread(self.db.add_folder_items, folder_id, inserted)
            self._emit("folders", "folder_items_changed", {"folder_id": folder_id})

        self._emit(
            "storyboard",
            "panel_videos_changed",
            {
                "storyboard_id": storyboard_id,
                "panel_id": panel_id,
                "files": [to_native_path(p) for p in inserted],
            },
        )
        return first_id

    # ---- cancel ----------------------------------------------------------

    async def cancel(self, storyboard_id: int) -> int:
        """Stop everything on this storyboard: writing, chains, clips, export."""
        self.cancel_runs(storyboard_id)
        self.updater.cancel(storyboard_id)
        self.exporter.cancel(storyboard_id)
        for chain in self._chains:
            if chain.storyboard_id == storyboard_id:
                chain.cancelled = True
                if chain.run is not None:
                    chain.run.cancelled = True
        tree = await asyncio.to_thread(self.db.get_storyboard_tree, storyboard_id)
        if tree is None:
            raise StoryboardError(f"no storyboard with id {storyboard_id}")
        panel_ids = [
            panel["id"] for scene in tree["scenes"] for panel in scene["panels"]
        ]
        if not panel_ids:
            return 0
        jobs = await asyncio.to_thread(
            self.db.list_generation_jobs,
            states=["queued", "running"],
            panel_ids=panel_ids,
            # list_generation_jobs defaults to limit=100 -- a storyboard
            # with more in-flight jobs than that would silently under-cancel.
            # Mirrors ComfyClient._rehydrate_jobs's precedent.
            limit=10000,
        )
        for job in jobs:
            await self.comfy.cancel(job["id"])
        return len(jobs)

    # ---- lifecycle ---------------------------------------------------

    async def aclose(self) -> None:
        self.exporter.cancel()
        await self.rewriter.aclose()
        tasks = [c.task for c in self._chains if c.task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._ingest_tasks:
            await asyncio.gather(*self._ingest_tasks, return_exceptions=True)


__all__ = [
    "OneShot",
    "StoryboardRunner",
    "StoryboardError",
    "ConfirmRequiredError",
    "RunCancelled",
]
