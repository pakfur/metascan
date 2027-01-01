"""FastAPI application factory for the metascan backend."""

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.config import (
    get_comfy_config,
    get_library_root,
    get_models_config,
    get_server_config,
    get_t2i_config,
    get_taste_config,
    load_app_config,
)
from backend.api import (
    media,
    filters,
    folders,
    judgments,
    categories,
    writers,
    scan,
    similarity,
    duplicates,
    upscale,
    config,
    embeddings,
    models,
    prompt as prompt_api,
    chat as chat_api,
    llm_proxy,
    vlm,
    comfy as comfy_api,
    storyboard as storyboard_api,
    i2v,
    t2i,
    taste as taste_api,
    background as background_api,
    gpu as gpu_api,
    library_transfer as library_transfer_api,
    websocket,
)
from backend.dependencies import (
    get_db,
    get_thumbnail_cache,
    interactive_vlm_hold,
    set_generation_process,
    set_import_process,
    set_taste_process,
    set_training_process,
    set_upscale_store,
    get_embedding_process,
    get_training_process,
    set_registry,
    set_embedding_process,
    set_tagging_process,
)
from backend.services.background.embedding import EmbeddingProcess
from backend.services.background.generation import (
    I2vProcess,
    StoryboardProcess,
    T2iProcess,
    UpscaleProcess,
)
from backend.services.background.hygiene import HygieneProcess
from backend.services.background.idle import ActivityMiddleware, idle_tracker
from backend.services.background.import_process import ImportProcess
from backend.services.background.originals_move import OriginalsMoveProcess
from backend.services.background.registry import ProcessRegistry
from backend.services.background.tagging import TaggingProcess
from backend.services.background.taste import TasteProcess
from backend.services.background.training import WriterTrainingProcess
from backend.services import upscale_folders
from backend.services.gpu_monitor import GpuMonitor
from backend.services.judgments_service import faiss_embedding_lookup
from backend.services.library_transfer_service import clean_leftovers
from backend.services.auto_index import AutoIndexScheduler, generation_busy
from backend.services.taste_examples_service import TasteExamplesService
from backend.services.upscale_service import UpscaleService
from backend.services.taste_service import TasteService
from backend.services.taste_snapshot import (
    apply_pending_taste_snapshot,
    lineage_prune_guard,
)
from backend.services.tombstone_reembed import (
    TombstoneReembedder,
    reembed_blocked,
    reembed_model_key,
)
from backend.ws.manager import ws_manager
from metascan.core.inference_client import InferenceClient
from metascan.core.prompt_store import get_prompt_store
from metascan.core.vlm_client import VlmClient
from backend.api.vlm import (
    get_all_vlm_clients,
    get_vlm_client,
    get_vlm_roles,
    get_writer_adapter_path,
    get_writer_vlm,
    set_vlm_roles,
)
from backend.services.vlm_roles import VlmRoles
from backend.services.scorecard import ScorecardService, set_scorecard_service
from backend.services.training_manager import (
    TrainingManager,
    set_training_manager,
    training_paths_from_config,
)
from metascan.core.gpu_guard import gpu_reserved, set_gpu_reservation
from metascan.core.writer_dataset import caption_resolver
from backend.api.comfy import set_comfy_client
from backend.api.storyboard import set_storyboard_runner
from metascan.core.comfy_client import ComfyClient
from metascan.core.database_sqlite import MigrationError
from metascan.core.clip_latents import clip_latents_dir, sweep_clip_latents
from metascan.core.storyboard_runner import StoryboardRunner
from metascan.core.i2v_runner import I2vRunner
from metascan.core.upscale_runner import UpscaleRunner
from metascan.core.upscale_store import UpscaleStore
from metascan.core.t2i_captions import CaptionStore
from metascan.core.t2i_runner import T2iRunner
from metascan.core.t2i_directions import DIRECTIONS_DIRNAME, SnippetCache
from metascan.core.t2i_wildcards import LibraryCache
from metascan.core.taste_runner import TasteRunner
from metascan.core.vlm_select import vlm_model_installed
from metascan.core.writer_adapters import servable_adapter_files
from metascan.core.scanner import Scanner
from metascan.core.libraries import LibraryRegistry
from metascan.utils.app_paths import (
    get_data_dir,
    get_global_data_dir,
    get_logs_dir,
    get_metascan_home,
)
from backend.services.library_host import LibraryHost, set_library_host
from backend.api import libraries as libraries_api
from metascan.utils.log_files import install_server_log

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# httpx logs every outbound request at INFO. Our VlmClient polls
# llama-server's /health endpoint up to 10×/sec during model load, which
# floods the log with several hundred 503 lines per spawn. Promote to
# WARNING so only genuine HTTP problems show up at the default level.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


def _inject_huggingface_token(token: str) -> None:
    """Expose ``token`` as HF_TOKEN / HUGGING_FACE_HUB_TOKEN so that
    huggingface_hub picks it up both in the server process and in any
    subprocess that inherits the environment."""
    if not token:
        return
    os.environ["HF_TOKEN"] = token
    os.environ["HUGGING_FACE_HUB_TOKEN"] = token


def _wire_vlm_client_status(client: VlmClient) -> None:
    """Bridge VlmClient state transitions onto the ``models`` WS channel.

    Each payload carries ``roles``: the roles (``writer`` / ``general``)
    this client serves right now, so the UI can tell two clients apart."""

    def _roles() -> List[str]:
        roles = get_vlm_roles()
        return list(roles.roles_of(client)) if roles is not None else []

    def on_status(_state: str, payload: Dict[str, Any]) -> None:
        ws_manager.broadcast_sync(
            "models", "vlm_status", {**payload, "roles": _roles()}
        )

    def on_progress(payload: Dict[str, Any]) -> None:
        ws_manager.broadcast_sync(
            "models", "vlm_progress", {**payload, "roles": _roles()}
        )

    client.on_status(on_status)
    client.on_progress(on_progress)


