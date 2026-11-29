"""The open library, and switching to another one in-process.

The server runs one library at a time. Everything that belongs to it -- the
database, the thumbnail cache, the FAISS index, the background processes,
the runners, the ComfyUI client -- is started by one async context manager
(``backend.main._library_services``). ``LibraryHost`` enters it for the
active library at startup and, to switch, leaves it (the same shutdown a
server stop runs), resets what module singletons remember of the old
library (``reset_library_state``), points ``app_paths`` at the new folder
and enters it again.

A switch (or renaming the open library, which closes and reopens it) is
refused with ``LibraryBusy`` while work that must not be cut short runs:
a scan, an index build, writer training, ComfyUI jobs, T2I batches,
storyboard or upscale runs, a scorecard, a library data import or an
originals move (``switch_blockers``). Interruptible work (Import's polling,
hygiene, tagging, hindsight briefs) is stopped by the close and resumes
when the library is opened again.

When the new library fails to open (a ``MigrationError``, say), the old
one is reopened and the error is reported; when that fails too the server
keeps running with no library open and every request that needs one fails
until the next switch or restart."""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from typing import Any, AsyncContextManager, Callable, Dict, List, Optional

from metascan.core.libraries import LibraryError, LibraryInfo, LibraryRegistry
from metascan.utils import app_paths

logger = logging.getLogger(__name__)


class LibraryBusy(LibraryError):
    def __init__(self, reasons: List[str]) -> None:
        super().__init__(
            "library_busy",
            "Metascan is busy ("
            + ", ".join(REASON_TEXT.get(r, r) for r in reasons)
            + "): wait for it to finish, or stop it, then try again.",
        )
        self.reasons = reasons


REASON_TEXT: Dict[str, str] = {
    "scan": "a scan is running",
    "index_build": "the similarity index is being built",
    "training": "writer training is running",
    "comfy_jobs": "ComfyUI jobs are queued",
    "t2i_batch": "a text-to-image batch is running",
    "storyboard": "a storyboard is generating",
    "upscale_active": "an upscale is running",
    "scorecard": "a scorecard is rendering",
    "library_transfer": "a library data import is running",
    "originals_move": "upscale originals are being moved",
    "switching": "another library change is in progress",
}


def switch_blockers() -> List[str]:
    """Why the open library cannot be closed now ([] when it can)."""
    from backend.api import comfy, scan, similarity, t2i, upscale
    from backend.api.storyboard import storyboard_busy
    from backend.services import library_transfer_service, scorecard
    from metascan.core.gpu_guard import gpu_reserved

    reasons: List[str] = []

    def probe(name: str, check: Callable[[], Any]) -> None:
        try:
            if check():
                reasons.append(name)
        except Exception:
            logger.exception("Library switch check %s raised; counted as busy", name)
            reasons.append(name)

    probe("scan", scan.scan_running)
    probe("index_build", similarity.is_indexing)
    probe("training", gpu_reserved)

    def comfy_jobs() -> bool:
        client = comfy.get_comfy_client()
        return client is not None and client.has_pending_jobs()

    def t2i_batches() -> bool:
        runner = t2i.get_t2i_runner()
        return runner is not None and bool(runner.active_batches())

    probe("comfy_jobs", comfy_jobs)
    probe("t2i_batch", t2i_batches)
    probe("storyboard", storyboard_busy)
    probe("upscale_active", upscale.upscale_active)
    probe("scorecard", scorecard.scorecard_busy)
    probe("library_transfer", lambda: library_transfer_service.status()["running"])
    probe("originals_move", upscale.originals_moving)
    return reasons


def reset_library_state() -> None:
    """Drop what module singletons remember of the closed library, so the
    next one builds its own from its own folder. Runs after the library's
    services were shut down."""
    import backend.dependencies as deps
    from backend.api import similarity
    from backend.services import hindsight_briefs, library_transfer_service

    with deps._db_lock:
        deps._db_singleton = None
    with deps._thumbnail_cache_lock:
        deps._thumbnail_cache_singleton = None
    similarity.reset_for_library_switch()
    hindsight_briefs.set_briefs_job(None)
    library_transfer_service.reset_for_library_switch()


ServicesFactory = Callable[[], AsyncContextManager[None]]


