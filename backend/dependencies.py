"""FastAPI dependency injection for shared resources."""

import contextlib
from threading import Lock
from typing import TYPE_CHECKING, Any, ContextManager, Dict, Optional

from metascan.cache.thumbnail import ThumbnailCache
from metascan.core.database_sqlite import DatabaseManager
from metascan.utils.app_paths import get_data_dir, get_thumbnail_cache_dir

from backend.config import load_app_config
from backend.services.background.registry import INTERACTIVE_GRACE_S, ProcessRegistry

if TYPE_CHECKING:
    from backend.services.background.embedding import EmbeddingProcess
    from backend.services.background.tagging import TaggingProcess

# `functools.lru_cache` has a race: it releases the cache lock before
# calling the wrapped function, so two concurrent misses with the same
# key both execute the body. On FastAPI startup, the first few incoming
# requests resolve their `Depends(get_db)` in parallel on the thread
# pool — with lru_cache that produced *two* DatabaseManager inits (each
# running the schema migration on a big SQLite file on WSL /mnt/c).
# A classic double-checked lock gives a real singleton.

_db_singleton: Optional[DatabaseManager] = None
_db_lock = Lock()

_thumbnail_cache_singleton: Optional[ThumbnailCache] = None
_thumbnail_cache_lock = Lock()

# True while no library is open (between closing one and opening the next:
# backend/services/library_host.py). A request arriving then must not open
# a database of its own: it gets 503 until the switch is done.
_library_closed = False


def set_library_closed(closed: bool) -> None:
    global _library_closed
    _library_closed = closed


def _refuse_while_closed() -> None:
    if _library_closed:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=503,
            detail={
                "code": "library_switching",
                "message": "The library is being switched; try again in a moment.",
            },
        )


def get_db() -> DatabaseManager:
    """Process-wide DatabaseManager singleton.

    Creating it runs the schema migrations. The server's lifespan creates it
    before accepting any request (``backend/main.py``), so a failed migration
    (``MigrationError``) stops startup with its owner-facing message instead
    of failing request after request; the singleton then stays unset and the
    next start retries the migration."""
    global _db_singleton
    if _db_singleton is not None:
        return _db_singleton
    with _db_lock:
        if _db_singleton is None:
            _refuse_while_closed()
            _db_singleton = DatabaseManager(get_data_dir())
    return _db_singleton


def get_thumbnail_cache() -> ThumbnailCache:
    """Process-wide ThumbnailCache singleton."""
    global _thumbnail_cache_singleton
    if _thumbnail_cache_singleton is not None:
        return _thumbnail_cache_singleton
    with _thumbnail_cache_lock:
        if _thumbnail_cache_singleton is None:
            _refuse_while_closed()
            config = load_app_config()
            size = tuple(config.get("thumbnail_size", [256, 256]))
            _thumbnail_cache_singleton = ThumbnailCache(
                get_thumbnail_cache_dir(), thumbnail_size=size
            )
    return _thumbnail_cache_singleton


_registry_singleton: Optional[ProcessRegistry] = None


def set_registry(registry: Optional[ProcessRegistry]) -> None:
    """Install the background-process registry (FastAPI lifespan)."""
    global _registry_singleton
    _registry_singleton = registry


def get_registry() -> ProcessRegistry:
    if _registry_singleton is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=503, detail="registry not initialized")
    return _registry_singleton


def installed_registry() -> Optional[ProcessRegistry]:
    """The registry, or None where none is installed (route tests)."""
    return _registry_singleton


_import_singleton: Optional[Any] = None


def set_import_process(process: Optional[Any]) -> None:
    """Install the Import process (FastAPI lifespan)."""
    global _import_singleton
    _import_singleton = process


def get_import_process() -> Optional[Any]:
    return _import_singleton


def interactive_vlm_hold(by: str) -> ContextManager[None]:
    """Hold Tagging for one interactive VLM request plus its grace (spec 7).

    A no-op when no registry is installed (tests, a half-started server)."""
    registry = _registry_singleton
    if registry is None:
        return contextlib.nullcontext()
    return registry.hold_for(["tagging"], by=by, grace_s=INTERACTIVE_GRACE_S)


_tagging_singleton: Optional["TaggingProcess"] = None


def set_tagging_process(process: Optional["TaggingProcess"]) -> None:
    """Install the Tagging process (FastAPI lifespan)."""
    global _tagging_singleton
    _tagging_singleton = process


def get_tagging_process() -> Optional["TaggingProcess"]:
    return _tagging_singleton


_embedding_singleton: Optional["EmbeddingProcess"] = None


def set_embedding_process(process: Optional["EmbeddingProcess"]) -> None:
    """Install the Embedding process (FastAPI lifespan)."""
    global _embedding_singleton
    _embedding_singleton = process


def get_embedding_process() -> Optional["EmbeddingProcess"]:
    return _embedding_singleton


_generation_singletons: Dict[str, Any] = {}


def set_generation_process(process_id: str, process: Optional[Any]) -> None:
    """Install (or, with None, remove) the T2I or I2V process (FastAPI lifespan)."""
    if process is None:
        _generation_singletons.pop(process_id, None)
    else:
        _generation_singletons[process_id] = process


def get_generation_process(process_id: str) -> Optional[Any]:
    return _generation_singletons.get(process_id)


_upscale_store: Optional[Any] = None


def set_upscale_store(store: Optional[Any]) -> None:
    """Install the UpscaleStore (FastAPI lifespan)."""
    global _upscale_store
    _upscale_store = store


def get_upscale_store() -> Optional[Any]:
    return _upscale_store


_taste_singleton: Optional[Any] = None


def set_taste_process(process: Optional[Any]) -> None:
    """Install the Taste process (FastAPI lifespan)."""
    global _taste_singleton
    _taste_singleton = process


def get_taste_process() -> Optional[Any]:
    return _taste_singleton


_training_singleton: Optional[Any] = None


def set_training_process(process: Optional[Any]) -> None:
    """Install the Writer training process (FastAPI lifespan)."""
    global _training_singleton
    _training_singleton = process


def get_training_process() -> Optional[Any]:
    return _training_singleton