def _new_vlm_client() -> VlmClient:
    """One llama-server supervisor per distinct role model."""
    client = VlmClient()
    _wire_vlm_client_status(client)
    return client


def _wire_inference_client_status(client: InferenceClient) -> None:
    """Bridge inference client state transitions onto the ``models`` WS
    channel so the frontend can render a loading indicator and gate
    content-search submit until the worker is ready."""

    def on_status(_state: str, payload: Dict[str, Any]) -> None:
        ws_manager.broadcast_sync("models", "inference_status", payload)

    def on_progress(payload: Dict[str, Any]) -> None:
        ws_manager.broadcast_sync("models", "inference_progress", payload)

    client.on_status(on_status)
    client.on_progress(on_progress)


async def _event_loop_heartbeat() -> None:
    """Warn when the asyncio loop stalls — a synchronous call on the loop
    thread (CPU-bound work not wrapped in ``to_thread``, a blocking I/O
    call, a GIL-holding C extension) will prevent this coroutine from
    waking on schedule. We ask for a 1 s sleep and report whenever we
    wake up >100 ms late.

    Catches the class of problem that makes every incoming HTTP request
    appear to hang for tens of seconds while the loop is frozen."""
    interval = 1.0
    threshold_ms = 100.0
    last = time.perf_counter()
    hb_logger = logging.getLogger(__name__ + ".heartbeat")
    while True:
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            return
        now = time.perf_counter()
        drift_ms = (now - last - interval) * 1000
        if drift_ms > threshold_ms:
            hb_logger.warning(
                "event loop stalled: slept %.0fms (%.0fms late)",
                (now - last) * 1000,
                drift_ms,
            )
        last = now


async def _open_database() -> None:
    """Lifespan startup, first step: open the DB (and warm the thumbnail
    cache) off the loop. Both do synchronous work (schema migrations +
    index builds for the DB, directory creation + ffmpeg lookup for the
    cache), and the first request must not pay for it.

    A failed migration (``MigrationError``: the v6 backup refused for disk
    space, an error mid-transaction) leaves the ratings untouched
    (user_version unchanged): its owner-facing message is logged and it is
    re-raised, which stops the server before it accepts a request. There
    is no degraded mode -- new code on an unmigrated database would let
    fresh grades be overwritten when the migration later runs."""
    t0 = time.perf_counter()
    try:
        await asyncio.gather(
            asyncio.to_thread(get_db),
            asyncio.to_thread(get_thumbnail_cache),
        )
    except MigrationError as exc:
        logger.critical("Metascan cannot start: %s", exc)
        raise
    logger.info(
        "Warmed DB + thumbnail cache singletons in %.0fms",
        (time.perf_counter() - t0) * 1000,
    )


def _install_lineage_prune_guard(db: Any) -> None:
    """Startup: the T2I / I2V listings prune lineage rows whose media row is
    gone, but not while a full clean is unfinished -- its rescan re-adds the
    media rows one by one (taste_snapshot.py). Its marker and pending file
    live in the database's directory. If the guard can't be built, fall
    back to one that always pauses (fail safe: nothing is pruned until the
    next start). Never raises."""
    try:
        db.set_lineage_prune_guard(lineage_prune_guard(Path(db.db_path)))
        return
    except Exception:
        logger.exception(
            "Failed to install the lineage prune guard; the T2I / I2V lists "
            "prune nothing until the next start"
        )
    try:
        db.set_lineage_prune_guard(lambda: True)
    except Exception:
        logger.exception("Failed to install the fail-safe lineage prune guard")


async def _apply_pending_taste_snapshot(db: Any, data_dir: Path) -> None:
    """Startup: put back ratings left pending by an interrupted full clean
    (backend/services/taste_snapshot.py). Never raises."""
    try:
        counts = await asyncio.to_thread(apply_pending_taste_snapshot, db, data_dir)
        if counts["restored"] or counts["missing"]:
            logger.info(
                "Pending taste snapshot at startup: %d restored, %d still pending",
                counts["restored"],
                counts["missing"],
            )
    except Exception:
        logger.exception("Applying the pending taste snapshot failed")


def _training_broadcast(event: str, data: Dict[str, Any]) -> None:
    """The manager's events: the ``training`` channel, and the Writer
    training process (a failed run sticks until the next one)."""
    ws_manager.broadcast_sync("training", event, data)
    process = get_training_process()
    if process is not None:
        process.record_event(event, data)