class LibraryHost:
    """Opens the active library's services and switches between libraries.
    One per server (the lifespan's)."""

    def __init__(self, services: ServicesFactory, registry: LibraryRegistry) -> None:
        self._services = services
        self.registry = registry
        self._stack: Optional[AsyncExitStack] = None
        self._lock = asyncio.Lock()
        self.active: Optional[LibraryInfo] = None
        self.changing = False

    @property
    def is_open(self) -> bool:
        return self._stack is not None

    async def open_initial(self) -> LibraryInfo:
        """Startup: make the registry on the first start (moving the old
        data folder's library into "Default") and open the active library.
        A failure stops the server (a failed migration must)."""
        info = await asyncio.to_thread(
            self.registry.ensure,
            app_paths.get_global_data_dir(),
            app_paths.get_config_path(),
        )
        await self._open(info)
        return info

    async def _open(self, info: LibraryInfo) -> None:
        import backend.dependencies as deps

        home = self.registry.home_of(info)
        await asyncio.to_thread(home.mkdir, parents=True, exist_ok=True)
        app_paths.set_active_library_home(home)
        reset_library_state()
        deps.set_library_closed(False)
        stack = AsyncExitStack()
        try:
            await stack.enter_async_context(self._services())
        except BaseException:
            await stack.aclose()
            deps.set_library_closed(True)
            reset_library_state()
            app_paths.set_active_library_home(None)
            raise
        self._stack = stack
        self.active = info
        logger.info("Library open: %s", info.name)

    async def _close(self) -> None:
        import backend.dependencies as deps

        stack, self._stack = self._stack, None
        if stack is not None:
            try:
                await stack.aclose()
            finally:
                deps.set_library_closed(True)
                reset_library_state()
                app_paths.set_active_library_home(None)
                if self.active is not None:
                    logger.info("Library closed: %s", self.active.name)

    async def close(self) -> None:
        """Server shutdown."""
        async with self._lock:
            await self._close()

    def _check_idle(self) -> None:
        if self.changing:
            raise LibraryBusy(["switching"])
        reasons = switch_blockers() if self.is_open else []
        if reasons:
            raise LibraryBusy(reasons)

    async def _reopen(
        self, target: LibraryInfo, fallback: Optional[LibraryInfo]
    ) -> None:
        """Close the open library and open ``target``; on failure open
        ``fallback`` again and raise ``open_failed``."""
        await self._close()
        try:
            await self._open(target)
            return
        except Exception as exc:
            logger.exception("Opening library %s failed", target.name)
            error = exc
        if fallback is not None:
            try:
                await self._open(fallback)
            except Exception:
                logger.exception(
                    "Reopening library %s failed too; no library is open",
                    fallback.name,
                )
                self.active = None
        raise LibraryError(
            "open_failed",
            f"Could not open the library {target.name!r} "
            f"({type(error).__name__}); the server log has the details.",
        ) from error

    async def switch(self, library_id: str) -> LibraryInfo:
        async with self._lock:
            target = await asyncio.to_thread(self.registry.get, library_id)
            if self.active is not None and self.active.id == target.id and self.is_open:
                return target
            self._check_idle()
            self.changing = True
            try:
                previous = self.active
                await self._reopen(target, previous)
                await asyncio.to_thread(self.registry.set_active, target.id)
                return target
            finally:
                self.changing = False

    async def rename(self, library_id: str, name: object) -> LibraryInfo:
        """Rename a library and its folder; the open one is closed for the
        rename and opened again."""
        async with self._lock:
            info = await asyncio.to_thread(self.registry.get, library_id)
            if self.active is None or self.active.id != info.id:
                return await asyncio.to_thread(self.registry.rename, library_id, name)
            self._check_idle()
            self.changing = True
            try:
                await self._close()
                try:
                    renamed = await asyncio.to_thread(
                        self.registry.rename, library_id, name
                    )
                except Exception:
                    await self._open(info)
                    raise
                await self._reopen_after_rename(renamed, info)
                return renamed
            finally:
                self.changing = False

    async def _reopen_after_rename(
        self, renamed: LibraryInfo, old: LibraryInfo
    ) -> None:
        try:
            await self._open(renamed)
        except Exception as exc:
            logger.exception("Opening the renamed library %s failed", renamed.name)
            self.active = None
            raise LibraryError(
                "open_failed",
                f"The library was renamed but could not be opened "
                f"({type(exc).__name__}); the server log has the details.",
            ) from exc

    async def remove(self, library_id: str) -> List[str]:
        async with self._lock:
            return await asyncio.to_thread(self.registry.remove, library_id)


_host: Optional[LibraryHost] = None


def set_library_host(host: Optional[LibraryHost]) -> None:
    global _host
    _host = host


def get_library_host() -> Optional[LibraryHost]:
    return _host
