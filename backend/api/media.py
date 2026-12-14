"""Media CRUD and streaming endpoints."""

import asyncio
import logging
import mimetypes
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Dict, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from backend.dependencies import get_db, get_thumbnail_cache
from backend.services.media_service import MediaService
from metascan.core.scorecard_blind import blind_media_detail
from metascan.utils.heic import browser_image, is_heif_path

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["media"])


def _get_service() -> MediaService:
    return MediaService(get_db(), get_thumbnail_cache())


@router.get("/media")
async def list_media(
    sort: str = "date_added",
    favorites_only: bool = False,
    include_hidden: bool = False,
    service: MediaService = Depends(_get_service),
):
    """List all media, optionally sorted and filtered.

    Returns a *very* lightweight summary per item — just enough for the
    grid and viewer status bar. File name, format, and timestamps are
    dropped from the wire payload (client derives ``file_name`` from the
    path; detail view fetches the rest on selection). Generation metadata
    (prompt, model, loras, tags, etc.) is only served by
    ``GET /api/media/{path}``.
    """
    return await service.get_all_media_summaries(
        sort=sort, favorites_only=favorites_only, include_hidden=include_hidden
    )


@router.get("/media/{file_path:path}")
async def get_media(
    file_path: str,
    service: MediaService = Depends(_get_service),
):
    """Get the full detail record for a single media file.

    Tags are taken from the ``indices`` table rather than the serialized
    ``media.data`` blob — CLIP-generated tags are only written to
    ``indices`` via ``add_tag_indices`` and would otherwise be invisible in
    the details panel for files that never had a prompt.
    """
    media = await service.get_media(file_path)
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")
    tags = await service.get_tags_for_file(file_path)
    scorecard = await asyncio.to_thread(get_db().scorecard_for_path, file_path)
    detail = {
        **service.media_to_dict(media),
        "tags": tags,
        # A scorecard image without a grade yet (★ is none): the details
        # panel shows "judge to reveal", and the record carries no prompt or
        # tags.
        "scorecard_id": scorecard["scorecard_id"] if scorecard else None,
        "scorecard_blind": bool(scorecard and scorecard["blind"]),
    }
    return blind_media_detail(detail)


MAX_BATCH_DELETE = 10_000


@router.post("/media-batch/delete")
async def delete_media_batch(
    body: dict,
    service: MediaService = Depends(_get_service),
):
    """Delete several media files (Select mode's Delete). Body
    ``{paths: [str, ...]}``; each file goes the single delete's way (archive
    -> trash -> row, tombstones keep its ratings). Answers
    ``{status: "deleted", deleted: [...], failed: [...]}``: a file that could
    not be deleted is listed in ``failed`` and the others still go."""
    paths = body.get("paths")
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise HTTPException(status_code=422, detail="paths must be a list of strings")
    if len(paths) > MAX_BATCH_DELETE:
        raise HTTPException(
            status_code=422, detail=f"At most {MAX_BATCH_DELETE} paths per request"
        )
    result = await service.delete_media_many(paths)
    return {"status": "deleted", **result}


@router.delete("/media/{file_path:path}")
async def delete_media(
    file_path: str,
    service: MediaService = Depends(_get_service),
):
    """Delete a media file (moves to trash) and remove from database."""
    success = await service.delete_media(file_path)
    if not success:
        raise HTTPException(status_code=404, detail="Media not found or delete failed")
    return {"status": "deleted"}


@router.patch("/media/{file_path:path}")
async def update_media(
    file_path: str,
    body: dict,
    service: MediaService = Depends(_get_service),
):
    """Update media fields (favorite, playback_speed). ``is_favorite`` is the
    legacy ★ route: it sets ★ only -- never the grade or its reasons, and
    never the scorecard check (★ is not a grade)."""
    if "is_favorite" in body:
        await service.set_favorite(file_path, body["is_favorite"])
    if "playback_speed" in body:
        await service.update_playback_speed(file_path, body["playback_speed"])
    media = await service.get_media(file_path)
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")
    # A summary row like the list's, grade included: the grid merges this
    # answer over its row. When the grade can't be read the key is left
    # out rather than answered as null, so the row keeps its badge.
    summary = service.media_to_summary_dict(media)
    try:
        summary["grade"] = await service.get_grade(file_path)
    except Exception:
        logger.warning(
            "Could not read the grade for the favorite answer of %s",
            file_path,
            exc_info=True,
        )
    return summary


def _revalidated(path: Path) -> Dict[str, str]:
    """A file may be swapped under the same URL (an upscale, a revert), so the
    browser asks each time; an ETag keeps that a cheap 304."""
    st = path.stat()
    return {
        "Cache-Control": "no-cache",
        "ETag": f'"{st.st_mtime_ns:x}-{st.st_size:x}"',
    }


