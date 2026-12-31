"""Async wrappers over the storyboard CRUD DB methods.

DatabaseManager is synchronous and guarded by a threading.Lock; route
handlers must never call it directly on the event loop. Every method here
is a thin asyncio.to_thread hop, matching backend/services/comfy_service.py.
A purging delete first archives the graded images it removes
(``training_archive.purge_keeping_signal``); the files go to the trash
after the rows, as before.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from metascan.core.clip_latents import sweep_clip_latents
from metascan.core import clip_joins as joins
from metascan.core import storyboard_film as film
from metascan.core import storyboard_plan as plan
from metascan.core.storyboard_dialogue import SOURCE_LLM
from metascan.core.training_archive import purge_keeping_signal
from metascan.utils.trash import remove_files_to_trash as _remove_files_sync

logger = logging.getLogger(__name__)


class ParentNotFoundError(RuntimeError):
    """A create call referenced a parent row that doesn't exist.

    storyboard_subjects / scenes reference storyboards(id) and panels
    reference scenes(id), all NOT NULL. Rather than let a bad parent id
    surface as a raw sqlite3.IntegrityError (or a 500), the service
    pre-checks the parent and raises this so the route can turn it into a
    404.
    """


class InvalidReferenceError(RuntimeError):
    """A subject's ``reference_path`` doesn't name a row in ``media``.

    ``storyboard_subjects.reference_path`` FKs ``media(file_path)``; an
    unknown path raises ``sqlite3.IntegrityError`` from SQLite. That's not
    actionable as a raw 500, so create/update_subject catch it here and
    the route maps this to a 400.
    """


def _row_exists_sync(db: Any, table: str, row_id: int) -> bool:
    """Cheap existence check for tables with no dedicated getter.

    ``table`` is always a hardcoded literal from call sites in this file,
    never user input, so the f-string is not a SQL-injection surface.
    Mirrors the ``db.lock`` / ``db._get_connection()`` idiom already used
    for ad hoc queries in backend/api/vlm.py's ``_list_paths_for_retag``.
    """
    with db.lock, db._get_connection() as conn:
        row = conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (row_id,)).fetchone()
        return row is not None


class StoryboardService:
    def __init__(self, db: Any) -> None:
        self.db = db

    # ---- storyboards ----------------------------------------------------

    async def list_storyboards(self) -> List[Dict[str, Any]]:
        """Every storyboard with its card, the last edited first."""

        def _run() -> List[Dict[str, Any]]:
            boards = []
            for row in self.db.list_storyboards():
                tree = self.db.get_storyboard_tree(row["id"])
                if tree is not None:
                    boards.append({**row, **film.board_card(tree)})
            return sorted(boards, key=lambda b: (b["edited_at"], b["id"]), reverse=True)

        return await asyncio.to_thread(_run)

    async def create_storyboard(self, **fields: Any) -> int:
        return await asyncio.to_thread(self.db.create_storyboard, **fields)

    async def get_storyboard(self, storyboard_id: int) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self.db.get_storyboard, storyboard_id)

    async def get_storyboard_tree(self, storyboard_id: int) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self.db.get_storyboard_tree, storyboard_id)

    async def update_storyboard(self, storyboard_id: int, **fields: Any) -> None:
        await asyncio.to_thread(self.db.update_storyboard, storyboard_id, **fields)

    async def delete_storyboard(
        self, storyboard_id: int, purge_images: bool = False
    ) -> Tuple[bool, Optional[str]]:
        """Returns ``(deleted, deleted_folder_id)`` -- the route broadcasts
        folder_deleted for the storyboard's library folder, which is
        removed along with the storyboard."""
        ok, purged_files, folder_id = await asyncio.to_thread(
            purge_keeping_signal,
            self.db,
            "storyboard",
            storyboard_id,
            purge_images,
            lambda thumbs: self.db.delete_storyboard(
                storyboard_id, purge_images, thumbs
            ),
        )
        if purged_files:
            await asyncio.to_thread(_remove_files_sync, purged_files)
        await self._sweep_latents()
        return ok, folder_id

    async def _sweep_latents(self) -> None:
        """Best effort: the next start sweeps whatever this leaves."""
        try:
            await asyncio.to_thread(sweep_clip_latents, self.db)
        except Exception:
            logger.warning("Could not tidy the clip latents", exc_info=True)

    # ---- edits a rewrite follows --------------------------------------------

    async def before_edit(self, table: str, row_id: int) -> Optional[int]:
        """Call before changing a row: stores the fingerprints the board lacks,
        so the change can be told from what was there. Returns the storyboard's
        id."""

        def _run() -> Optional[int]:
            storyboard_id: Optional[int] = self.db.storyboard_id_of(table, row_id)
            if storyboard_id is None:
                return None
            tree = self.db.get_storyboard_tree(storyboard_id)
            missing = plan.missing_fingerprints(tree) if tree else {}
            if missing:
                self.db.set_fingerprints(missing)
            return storyboard_id

        return await asyncio.to_thread(_run)

    async def stamp_user_prompt(self, storyboard_id: int, panel_id: int) -> None:
        """The user wrote this shot's prompt for the shot as it is now."""

        def _run() -> None:
            tree = self.db.get_storyboard_tree(storyboard_id)
            for scene in (tree or {}).get("scenes") or []:
                for panel in scene["panels"]:
                    if panel["id"] == panel_id:
                        self.db.set_fingerprints(
                            {
                                panel_id: {
                                    "video_input_hash": plan.video_hash(
                                        tree, scene, panel
                                    )
                                }
                            }
                        )

        await asyncio.to_thread(_run)

    async def keep_take(self, storyboard_id: int, panel_id: int) -> bool:
        """The shot's chosen take counts as filmed from the board as it is now.
        False when it has no take."""

        def _run() -> bool:
            tree = self.db.get_storyboard_tree(storyboard_id)
            made = film.keep_take(tree, panel_id) if tree else None
            if made is None:
                return False
            self.db.set_take_made_from(*made)
            return True

        return await asyncio.to_thread(_run)

    async def match_framing(self, storyboard_id: int, panel_id: int) -> Optional[int]:
        """See ``clip_joins.match_framing``; returns how many beats changed, or
        None when the shot does not continue without a cut."""

        def _find() -> Any:
            tree = self.db.get_storyboard_tree(storyboard_id)
            for scene in (tree or {}).get("scenes") or []:
                for panel in scene["panels"]:
                    if panel["id"] == panel_id:
                        return tree, scene, panel
            return None

        def _run() -> Optional[int]:
            found = _find()
            if found is None:
                return None
            join = joins.board_join(*found)
            if join.previous is None or join.new_place:
                return None
            beats = found[2]["beats"]
            changes = joins.match_framing(join.previous.get("beats") or [], beats)
            for beat, fields in zip(beats, changes):
                if fields:
                    self.db.update_beat(beat["id"], **fields)
            fresh = _find()
            if fresh is not None and beats:
                self.db.set_fingerprints(
                    {
                        panel_id: {
                            "beats_input_hash": plan.beats_hash(*fresh),
                            "beats_take": plan.KEEP_BEATS,
                        }
                    }
                )
            return sum(1 for fields in changes if fields)

        return await asyncio.to_thread(_run)

    async def hand_back(self, panel_id: int) -> None:
        """Make the shot's text, beats and lines Metascan's again: a change of the
        story, one it was kept from following too, may rewrite them."""

        def _run() -> None:
            for beat in self.db.list_beats(panel_id):
                if beat["dialog"]:
                    lines = [{**line, "source": SOURCE_LLM} for line in beat["dialog"]]
                    self.db.update_beat(beat["id"], dialog=lines)
            self.db.update_panel(
                panel_id, plan_locked=0, plan_source="llm", beats_source="llm"
            )
            self.db.set_fingerprints({panel_id: {"beats_take": None}})

        await asyncio.to_thread(_run)

    async def set_board_order(
        self, storyboard_id: int, order: List[Tuple[int, List[int]]]
    ) -> None:
        await asyncio.to_thread(self.db.set_board_order, storyboard_id, order)

    async def clip_owner(self, file_path: str) -> Optional[Dict[str, Any]]:
        """The storyboard and shot of a clip, with the shot's number as shown."""

        def _run() -> Optional[Dict[str, Any]]:
            owner: Optional[Dict[str, Any]] = self.db.find_clip_owner(file_path)
            tree = owner and self.db.get_storyboard_tree(owner["storyboard_id"])
            if not owner or not tree:
                return None
            return {**owner, "number": joins.shot_numbers(tree).get(owner["panel_id"])}

        return await asyncio.to_thread(_run)

    async def restore_plan_version(self, version_id: int) -> Dict[str, Any]:
        return await asyncio.to_thread(self.db.restore_plan_version, version_id)

    # ---- subjects ---------------------------------------------------------

    async def subject_exists(self, subject_id: int) -> bool:
        return await asyncio.to_thread(
            _row_exists_sync, self.db, "storyboard_subjects", subject_id
        )

    async def get_subject(self, subject_id: int) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self.db.get_subject, subject_id)

    async def create_subject(self, storyboard_id: int, **fields: Any) -> int:
        if await self.get_storyboard(storyboard_id) is None:
            raise ParentNotFoundError(f"no storyboard with id {storyboard_id}")
        try:
            return await asyncio.to_thread(
                self.db.create_subject, storyboard_id, **fields
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidReferenceError(
                "reference image is not in the media library"
            ) from exc

    async def update_subject(self, subject_id: int, **fields: Any) -> None:
        try:
            await asyncio.to_thread(self.db.update_subject, subject_id, **fields)
        except sqlite3.IntegrityError as exc:
            raise InvalidReferenceError(
                "reference image is not in the media library"
            ) from exc

    async def subject_references(self, subject_id: int) -> Dict[str, Any]:
        return await asyncio.to_thread(self.db.subject_references, subject_id)

    async def delete_subject(self, subject_id: int, mode: str = "unlink") -> bool:
        ok, purged = await asyncio.to_thread(
            purge_keeping_signal,
            self.db,
            "subject",
            subject_id,
            mode == "purge",
            lambda thumbs: self.db.delete_subject(subject_id, mode, thumbs),
        )
        if purged:
            await asyncio.to_thread(_remove_files_sync, purged)
        return ok

    # ---- scenes -------------------------------------------------------------

    async def scene_exists(self, scene_id: int) -> bool:
        return await asyncio.to_thread(_row_exists_sync, self.db, "scenes", scene_id)

    async def get_scene(self, scene_id: int) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self.db.get_scene, scene_id)

    async def create_scene(self, storyboard_id: int, **fields: Any) -> int:
        if await self.get_storyboard(storyboard_id) is None:
            raise ParentNotFoundError(f"no storyboard with id {storyboard_id}")
        try:
            return await asyncio.to_thread(
                self.db.create_scene, storyboard_id, **fields
            )
        except sqlite3.IntegrityError as exc:
            raise InvalidReferenceError(
                "reference image is not in the media library"
            ) from exc

    async def update_scene(self, scene_id: int, **fields: Any) -> None:
        try:
            await asyncio.to_thread(self.db.update_scene, scene_id, **fields)
        except sqlite3.IntegrityError as exc:
            raise InvalidReferenceError(
                "reference image is not in the media library"
            ) from exc

    async def merge_scenes(self, storyboard_id: int, scene_ids: List[int]) -> int:
        """Fold adjacent scenes into the first; ValueError on bad input
        (translated to 400 by the route)."""
        if await self.get_storyboard(storyboard_id) is None:
            raise ParentNotFoundError(f"no storyboard with id {storyboard_id}")
        return await asyncio.to_thread(self.db.merge_scenes, scene_ids)

    async def delete_scene(self, scene_id: int, purge_images: bool = False) -> bool:
        ok, purged_files = await asyncio.to_thread(
            purge_keeping_signal,
            self.db,
            "scene",
            scene_id,
            purge_images,
            lambda thumbs: self.db.delete_scene(scene_id, purge_images, thumbs),
        )
        if purged_files:
            await asyncio.to_thread(_remove_files_sync, purged_files)
        await self._sweep_latents()
        return ok

    # ---- panels ---------------------------------------------------------

    async def create_panel(self, scene_id: int, **fields: Any) -> int:
        if not await self.scene_exists(scene_id):
            raise ParentNotFoundError(f"no scene with id {scene_id}")
        return await asyncio.to_thread(self.db.create_panel, scene_id, **fields)

    async def get_panel(self, panel_id: int) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self.db.get_panel, panel_id)

    async def update_panel(self, panel_id: int, **fields: Any) -> None:
        await asyncio.to_thread(self.db.update_panel, panel_id, **fields)

    async def delete_panel(self, panel_id: int, purge_images: bool = False) -> bool:
        ok, purged_files = await asyncio.to_thread(
            purge_keeping_signal,
            self.db,
            "panel",
            panel_id,
            purge_images,
            lambda thumbs: self.db.delete_panel(panel_id, purge_images, thumbs),
        )
        if purged_files:
            await asyncio.to_thread(_remove_files_sync, purged_files)
        await self._sweep_latents()
        return ok

    async def panel_exists(self, panel_id: int) -> bool:
        return await asyncio.to_thread(_row_exists_sync, self.db, "panels", panel_id)

    async def panel_has_video(self, panel_id: int, video_id: int) -> bool:
        videos = await asyncio.to_thread(self.db.list_panel_videos, panel_id)
        return any(v["id"] == video_id for v in videos)

    async def delete_panel_video(self, video_id: int) -> bool:
        # A clip is a video: nothing to archive (graded images only).
        ok, purged_files = await asyncio.to_thread(self.db.delete_panel_video, video_id)
        if purged_files:
            await asyncio.to_thread(_remove_files_sync, purged_files)
        await self._sweep_latents()
        return ok

    # ---- beats ------------------------------------------------------------

    async def create_beat(self, panel_id: int, **fields: Any) -> int:
        return await asyncio.to_thread(self.db.create_beat, panel_id, **fields)

    async def get_beat(self, beat_id: int) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self.db.get_beat, beat_id)

    async def update_beat(self, beat_id: int, **fields: Any) -> None:
        await asyncio.to_thread(self.db.update_beat, beat_id, **fields)

    async def delete_beat(self, beat_id: int, purge_images: bool = False) -> bool:
        ok, purged = await asyncio.to_thread(
            purge_keeping_signal,
            self.db,
            "beat",
            beat_id,
            purge_images,
            lambda thumbs: self.db.delete_beat(beat_id, purge_images, thumbs),
        )
        if purged:
            await asyncio.to_thread(_remove_files_sync, purged)
        return ok

    async def select_beat_image(self, beat_id: int, image_id: Optional[int]) -> bool:
        return await asyncio.to_thread(self.db.select_beat_image, beat_id, image_id)

    async def beat_exists(self, beat_id: int) -> bool:
        return await asyncio.to_thread(_row_exists_sync, self.db, "beats", beat_id)
