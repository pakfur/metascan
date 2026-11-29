"""Libraries: list, create, rename, switch and remove (metascan/core/libraries.py,
backend/services/library_host.py).

Every change is broadcast on the ``libraries`` channel: ``libraries_changed {}``
after a create, rename or remove (refetch ``GET /api/libraries``), and
``library_switched {id, name}`` after the open library changed (every tab
reloads: everything it shows belonged to the old library)."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, NoReturn, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.config import load_global_config
from backend.services.library_host import (
    LibraryBusy,
    LibraryHost,
    get_library_host,
    switch_blockers,
)
from backend.ws.manager import ws_manager
from metascan.core.libraries import LibraryError, LibraryInfo, new_library_config

router = APIRouter(prefix="/api/libraries", tags=["libraries"])

_STATUS = {
    "invalid_name": 400,
    "library_not_found": 404,
    "name_taken": 409,
    "folder_exists": 409,
    "library_active": 409,
    "last_library": 409,
    "library_busy": 409,
    "rename_failed": 409,
    "open_failed": 500,
}


class CreateBody(BaseModel):
    name: str
    switch: bool = False


class RenameBody(BaseModel):
    name: str


def _host() -> LibraryHost:
    host = get_library_host()
    if host is None:
        raise HTTPException(status_code=503, detail="libraries are not available")
    return host


def _raise(exc: LibraryError) -> NoReturn:
    detail: Dict[str, Any] = {"code": exc.code, "message": exc.message}
    if isinstance(exc, LibraryBusy):
        detail["reasons"] = exc.reasons
    raise HTTPException(status_code=_STATUS.get(exc.code, 400), detail=detail)


def _row(host: LibraryHost, info: LibraryInfo) -> Dict[str, Any]:
    return {**info.to_dict(), "path": str(host.registry.home_of(info))}


def _listing(host: LibraryHost) -> Dict[str, Any]:
    libraries = host.registry.list()
    active = host.active
    return {
        "active_id": active.id if active is not None else None,
        "libraries": [_row(host, info) for info in libraries],
        "libraries_dir": str(host.registry.libraries_dir),
    }


@router.get("")
async def list_libraries() -> Dict[str, Any]:
    host = _host()
    listing = await asyncio.to_thread(_listing, host)
    listing["busy"] = switch_blockers() if host.is_open else []
    return listing


@router.post("")
async def create_library(body: CreateBody) -> Dict[str, Any]:
    host = _host()
    try:
        template = new_library_config(await asyncio.to_thread(load_global_config))
        info = await asyncio.to_thread(host.registry.create, body.name, template)
    except LibraryError as exc:
        _raise(exc)
    ws_manager.broadcast_sync("libraries", "libraries_changed", {})
    switched: Optional[str] = None
    if body.switch:
        await _switch(host, info.id)
        switched = info.id
    return {"library": _row(host, info), "switched": switched is not None}


async def _switch(host: LibraryHost, library_id: str) -> LibraryInfo:
    try:
        info = await host.switch(library_id)
    except LibraryError as exc:
        _raise(exc)
    ws_manager.broadcast_sync(
        "libraries", "library_switched", {"id": info.id, "name": info.name}
    )
    return info


@router.post("/{library_id}/activate")
async def activate_library(library_id: str) -> Dict[str, Any]:
    host = _host()
    info = await _switch(host, library_id)
    return {"library": _row(host, info)}


@router.patch("/{library_id}")
async def rename_library(library_id: str, body: RenameBody) -> Dict[str, Any]:
    host = _host()
    was_active = host.active is not None and host.active.id == library_id
    try:
        info = await host.rename(library_id, body.name)
    except LibraryError as exc:
        _raise(exc)
    ws_manager.broadcast_sync("libraries", "libraries_changed", {})
    if was_active:
        ws_manager.broadcast_sync(
            "libraries", "library_switched", {"id": info.id, "name": info.name}
        )
    return {"library": _row(host, info)}


@router.delete("/{library_id}")
async def remove_library(library_id: str) -> Dict[str, Any]:
    host = _host()
    try:
        kept = await host.remove(library_id)
    except LibraryError as exc:
        _raise(exc)
    ws_manager.broadcast_sync("libraries", "libraries_changed", {})
    return {"status": "deleted", "kept": kept}