def _build_training_manager(
    *,
    db: Any,
    data_dir: Path,
    comfy_client: Any,
    t2i_runner: Any,
    inference_client: Any,
    vlm_roles: Any,
    on_completed: Optional[Callable[[int, bool], Awaitable[None]]] = None,
    hold_background: Optional[Callable[[], Any]] = None,
) -> TrainingManager:
    """Wire the writer training manager to the live services.
    ``on_completed(adapter_id, render_scorecard)`` runs after a completed
    run (the scorecard service's hook)."""
    from backend.api.storyboard import storyboard_busy
    from backend.api.vlm import refresh_writer_adapters
    from backend.services import hindsight_briefs
    from backend.services import scorecard as scorecard_mod

    interrupted: Dict[str, bool] = {"briefs": False}
    restarts: "set[asyncio.Task[None]]" = set()

    async def restart_briefs() -> None:
        job = hindsight_briefs.get_briefs_job()
        try:
            await job.wait()  # the cancelled run winds down first
            job.start()  # resumable: already-briefed images are skipped
            logger.info("Hindsight briefs restarted after writer training")
        except hindsight_briefs.BriefsJobError as exc:
            logger.info("Hindsight briefs not restarted: %s", exc.code)
        except Exception:
            logger.exception("Restarting the hindsight briefs failed")

    async def on_close() -> None:
        # Shutdown: nothing restarts the briefs any more; a scheduled
        # restart is cancelled and awaited.
        interrupted["briefs"] = False
        for task in list(restarts):
            task.cancel()
        if restarts:
            await asyncio.gather(*restarts, return_exceptions=True)

    def on_gpu_released() -> None:
        if not interrupted["briefs"]:
            return
        interrupted["briefs"] = False
        task = asyncio.get_running_loop().create_task(restart_briefs())
        restarts.add(task)
        task.add_done_callback(restarts.discard)

    def dataset_inputs() -> Any:
        cfg = get_t2i_config(load_app_config())
        library, _ = t2i_runner.library.get()
        return (
            get_prompt_store(),
            cfg["content_mode"],
            caption_resolver(library, cfg["identity"]),
        )

    def gpu_busy() -> List[str]:
        reasons: List[str] = []
        if comfy_client.has_pending_jobs():
            reasons.append("comfy_jobs")
        if t2i_runner.active_batches():
            reasons.append("t2i_batch")
        if storyboard_busy():
            reasons.append("storyboard")
        if similarity.is_indexing():
            reasons.append("index_build")
        if upscale.upscale_active():
            reasons.append("upscale_active")
        if scorecard_mod.scorecard_busy():
            reasons.append("scorecard")
        return reasons

    async def release_gpu() -> None:
        # No new GPU work can start (the lock is already held): stop what
        # runs on the VLMs, then unload every VLM and the CLIP worker.
        # A post-scan tag drain mid-batch ends at the explicit unload (its
        # files stay queued); one still waiting waits out the lock.
        job = hindsight_briefs.peek_briefs_job()
        if job is not None and job.cancel():
            interrupted["briefs"] = True  # restarted when the GPU is free
        await vlm_roles.shutdown_all()
        try:
            await inference_client.shutdown()
        except Exception:
            logger.exception("Unloading the CLIP worker for training raised")

    manager = TrainingManager(
        db,
        data_dir,
        dataset_inputs=dataset_inputs,
        gpu_busy=gpu_busy,
        release_gpu=release_gpu,
        refresh_adapters=refresh_writer_adapters,
        broadcast=_training_broadcast,
        paths=lambda: training_paths_from_config(
            load_app_config(), get_global_data_dir()
        ),
        vram_cap=lambda: (load_app_config().get("models") or {}).get(
            "writer_train_vram_cap_gb"
        ),
        on_gpu_released=on_gpu_released,
        on_completed=on_completed,
        hold_background=hold_background,
    )
    manager.add_close_hook(on_close)
    return manager


async def _install_training(manager: TrainingManager) -> None:
    """Lifespan startup: install the manager and the GPU reservation,
    recover runs a stopped server left running (stopping an orphaned
    worker), and make the hindsight briefs wait out the lock."""
    from backend.services.hindsight_briefs import get_briefs_job

    set_training_manager(manager)
    set_gpu_reservation(manager.gpu_locked)
    await manager.recover()
    get_briefs_job().blocked = manager.gpu_locked


async def _uninstall_training(manager: TrainingManager) -> None:
    """Lifespan shutdown (first: completing a run refreshes the writer, so
    the VLMs must still be alive): pause the worker, then clear."""
    try:
        await manager.aclose()
    except Exception:
        logger.exception("Training manager shutdown raised")
    set_training_manager(None)
    set_gpu_reservation(None)


def _build_reembedder(
    *,
    client: InferenceClient,
    taste_runner: TasteRunner,
    taste_service: TasteService,
    t2i_runner: Any,
    comfy_client: Any,
) -> TombstoneReembedder:
    """Wire the tombstone re-embedder (backend/services/tombstone_reembed.py)
    to the live services.

    Deleted graded images need a CLIP vector for the index's model (the
    scorer and the pass diversity read no other): after a CLIP switch, or
    when one was deleted with the index out of memory, it is computed from
    the archived thumbnail through the live CLIP worker, only while no
    writer training, generation or index build wants the GPU. New vectors
    make the scorer due for a retrain; progress is the taste status's
    ``reembed`` and the ``taste`` channel's ``reembed_progress``."""

    def model_key() -> Optional[str]:
        # Both read files: the re-embedder calls this in a worker thread.
        return reembed_model_key(
            taste_runner.index_model_key(), similarity.clip_worker_settings()[0]
        )

    reembedder = TombstoneReembedder(
        get_db(),
        client_factory=lambda: client,
        model_key_provider=model_key,
        blocked=lambda: reembed_blocked(
            t2i_runner, comfy_client, similarity.is_indexing
        ),
        on_done=lambda n_added: taste_service.mark_due("reembed"),
        device_provider=lambda: similarity.clip_worker_settings()[1],
        on_progress=lambda progress: ws_manager.broadcast_sync(
            "taste", "reembed_progress", {"reembed": progress}
        ),
    )
    taste_service.set_reembed_status(reembedder.status)
    return reembedder


