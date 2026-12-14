"""Service layer wrapping DatabaseManager for async FastAPI access."""

import asyncio
import logging
from functools import partial
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from send2trash import send2trash

from metascan.cache.thumbnail import ThumbnailCache
from metascan.core.database_sqlite import DatabaseManager
from metascan.core.media import Media
from metascan.core.training_archive import delete_keeping_signal
from metascan.utils.path_utils import to_posix_path

logger = logging.getLogger(__name__)


def _trash_library_file(path: Path) -> None:
    """The library delete's trash step: the OS trash or an error (no
    unlink fallback); a file that is already gone is fine."""
    if path.exists():
        send2trash(str(path))


class MediaService:
    def __init__(self, db: DatabaseManager, thumbnail_cache: ThumbnailCache) -> None:
        self.db = db
        self.thumbnail_cache = thumbnail_cache

    async def get_all_media(self) -> List[Media]:
        return await asyncio.to_thread(self.db.get_all_media_with_details)

    async def get_all_media_summaries(
        self,
        sort: str = "date_added",
        favorites_only: bool = False,
        include_hidden: bool = False,
    ) -> List[Dict[str, Any]]:
        """Lightweight list for the grid — all fields come from materialized
        columns so this stays sub-second regardless of sort."""
        summaries = await asyncio.to_thread(
            partial(
                self.db.get_all_media_summaries,
                favorites_only=favorites_only,
                sort=sort,
                include_hidden=include_hidden,
            )
        )
        if sort == "file_name":
            summaries.sort(key=lambda s: Path(s["file_path"]).name.lower())
        return summaries

    async def get_media(self, file_path: str) -> Optional[Media]:
        return await asyncio.to_thread(self.db.get_media_with_details, Path(file_path))

    async def delete_media(self, file_path: str) -> bool:
        """Delete a media file: a graded image's thumbnail is archived from
        the live file first, then the file goes to the OS trash, then the
        row is deleted and its tombstone keeps the thumbnail's path
        (``training_archive.delete_keeping_signal``). A failed trash raises
        and keeps the row; False when there was no row to delete."""
        path = Path(file_path)
        posix_path = to_posix_path(path)

        def run() -> bool:
            return delete_keeping_signal(
                self.db,
                [path],
                _trash_library_file,
                lambda thumbs: self.db.delete_media(path, thumbs.get(posix_path)),
            )

        return await asyncio.to_thread(run)

    async def delete_media_many(self, file_paths: List[str]) -> Dict[str, List[str]]:
        """Delete several media files, each exactly as ``delete_media`` does
        (archive -> trash -> row), one at a time so a file that fails to
        delete fails alone and never leaves another trashed file with its
        row. Returns ``{"deleted": [...], "failed": [...]}`` in the paths'
        own spelling; a path with no row counts as failed."""
        deleted: List[str] = []
        failed: List[str] = []
        for file_path in dict.fromkeys(file_paths):
            try:
                ok = await self.delete_media(file_path)
            except Exception as e:
                # The type only: an OSError's text quotes the path.
                logger.warning("Batch delete: a file failed (%s)", type(e).__name__)
                ok = False
            (deleted if ok else failed).append(file_path)
        return {"deleted": deleted, "failed": failed}

    async def set_favorite(self, file_path: str, is_favorite: bool) -> bool:
        """★ only: the grade and its reasons are never touched."""
        return await asyncio.to_thread(
            self.db.set_favorite, Path(file_path), is_favorite
        )

    async def get_grade(self, file_path: str) -> Optional[str]:
        """✓ ``pass`` / ✗ ``fail`` / None (``DatabaseManager.get_grade``); a
        failed read raises."""
        return await asyncio.to_thread(self.db.get_grade, file_path)

    async def toggle_favorite(self, file_path: str) -> bool:
        """Flip ★ only (see ``set_favorite``)."""
        return await asyncio.to_thread(self.db.toggle_favorite, Path(file_path))

    async def update_playback_speed(self, file_path: str, speed: float) -> bool:
        return await asyncio.to_thread(
            self.db.update_playback_speed, Path(file_path), speed
        )

    async def get_filter_data(self) -> Dict[str, List[Dict[str, Any]]]:
        return await asyncio.to_thread(self.db.get_filter_data)

    async def get_tag_path_index(self, keys: List[str]) -> Dict[str, List[str]]:
        return await asyncio.to_thread(self.db.get_tag_path_index, keys)

    async def get_filtered_media_paths(self, filters: Dict[str, List[str]]) -> Set[str]:
        return await asyncio.to_thread(self.db.get_filtered_media_paths, filters)

    async def get_favorite_paths(self) -> Set[str]:
        return await asyncio.to_thread(self.db.get_favorite_media_paths)

    async def get_thumbnail_path(self, file_path: str) -> Optional[Path]:
        return await asyncio.to_thread(
            self.thumbnail_cache.get_or_create_thumbnail, Path(file_path)
        )

    async def get_stats(self) -> Dict[str, Any]:
        return await asyncio.to_thread(self.db.get_stats)

    async def get_embedding_stats(self) -> Dict[str, Any]:
        return await asyncio.to_thread(self.db.get_embedding_stats)

    async def get_tags_for_file(self, file_path: str) -> List[Dict[str, str]]:
        rows = await asyncio.to_thread(self.db.get_tags_for_file, Path(file_path))
        return [{"name": name, "source": source} for name, source in rows]

    def media_to_summary_dict(self, media: Media) -> dict:
        """Light payload for list-style responses (grid + viewer).

        Shape matches ``DatabaseManager.get_all_media_summaries`` — only
        materialized columns — so PATCH responses are interchangeable with
        items from the list endpoint; the caller adds the item's ``grade``
        (``get_grade``; not on ``Media``). Heavier detail fields (prompt,
        tags, loras, ...) still arrive through ``GET /api/media/{path}``.
        """
        return {
            "file_path": str(media.file_path),
            "is_favorite": media.is_favorite,
            "is_video": media.is_video,
            "playback_speed": media.playback_speed,
            "width": media.width,
            "height": media.height,
            "file_size": media.file_size,
            "frame_rate": media.frame_rate,
            "duration": media.duration,
            "modified_at": media.modified_at.isoformat() if media.modified_at else None,
            "created_at": media.created_at.isoformat() if media.created_at else None,
            "camera_make": media.camera_make,
            "camera_model": media.camera_model,
            "datetime_original": (
                media.datetime_original.isoformat() if media.datetime_original else None
            ),
            "gps_latitude": media.gps_latitude,
            "gps_longitude": media.gps_longitude,
            "orientation": media.orientation,
        }

    def media_to_dict(self, media: Media) -> dict:
        """Convert a Media object to a JSON-serializable dict for the API."""
        photo_exposure_dict: Optional[Dict[str, Any]] = None
        if media.photo_exposure is not None:
            photo_exposure_dict = {
                "shutter_speed": media.photo_exposure.shutter_speed,
                "aperture": media.photo_exposure.aperture,
                "iso": media.photo_exposure.iso,
                "flash": media.photo_exposure.flash,
                "focal_length": media.photo_exposure.focal_length,
                "focal_length_35mm": media.photo_exposure.focal_length_35mm,
            }
        return {
            "file_path": str(media.file_path),
            "file_name": media.file_name,
            "file_size": media.file_size,
            "width": media.width,
            "height": media.height,
            "format": media.format,
            "created_at": media.created_at.isoformat() if media.created_at else None,
            "modified_at": media.modified_at.isoformat() if media.modified_at else None,
            "metadata_source": media.metadata_source,
            "prompt": media.prompt,
            "negative_prompt": media.negative_prompt,
            "model": media.model,
            "sampler": media.sampler,
            "scheduler": media.scheduler,
            "steps": media.steps,
            "cfg_scale": media.cfg_scale,
            "seed": media.seed,
            "frame_rate": media.frame_rate,
            "duration": media.duration,
            "video_length": media.video_length,
            "tags": media.tags,
            "loras": [
                {"lora_name": lora.lora_name, "lora_weight": lora.lora_weight}
                for lora in media.loras
            ],
            "is_favorite": media.is_favorite,
            "is_video": media.is_video,
            "media_type": media.media_type,
            "playback_speed": media.playback_speed,
            "camera_make": media.camera_make,
            "camera_model": media.camera_model,
            "lens_model": media.lens_model,
            "datetime_original": (
                media.datetime_original.isoformat() if media.datetime_original else None
            ),
            "gps_latitude": media.gps_latitude,
            "gps_longitude": media.gps_longitude,
            "gps_altitude": media.gps_altitude,
            "orientation": media.orientation,
            "photo_exposure": photo_exposure_dict,
        }