def _not_modified(request: Request, headers: Dict[str, str]) -> Optional[Response]:
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    return None


# Recent HEIC/HEIF conversions, keyed by (path, mtime_ns, size): the viewer
# and its neighbours ask for the same file more than once. Bounded by bytes.
CONVERTED_CACHE_BYTES = 64 * 1024 * 1024
_converted: "OrderedDict[Tuple[str, int, int], Tuple[bytes, str]]" = OrderedDict()
_converted_bytes = 0
_converted_lock = threading.Lock()


def _browser_image_cached(path: Path, mtime_ns: int, size: int) -> Tuple[bytes, str]:
    global _converted_bytes
    key = (str(path), mtime_ns, size)
    with _converted_lock:
        hit = _converted.get(key)
        if hit is not None:
            _converted.move_to_end(key)
            return hit
    result = browser_image(path)
    with _converted_lock:
        if key not in _converted and len(result[0]) <= CONVERTED_CACHE_BYTES:
            _converted[key] = result
            _converted_bytes += len(result[0])
            while _converted_bytes > CONVERTED_CACHE_BYTES:
                _, (data, _type) = _converted.popitem(last=False)
                _converted_bytes -= len(data)
    return result


async def _converted_response(path: Path, request: Request) -> Optional[Response]:
    """A HEIC/HEIF file as a JPEG (or PNG) a browser can show.

    Chrome, Edge and Firefox cannot decode ``image/heic`` in an ``<img>``:
    sent as is, the viewer shows a broken image while the grid's JPEG
    thumbnail looks fine. The ETag differs from the raw file's, so a
    browser holding the old HEIC bytes revalidates to the new image rather
    than a 304. A Range request gets the whole image (a 200 is a valid
    answer to one). None when the file can't be converted: the caller
    serves it as is (Safari still shows it).
    """
    st = path.stat()
    headers = {
        "Cache-Control": "no-cache",
        "ETag": f'"browser-1-{st.st_mtime_ns:x}-{st.st_size:x}"',
    }
    unchanged = _not_modified(request, headers)
    if unchanged is not None:
        return unchanged
    try:
        data, media_type = await asyncio.to_thread(
            _browser_image_cached, path, st.st_mtime_ns, st.st_size
        )
    except Exception as exc:
        logger.warning(
            "Could not convert %s for the browser (%s); serving it as is",
            path.name,
            type(exc).__name__,
        )
        return None
    return Response(content=data, media_type=media_type, headers=headers)


@router.get("/stream/{file_path:path}")
async def stream_file(file_path: str, request: Request):
    """Serve a media file with HTTP Range support for streaming.

    HEIC/HEIF images are served converted (``_converted_response``)."""
    path = Path(file_path)
    if not path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    if is_heif_path(path):
        converted = await _converted_response(path, request)
        if converted is not None:
            return converted

    file_size = path.stat().st_size
    content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    cache = _revalidated(path)
    unchanged = _not_modified(request, cache)
    if unchanged is not None:
        return unchanged

    range_header = request.headers.get("range")
    if range_header:
        # Parse Range header
        range_str = range_header.replace("bytes=", "")
        range_parts = range_str.split("-")
        start = int(range_parts[0]) if range_parts[0] else 0
        end = int(range_parts[1]) if range_parts[1] else file_size - 1
        content_length = end - start + 1

        def iter_file():
            with open(path, "rb") as f:
                f.seek(start)
                remaining = content_length
                while remaining > 0:
                    chunk_size = min(8192, remaining)
                    data = f.read(chunk_size)
                    if not data:
                        break
                    remaining -= len(data)
                    yield data

        return StreamingResponse(
            iter_file(),
            status_code=206,
            media_type=content_type,
            headers={
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(content_length),
                **cache,
            },
        )

    return FileResponse(
        path,
        media_type=content_type,
        headers={
            "Accept-Ranges": "bytes",
            "Content-Length": str(file_size),
            **cache,
        },
    )


@router.get("/thumbnails/{file_path:path}")
async def get_thumbnail(
    file_path: str,
    request: Request,
    service: MediaService = Depends(_get_service),
):
    """Serve a cached thumbnail, generating it if needed."""
    thumbnail_path = await service.get_thumbnail_path(file_path)
    if not thumbnail_path or not thumbnail_path.exists():
        raise HTTPException(status_code=404, detail="Thumbnail not available")
    cache = _revalidated(thumbnail_path)
    unchanged = _not_modified(request, cache)
    if unchanged is not None:
        return unchanged
    return FileResponse(thumbnail_path, media_type="image/jpeg", headers=cache)