def _after_embedding_run(
    taste_service: TasteService, reembedder: TombstoneReembedder
) -> Callable[[], None]:
    """The embedding-complete hook: rescore with the taste scorer, then look
    for deleted images missing a vector for the (maybe new) index. It runs
    on the embedding poller's worker thread, so both only schedule work;
    a failed first never skips the second."""

    def hook() -> None:
        try:
            taste_service.schedule_rescore_threadsafe()
        except Exception:
            logger.exception("Scheduling the taste rescore failed")
        reembedder.notify()

    return hook


async def _close_reembedder(
    reembedder: TombstoneReembedder, taste_service: TasteService
) -> None:
    try:
        await reembedder.aclose()
    except Exception:
        logger.exception("Tombstone re-embedder shutdown raised")
    taste_service.set_reembed_status(None)


@asynccontextmanager
async def _library_services(app: FastAPI) -> AsyncIterator[None]:
    """Everything that belongs to the open library, started and stopped as
    one: ``LibraryHost`` enters it at startup and leaves and re-enters it to
    switch libraries (backend/services/library_host.py). ``get_data_dir()``
    is the library's folder by the time this runs."""
    # Before anything else starts: a failed migration stops the server
    # here, and nothing has been started yet that would need stopping.
    await _open_database()

    background_registry = ProcessRegistry(
        get_data_dir() / "background_state.json", background_api.publish_status
    )
    set_registry(background_registry)

    ws_manager.attach_loop(asyncio.get_running_loop())
    similarity.set_server_loop(asyncio.get_running_loop())
    heartbeat_task = asyncio.create_task(_event_loop_heartbeat())

    # Load the YAML-backed prompt store eagerly and start a watcher so
    # edits to data/meta_prompt.yml hot-reload into the running process.
    # Tolerate a missing or malformed file so dev environments without
    # the YAML still boot; the first generate request will surface the
    # error if a prompt key is missing.
    prompt_store = None
    try:
        prompt_store = get_prompt_store()
        prompt_store.start_watching()
        logger.info("prompt-store loaded %d entries", len(prompt_store.keys()))
    except Exception:
        logger.exception("Failed to initialize prompt store; prompt endpoints may 500")

    # Tombstones snapshot a deleted item's CLIP vector from the in-memory
    # FAISS index (never loads it from disk under the DB lock).
    try:
        get_db().set_embedding_lookup(faiss_embedding_lookup)
    except Exception:
        logger.exception("Failed to install tombstone embedding lookup")
    _install_lineage_prune_guard(get_db())

    await _apply_pending_taste_snapshot(get_db(), get_data_dir())
    await asyncio.to_thread(clean_leftovers, get_data_dir())

    # Before anything watches the library: a swap a crash cut short is finished
    # or undone first, so Import never meets it. Files and database only.
    upscale_scanner = Scanner(get_db(), thumbnail_cache=get_thumbnail_cache())
    upscale_store = UpscaleStore(
        get_db(),
        lambda: upscale_folders.original_root(load_app_config()),
        upscale_scanner.read_technical,
        supported=Scanner.SUPPORTED_EXTENSIONS,
    )
    set_upscale_store(upscale_store)
    await asyncio.to_thread(upscale_store.recover)

    app_config = load_app_config()
    models_cfg = get_models_config(app_config)
    _inject_huggingface_token(models_cfg["huggingface_token"])

    sim_cfg = app_config.get("similarity", {}) or {}
    clip_model_key = str(sim_cfg.get("clip_model") or "small")
    device = str(sim_cfg.get("device") or "auto")

    client = InferenceClient()
    _wire_inference_client_status(client)
    similarity.set_inference_client(client)

    # Writer (T2I / I2V prompts) and general (tagging, storyboard)
    # roles; one client when both name the same model. Resolving defaults
    # probes the hardware and the installed weights, so off the loop.
    vlm_roles = await asyncio.to_thread(
        VlmRoles.from_config,
        app_config,
        client_factory=_new_vlm_client,
        adapter_source=lambda: servable_adapter_files(get_db(), get_data_dir()),
    )
    set_vlm_roles(vlm_roles)
    # Prompt-writer adapters: the writer's llama-server loads them all.
    await vlm_roles.refresh_adapters()

    comfy_cfg = get_comfy_config(app_config)
    comfy_client = ComfyClient(
        base_url=comfy_cfg["base_url"],
        output_root=Path(comfy_cfg["output_root"]),
        db=get_db(),
        scanner=Scanner(get_db(), thumbnail_cache=get_thumbnail_cache()),
        in_flight=comfy_cfg["in_flight"],
        request_timeout_s=comfy_cfg["request_timeout_s"],
        transfer_timeout_s=comfy_cfg["transfer_timeout_s"],
        latent_root=clip_latents_dir(),
    )
    # Before any job can add one: latents whose take is gone.
    try:
        await asyncio.to_thread(sweep_clip_latents, get_db(), 0.0)
    except Exception:
        logger.exception("Could not tidy the clip latents folder")
    comfy_client.on_job_event(
        lambda event, payload: ws_manager.broadcast_sync("comfy", event, payload)
    )
    set_comfy_client(comfy_client)
    # An owner pause from the last run holds its queued jobs from the first
    # pump pass; the process re-applies it through pause() once registered.
    for _source in ("t2i", "i2v", "upscale", "storyboard"):
        if background_registry.persisted_intent(_source) == "paused":
            comfy_client.set_source_paused(_source, True)
    # start() never blocks on an unreachable ComfyUI — the reader loop
    # retries with backoff, so a server that is not running yet simply
    # connects later.
    await comfy_client.start()
    if comfy_cfg["unload_vlm_during_generation"]:
        # They share this GPU: a model that does not fit beside what ComfyUI
        # kept from its last render asks it to let go first.
        vlm_roles.reclaim_gpu = comfy_client.free_memory_if_idle

    # The header's GPU meter. It also gives a squeezed language model its
    # memory back: ComfyUI can take some after the model was loaded.
    gpu_monitor = GpuMonitor(
        get_vlms=vlm_roles.distinct_clients,
        comfy=comfy_client,
        publish=lambda sample: ws_manager.broadcast_sync("gpu", "sample", sample),
        watched=lambda: bool(ws_manager.active_connections),
        auto_unload=comfy_cfg["unload_vlm_during_generation"],
    )
    gpu_api.set_gpu_monitor(gpu_monitor)
    gpu_monitor.start()

    storyboard_runner = StoryboardRunner(
        db=get_db(),
        comfy=comfy_client,
        get_vlm=get_vlm_client,
        get_all_vlms=get_all_vlm_clients,
        output_root=Path(comfy_cfg["output_root"]),
        unload_vlm_during_generation=comfy_cfg["unload_vlm_during_generation"],
    )
    storyboard_runner.on_event(
        lambda channel, event, data: ws_manager.broadcast_sync(channel, event, data)
    )
    comfy_client.on_job_event(storyboard_runner.handle_job_event)
    set_storyboard_runner(storyboard_runner)

    i2v_runner = I2vRunner(
        db=get_db(),
        comfy=comfy_client,
        get_vlm=get_writer_vlm,
        output_root=Path(comfy_cfg["output_root"]),
        vlm_installed=vlm_model_installed,
        writer_adapter=get_writer_adapter_path,
        get_all_vlms=get_all_vlm_clients,
        unload_vlm_during_generation=comfy_cfg["unload_vlm_during_generation"],
        vlm_activity_hold=interactive_vlm_hold,
    )
    i2v_runner.on_event(
        lambda channel, event, data: ws_manager.broadcast_sync(channel, event, data)
    )
    comfy_client.on_job_event(i2v_runner.handle_job_event)
    i2v.set_i2v_runner(i2v_runner)

    upscale_runner = UpscaleRunner(
        db=get_db(),
        comfy=comfy_client,
        staging_root=upscale_folders.staging_root,
        technical=upscale_scanner.read_technical,
        supported=Scanner.SUPPORTED_EXTENSIONS,
        get_all_vlms=get_all_vlm_clients,
        unload_vlm_during_generation=comfy_cfg["unload_vlm_during_generation"],
        purge_stale=upscale_store.purge_stale_candidates,
    )
    upscale_runner.on_event(
        lambda channel, event, data: ws_manager.broadcast_sync(channel, event, data)
    )
    comfy_client.on_job_event(upscale_runner.handle_job_event)
    # ComfyClient started before anyone subscribed: what landed since is
    # recorded now.
    await asyncio.to_thread(upscale_runner.recover_finished)

    # The caption CSV and the wildcard lists live side by side. Both are
    # lazy: nothing is read until the first request, and both reload on
    # change, so a missing CSV only turns Random mode off.
    t2i_dir = get_global_data_dir() / "t2i_captions"
    t2i_runner = T2iRunner(
        db=get_db(),
        comfy=comfy_client,
        get_vlm=get_writer_vlm,
        get_all_vlms=get_all_vlm_clients,
        vlm_installed=vlm_model_installed,
        captions=CaptionStore(t2i_dir / "t2i_captions.csv"),
        library=LibraryCache(t2i_dir),
        directions=SnippetCache(t2i_dir / DIRECTIONS_DIRNAME),
        output_root=Path(comfy_cfg["output_root"]),
        get_config=lambda: get_t2i_config(load_app_config()),
        unload_vlm_during_generation=comfy_cfg["unload_vlm_during_generation"],
        vlm_activity_hold=interactive_vlm_hold,
        # "base+taste": favorite prompts as examples, CLIP only when ready.
        taste_examples=TasteExamplesService(get_db()).examples_for,
        # "adapter:<id>": the writer's llama-server serves the adapter.
        writer_adapter=get_writer_adapter_path,
        get_library_root=lambda: get_library_root(load_app_config()),
    )
    t2i_runner.on_event(
        lambda channel, event, data: ws_manager.broadcast_sync(channel, event, data)
    )
    comfy_client.on_job_event(t2i_runner.handle_job_event)
    t2i.set_t2i_runner(t2i_runner)
    # Each runner leaves the shared prompt writer loaded while the other is
    # still writing prompts with it.
    i2v_runner.prompting_elsewhere = t2i_runner.is_prompting
    t2i_runner.prompting_elsewhere = i2v_runner.is_prompting
    upscale_runner.prompting_elsewhere = t2i_runner.is_prompting

    # Writer-adapter scorecards: base vs adapter on fixed briefs, judged
    # blind; started from the training window or after a completed run.
    scorecard_service = ScorecardService(
        get_db(),
        t2i_runner,
        broadcast=lambda event, data: ws_manager.broadcast_sync(
            "training", event, data
        ),
        get_config=lambda: get_t2i_config(load_app_config()),
        writer_model=lambda: vlm_roles.model_id("writer"),
    )
    await scorecard_service.recover()
    set_scorecard_service(scorecard_service)

    # Writer LoRA training: one run at a time, holding the GPU (every GPU
    # consumer answers 409 gpu_busy_training meanwhile). Installed (and
    # recover() run, which stops a provably-ours orphaned worker a hard-
    # killed server left training) BEFORE any CLIP / VLM preload spawns.
    training_manager = _build_training_manager(
        db=get_db(),
        data_dir=get_data_dir(),
        comfy_client=comfy_client,
        t2i_runner=t2i_runner,
        inference_client=client,
        vlm_roles=vlm_roles,
        on_completed=scorecard_service.on_training_completed,
        hold_background=lambda: background_registry.hold(
            ["tagging", "embedding"], by="Writer training"
        ),
    )
    await _install_training(training_manager)

    # Preload the inference worker eagerly when the user has opted in for
    # the currently-selected CLIP model. Non-blocking so the server comes
    # up immediately.
    preload_list = models_cfg["preload_at_startup"]
    if f"clip-{clip_model_key}" in preload_list:
        logger.info(
            "Preloading inference worker at startup (model=%s, device=%s)",
            clip_model_key,
            device,
        )

        async def _preload() -> None:
            try:
                await client.start(
                    model_key=clip_model_key, device=device, wait_ready=False
                )
            except Exception:
                logger.exception("Inference worker preload failed")

        asyncio.create_task(_preload())

        # Also warm the FAISS index in the main process. The first search
        # call otherwise triggers a synchronous import of faiss + torch +
        # open_clip + imagehash on the event loop thread (~20 s stall)
        # plus a read of the on-disk index, duplicating work the user
        # already opted into by enabling preload.
        async def _preload_faiss() -> None:
            try:
                t1 = time.perf_counter()
                await asyncio.to_thread(similarity.warm_faiss_index)
                logger.info(
                    "Warmed FAISS index in %.0fms",
                    (time.perf_counter() - t1) * 1000,
                )
            except Exception:
                logger.exception("FAISS index preload failed")

        asyncio.create_task(_preload_faiss())

    # Preload each distinct role client whose model is in the preload list
    # (a listed VLM no role uses is not loaded: nothing would talk to it).
    for vlm_client in vlm_roles.distinct_clients():
        preload_id = vlm_client.preferred_model_id
        # A listed retired model preloads the replacement serving its role.
        if preload_id is None or preload_id not in {
            vlm_roles.resolve(mid) for mid in preload_list
        }:
            continue
        logger.info(
            "Preloading VLM at startup: %s (%s)",
            preload_id,
            "+".join(vlm_roles.roles_of(vlm_client)),
        )

        async def _preload_vlm(
            c: VlmClient = vlm_client, mid: str = preload_id
        ) -> None:
            try:
                await c.start(mid, wait_ready=False)
            except Exception:
                logger.exception("VLM preload failed")

        asyncio.create_task(_preload_vlm())

    similarity.init_embedding_queue()

    # Taste scorer: the runner reads the same FAISS index the embedding
    # queue writes; the service retrains in the background and rescores
    # new images after every embedding run (the hook fires on a worker
    # thread and only posts onto this loop).
    async def _kick_embedding_for_upscale() -> None:
        process = get_embedding_process()
        if process is not None:
            await process.kick(True)

    upscale_service = UpscaleService(
        get_db(),
        upscale_store,
        get_thumbnail_cache(),
        get_data_dir(),
        ws_manager.broadcast_sync,
        similarity.is_indexing,
        similarity.after_media_move,
        _kick_embedding_for_upscale,
    )
    upscale_service.attach_loop(asyncio.get_running_loop())

    taste_runner = TasteRunner(
        get_db(),
        index_dir=similarity.embedding_index_dir(),
        work_dir=get_data_dir() / "taste",
    )
    taste_service = TasteService(
        get_db(),
        taste_runner,
        get_config=lambda: get_taste_config(load_app_config()),
        is_indexing=similarity.is_indexing,
    )
    taste_service.attach_loop(asyncio.get_running_loop())
    taste_api.set_taste_service(taste_service)
    # Deleted graded images missing a vector for the index's CLIP model get
    # one from their archived thumbnail when the GPU is free.
    reembedder = _build_reembedder(
        client=client,
        taste_runner=taste_runner,
        taste_service=taste_service,
        t2i_runner=t2i_runner,
        comfy_client=comfy_client,
    )
    after_embedding_run = _after_embedding_run(taste_service, reembedder)

    def _embedding_run_finished() -> None:
        after_embedding_run()
        upscale_service.embedding_run_finished()

    similarity.set_embedding_complete_hook(_embedding_run_finished)
    taste_service.start_retrain_loop()
    # Once at startup: tombstones still without a vector for the model.
    reembedder.notify()

    # Fresh T2I images need CLIP vectors before they can be scored: build
    # the index incrementally 15 s after the last ingest, once no
    # generation work is in flight (the embedding hook above rescores).
    auto_index = AutoIndexScheduler(
        start_build=similarity.start_auto_index_build,
        is_indexing=similarity.is_indexing,
        is_busy=lambda: gpu_reserved()
        or generation_busy(t2i_runner, comfy_client, i2v_runner),
        is_blocked=lambda: background_registry.blocked("embedding"),
    )
    t2i_runner.on_event(auto_index.on_t2i_event)

    # The post-embedding VLM tag drain waits for the same "no generation in
    # flight" so a 27B never loads into a render.
    # Writer training holds the GPU: the drain (and the hindsight briefs,
    # which wait on the same probe) wait it out too.
    def _generation_or_training_busy() -> bool:
        return gpu_reserved() or generation_busy(t2i_runner, comfy_client, i2v_runner)

    similarity.set_generation_busy_probe(_generation_or_training_busy)

    embedding = EmbeddingProcess(
        background_registry,
        similarity._get_embedding_queue,
        get_db,
        similarity.launch_index_build,
        similarity.embedding_progress,
    )
    background_registry.register(embedding)
    set_embedding_process(embedding)

    t2i_process = T2iProcess(background_registry, t2i_runner, comfy_client)
    i2v_process = I2vProcess(background_registry, i2v_runner, comfy_client)
    storyboard_process = StoryboardProcess(
        background_registry, storyboard_runner, comfy_client
    )
    upscale_process = UpscaleProcess(background_registry, upscale_runner, comfy_client)

    def _poke_on_job_update(process: Any) -> Callable[[str, Dict[str, Any]], None]:
        def handler(event: str, payload: Dict[str, Any]) -> None:
            if event == "job_update":
                process.poke()

        return handler

    for process in (t2i_process, i2v_process, upscale_process, storyboard_process):
        background_registry.register(process)
        set_generation_process(process.id, process)
        # Batch and job events move the panel (progress, ends, jobs leaving
        # ComfyUI while a pause winds down).
        comfy_client.on_job_event(_poke_on_job_update(process))
    t2i_runner.on_event(lambda channel, event, data: t2i_process.poke())
    i2v_runner.on_event(lambda channel, event, data: i2v_process.poke())
    upscale_runner.on_event(lambda channel, event, data: upscale_process.poke())

    from backend.services import hindsight_briefs as _briefs_mod

    taste_process = TasteProcess(background_registry, taste_service)
    training_process = WriterTrainingProcess(
        background_registry,
        lambda: training_manager,
        get_db,
        _briefs_mod.get_briefs_job,
        scorecard_service.running,
    )
    await training_process.refresh()
    import_process = ImportProcess(
        background_registry, scan.scan_status, scan.request_cancel
    )
    hygiene_process = HygieneProcess(
        background_registry,
        idle_tracker,
        get_db=get_db,
        get_config=load_app_config,
        get_data_dir=scan._data_dir,
        import_process=lambda: import_process,
    )
    originals_process = OriginalsMoveProcess(
        background_registry, get_db(), get_data_dir(), upscale._save_original_root
    )
    upscale_service.originals_moving = originals_process.active
    upscale.install(upscale_runner, upscale_service, originals_process)
    bg_processes: List[Any] = [
        originals_process,
        taste_process,
        training_process,
        import_process,
        hygiene_process,
    ]
    for proc in bg_processes:
        background_registry.register(proc)
    set_taste_process(taste_process)
    set_training_process(training_process)
    set_import_process(import_process)
    originals_process.resume_at_startup()

    # The tag queue outlives the process: Tagging resumes what remains once
    # everything it waits on is wired (a persisted owner pause keeps it paused).
    tagging = TaggingProcess(
        background_registry,
        get_vlm_client,
        get_db,
        _generation_or_training_busy,
    )
    background_registry.register(tagging)
    set_tagging_process(tagging)
    await tagging.kick_if_queued()
    # The watcher polls the scan folders from here on (spec 9).
    import_process.start_loop()
    # A slow start-up must not count as idle: the quiet clock starts now.
    idle_tracker.note_request()
    hygiene_process.start_loop()

    try:
        yield
    finally:
        # Before the clients it reads.
        gpu_api.set_gpu_monitor(None)
        try:
            await gpu_monitor.aclose()
        except Exception:
            logger.exception("GPU monitor shutdown raised")
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except (asyncio.CancelledError, Exception):
            pass
        # No hold is reconciled from here on: pausing training below must
        # not restart Tagging or Embedding.
        background_registry.begin_shutdown()
        # The re-embedder before training lets go of the GPU lock: its
        # pending retry must not start CLIP in the middle of the shutdown.
        await _close_reembedder(reembedder, taste_service)
        # Then pause the training worker, before every other service (its
        # checkpoint resumes later).
        await _uninstall_training(training_manager)
        # A running scorecard is interrupted (its missing briefs render on
        # the next start); before the T2I runner and ComfyUI go.
        try:
            await scorecard_service.aclose()
        except Exception:
            logger.exception("Scorecard service shutdown raised")
        set_scorecard_service(None)
        for set_proc in (
            set_taste_process,
            set_training_process,
            set_import_process,
        ):
            set_proc(None)
        # Hygiene before Import: it reads and moves through Import.
        for proc in (
            hygiene_process,
            *(q for q in bg_processes if q is not hygiene_process),
        ):
            await proc.aclose()
        # The auto build starts embedding runs: stop it before the queue.
        try:
            await auto_index.aclose()
        except Exception:
            logger.exception("Auto index scheduler shutdown raised")
        # The embedding queue is the rescore trigger: stop it (and unhook)
        # before closing the taste service that consumes it.
        for process in (t2i_process, i2v_process, upscale_process, storyboard_process):
            set_generation_process(process.id, None)
            await process.aclose()
        await tagging.aclose()  # cancels any VLM drain
        set_tagging_process(None)
        await embedding.aclose()
        set_embedding_process(None)
        await similarity.shutdown_embedding_queue()
        try:
            from backend.services import hindsight_briefs

            job = hindsight_briefs.peek_briefs_job()
            if job is not None:
                await job.aclose()
        except Exception:
            logger.exception("Hindsight briefs shutdown raised")
        similarity.set_embedding_complete_hook(None)
        similarity.set_generation_busy_probe(None)
        similarity.set_server_loop(None)
        try:
            await taste_service.aclose()
        except Exception:
            logger.exception("Taste service shutdown raised")
        taste_api.set_taste_service(None)
        try:
            await client.shutdown()
        except Exception:
            logger.exception("Inference client shutdown raised")
        # Every distinct role client (shutdown_all logs its own failures).
        await vlm_roles.shutdown_all()
        # Shut down the event *source* (ComfyClient) before the runner that
        # consumes its events. storyboard_runner.handle_job_event schedules
        # a fire-and-forget ingest task for every job_outputs event; if the
        # runner closed first, a collect task completing in the window
        # between the two shutdowns would spawn an ingest task nobody ever
        # awaits (aclose() already returned). Closing comfy_client first
        # means no more job_outputs events can fire once we reach
        # storyboard_runner.aclose(), so it only has to drain tasks that
        # are already in flight.
        try:
            await background_registry.aclose()
        except Exception:
            logger.exception("Background registry shutdown raised")
        set_registry(None)
        try:
            await comfy_client.shutdown()
        except Exception:
            logger.exception("Comfy client shutdown raised")
        try:
            await storyboard_runner.aclose()
        except Exception:
            logger.exception("Storyboard runner shutdown raised")
        try:
            await i2v_runner.aclose()
            await upscale_runner.aclose()
            upscale.install(None, None, None)
            set_upscale_store(None)
        except Exception:
            logger.exception("i2v runner close failed")
        try:
            await t2i_runner.aclose()
        except Exception:
            logger.exception("t2i runner close failed")
        if prompt_store is not None:
            try:
                prompt_store.stop_watching()
            except Exception:
                logger.exception("prompt-store shutdown raised")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Until now the server logged to the console only, so anything that
    # scrolled away (a dropped ComfyUI socket, a stalled event loop) was
    # unrecoverable. Size-capped: see metascan/utils/log_files.py.
    server_log = install_server_log(get_logs_dir())
    if server_log is not None:
        logger.info("Logging to %s", server_log)

    # The active library (made on the first start from the old data folder:
    # metascan/core/libraries.py) is opened here; a failure stops startup.
    host = LibraryHost(
        lambda: _library_services(app), LibraryRegistry(get_metascan_home())
    )
    set_library_host(host)
    try:
        await host.open_initial()
    except BaseException:
        set_library_host(None)
        raise
    try:
        yield
    finally:
        await host.close()
        set_library_host(None)


