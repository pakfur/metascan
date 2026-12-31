"""Joining chosen takes into one video: a scene, or the whole film.

``clip_joins.plan_join`` says what goes in and which frames are cut, for the files
written here and for the preview (``playback``), so both show the same film.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from metascan.core import clip_joins as joins
from metascan.utils.clip_concat import Clip, Stopped, join_clips, measure
from metascan.utils.path_utils import to_native_path, to_posix_path


class _Export:
    """One Export film run."""

    def __init__(self, storyboard_id: int) -> None:
        self.storyboard_id = storyboard_id
        self.cancelled = False
        self.done = 0
        self.total = 0


def _clips(parts: List[joins.JoinPart]) -> List[Clip]:
    return [Clip(Path(p.file_path), p.drop_end, p.continues) for p in parts]


class FilmExporter:
    def __init__(self, runner: Any) -> None:
        self._runner = runner
        self._db = runner.db
        self._exports: List[_Export] = []
        self._join_lock = asyncio.Lock()

    def progress(self, storyboard_id: int) -> Optional[Dict[str, int]]:
        for export in self._exports:
            if export.storyboard_id == storyboard_id:
                return {"done": export.done, "total": export.total}
        return None

    def cancel(self, storyboard_id: Optional[int] = None) -> int:
        hit = [
            e
            for e in self._exports
            if storyboard_id is None or e.storyboard_id == storyboard_id
        ]
        for export in hit:
            export.cancelled = True
        return len(hit)

    async def _tree(self, storyboard_id: int) -> Dict[str, Any]:
        from metascan.core.storyboard_runner import StoryboardError

        tree = await asyncio.to_thread(self._db.get_storyboard_tree, storyboard_id)
        if tree is None:
            raise StoryboardError(f"no storyboard with id {storyboard_id}")
        result: Dict[str, Any] = tree
        return result

    async def join_scene(self, storyboard_id: int, scene_id: int) -> Dict[str, Any]:
        """Join the chosen takes of a scene into one library video."""
        from metascan.core.storyboard_runner import StoryboardError

        tree = await self._tree(storyboard_id)
        scene = next((s for s in tree["scenes"] if s["id"] == scene_id), None)
        if scene is None:
            raise StoryboardError(f"no scene {scene_id} in this storyboard")
        folder = self._runner._scene_video_dir(tree, scene)
        return await self._join(tree, scene_id, folder / "scene_joined")

    async def check(self, storyboard_id: int) -> None:
        """StoryboardError when the film cannot be exported as it is."""
        await self._parts(await self._tree(storyboard_id), None)

    async def export(self, storyboard_id: int) -> Dict[str, Any]:
        """Join the chosen takes of the whole film into one library video. Ends
        with exactly one of ``film_export_complete`` and ``film_export_error``."""
        from metascan.core.storyboard_runner import RunCancelled, StoryboardError

        if self.progress(storyboard_id) is not None:
            raise StoryboardError("the film is already being exported")
        export = _Export(storyboard_id)
        self._exports.append(export)
        loop = asyncio.get_running_loop()

        def _on_thread(done: int) -> None:
            loop.call_soon_threadsafe(_report, done)

        def _report(done: int) -> None:
            export.done = done
            self._emit(
                "film_export_progress", storyboard_id, done=done, total=export.total
            )

        try:
            tree = await self._tree(storyboard_id)
            export.total = len(joins.plan_join(tree)[0])
            _report(0)
            result = await self._join(
                tree,
                None,
                self._runner._video_dir(tree) / "film",
                _on_thread,
                lambda: export.cancelled,
            )
        except Stopped as exc:
            self._emit("film_export_error", storyboard_id, error=str(exc))
            raise RunCancelled() from exc
        except Exception as exc:
            self._emit("film_export_error", storyboard_id, error=str(exc))
            raise
        finally:
            # A task that is cancelled takes ffmpeg down with it.
            export.cancelled = True
            self._exports.remove(export)
        self._emit("film_export_complete", storyboard_id, **result)
        return result

    def _emit(self, event: str, storyboard_id: int, **data: Any) -> None:
        self._runner._emit(
            "storyboard", event, {"storyboard_id": storyboard_id, **data}
        )

    async def _parts(self, tree: Dict[str, Any], scene_id: Optional[int]) -> Any:
        from metascan.core.storyboard_runner import StoryboardError

        parts, warnings = joins.plan_join(tree, scene_id)
        if not parts:
            what = "this storyboard" if scene_id is None else "this scene"
            raise StoryboardError(f"no shot of {what} has a take yet")

        def _missing() -> List[str]:
            paths = [Path(p.file_path) for p in parts]
            return [p.name for p in paths if not p.is_file()]

        missing = await asyncio.to_thread(_missing)
        if missing:
            raise StoryboardError(f"missing video files: {', '.join(missing)}")
        return parts, warnings

    async def _join(
        self,
        tree: Dict[str, Any],
        scene_id: Optional[int],
        stem: Path,
        on_progress: Optional[Callable[[int], None]] = None,
        stopped: Callable[[], bool] = lambda: False,
    ) -> Dict[str, Any]:
        from metascan.core.storyboard_runner import StoryboardError

        runner = self._runner
        parts, warnings = await self._parts(tree, scene_id)
        await runner._ensure_folder(tree)
        async with self._join_lock:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            out_path = stem.with_name(f"{stem.name}_{stamp}.mp4")
            try:
                duration_s = await asyncio.to_thread(
                    join_clips, _clips(parts), out_path, on_progress, stopped
                )
            except Stopped:
                raise
            except (RuntimeError, OSError) as exc:
                raise StoryboardError(f"could not join the clips: {exc}") from exc
        # A new file of our own, not a clip: it stays visible in the library.
        await asyncio.to_thread(runner.comfy.scanner.ingest_file, out_path)
        if tree.get("folder_id") is not None:
            await asyncio.to_thread(
                self._db.add_folder_items,
                tree["folder_id"],
                [to_posix_path(str(out_path))],
            )
            runner._emit(
                "folders", "folder_items_changed", {"folder_id": tree["folder_id"]}
            )
        return {
            "file_path": to_native_path(str(out_path)),
            "duration_s": round(duration_s, 3),
            "clips": len(parts),
            "warnings": warnings,
        }

    async def playback(self, storyboard_id: int) -> Dict[str, Any]:
        """The film as Export film would write it, as a list to play:
        ``shots`` with where each clip starts in the film and where it stops in
        its own file, ``not_filmed`` and ``unreadable`` with the shots left out."""
        tree = await self._tree(storyboard_id)
        parts, _ = joins.plan_join(tree)
        lengths = await asyncio.to_thread(measure, _clips(parts))
        shots: List[Dict[str, Any]] = []
        unreadable: List[int] = []
        at = 0.0
        for part, length in zip(parts, lengths):
            if length is None:
                unreadable.append(part.panel_id)
                continue
            shots.append(
                {
                    "panel_id": part.panel_id,
                    "video_id": part.take_id,
                    "file_path": part.file_path,
                    "start_s": round(at, 4),
                    "duration_s": round(length.seconds, 4),
                    "end_s": round(length.end_s, 4),
                    "drop_end": part.drop_end,
                    "continues": part.continues,
                }
            )
            at += length.seconds
        filmed = {p.panel_id for p in parts}
        return {
            "shots": shots,
            "duration_s": round(at, 4),
            "not_filmed": [
                p["id"]
                for s in tree["scenes"]
                for p in s["panels"]
                if p["id"] not in filmed
            ],
            "unreadable": unreadable,
        }