def create_app() -> FastAPI:  # noqa: C901
    server_config = get_server_config()

    app = FastAPI(
        title="Metascan API",
        description="Backend API for the Metascan media browser",
        version="1.0.0",
        lifespan=lifespan,
    )

    # CORS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=server_config.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Counts non-read requests for Hygiene's idle rule (pure ASGI: streaming
    # responses pass through unbuffered).
    app.add_middleware(ActivityMiddleware, tracker=idle_tracker)

    # API key authentication middleware
    if server_config.api_key:

        @app.middleware("http")
        async def auth_middleware(request: Request, call_next):
            # Skip auth for non-API routes (frontend, docs, health, WebSocket)
            path = request.url.path
            if (
                not path.startswith("/api/")
                or path in ("/docs", "/openapi.json", "/health", "/ws")
                or request.headers.get("upgrade") == "websocket"
            ):
                return await call_next(request)

            auth_header = request.headers.get("authorization", "")
            if not auth_header.startswith("Bearer "):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Missing or invalid Authorization header"},
                )
            token = auth_header[7:]
            if token != server_config.api_key:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Invalid API key"},
                )
            return await call_next(request)

    # Health check
    @app.get("/health")
    async def health():
        return {"status": "ok"}

    # Register routers
    app.include_router(media.router)
    app.include_router(filters.router)
    app.include_router(folders.router)
    app.include_router(judgments.router)
    app.include_router(categories.router)
    app.include_router(writers.router)
    app.include_router(scan.router)
    app.include_router(similarity.router)
    app.include_router(duplicates.router)
    app.include_router(config.router)
    app.include_router(embeddings.router)
    app.include_router(models.router)
    app.include_router(vlm.router)
    app.include_router(prompt_api.router)
    app.include_router(chat_api.router)
    app.include_router(llm_proxy.router)
    app.include_router(comfy_api.router)
    app.include_router(upscale.router)
    app.include_router(storyboard_api.router)
    app.include_router(i2v.router)
    app.include_router(t2i.router)
    app.include_router(taste_api.router)
    app.include_router(background_api.router)
    app.include_router(gpu_api.router)
    app.include_router(library_transfer_api.router)
    app.include_router(libraries_api.router)
    app.include_router(websocket.router)

    # Serve Vue frontend production build (npm run build -> frontend/dist/)
    frontend_dist = Path(__file__).parent.parent / "frontend" / "dist"
    if frontend_dist.is_dir():
        # Serve static assets (JS, CSS, fonts) at /assets/
        assets_dir = frontend_dist / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        # Serve index.html for all non-API routes (SPA fallback)
        index_html = frontend_dist / "index.html"

        @app.get("/{full_path:path}")
        async def spa_fallback(full_path: str):
            # Serve actual files from dist/ if they exist (favicon, icons, etc.)
            file_path = frontend_dist / full_path
            if full_path and file_path.is_file():
                return FileResponse(file_path)
            return FileResponse(index_html)

        logger.info(f"Serving frontend from {frontend_dist}")
    else:
        logger.info("No frontend/dist/ found — run 'cd frontend && npm run build'")

    logger.info(f"Metascan API ready on {server_config.host}:{server_config.port}")

    return app


app = create_app()
