"""Model management endpoints.

Exposes the full catalogue of AI assets the app depends on (CLIP, NLTK, VLMs,
writer training) with per-model status, plus HuggingFace-token and preload
configuration. Live-inference state comes from the ``InferenceClient`` that the
``similarity`` router also uses.

All per-model download progress and inference-client state transitions are
broadcast on the ``models`` WS channel.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.api import similarity
from backend.config import get_models_config, load_app_config, save_app_config
from backend.ws.manager import ws_manager
from backend.services import writer_training_assets as wta
from backend.services.gpu_lock import GPU_FREE
from metascan.core.embedding_manager import CLIP_MODELS, EmbeddingManager
from metascan.core.gpu_guard import GPU_BUSY_MESSAGE, GPU_BUSY_TRAINING
from metascan.core.hardware import (
    classify_tier,
    detect_hardware,
    feature_gates,
    report_to_dict,
    writer_training_gate,
)
from metascan.utils.app_paths import get_global_data_dir, get_nltk_data_dir

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/models", tags=["models"])


_NLTK_MODELS: List[Dict[str, Any]] = [
    {
        "id": "nltk-punkt",
        "name": "NLTK punkt",
        "group": "NLP",
        "description": "Sentence tokenizer used for prompt keyword extraction.",
    },
    {
        "id": "nltk-stopwords",
        "name": "NLTK stopwords",
        "group": "NLP",
        "description": "Stopword list used for prompt keyword extraction.",
    },
]


def _nltk_data_dir() -> Path:
    return get_nltk_data_dir()


# ----------------------------------------------------------------------
# Status helpers
# ----------------------------------------------------------------------


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        for child in path.rglob("*"):
            if child.is_file():
                try:
                    total += child.stat().st_size
                except OSError:
                    continue
    except OSError:
        return 0
    return total


def _clip_status_rows(preload: List[str]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for key, cfg in CLIP_MODELS.items():
        model_id = f"clip-{key}"
        # Reuse the same cache-detection logic the model loader uses so the
        # UI and the server agree on "cached" vs "will download".
        try:
            needs_download = EmbeddingManager._check_model_needs_download(
                cfg["name"], cfg["pretrained"]
            )
        except Exception:  # pragma: no cover — defensive
            needs_download = True
        rows.append(
            {
                "id": model_id,
                "group": "Embedding",
                "name": f"CLIP {cfg['name']}",
                "description": cfg["description"],
                "status": "missing" if needs_download else "available",
                "size_bytes": None,  # unknown until HF hub surfaces it
                "cache_path": None,
                "required_vram_mb": cfg["vram_mb"],
                "embedding_dim": cfg["embedding_dim"],
                "preload_at_startup": model_id in preload,
            }
        )
    return rows


def _nltk_status_rows(preload: List[str]) -> List[Dict[str, Any]]:
    data_dir = _nltk_data_dir()
    rows: List[Dict[str, Any]] = []
    for m in _NLTK_MODELS:
        token = m["id"].removeprefix("nltk-")
        corpora_dir = data_dir / "corpora" / token
        tokenizers_dir = data_dir / "tokenizers" / token
        present = corpora_dir.exists() or tokenizers_dir.exists()
        hit = next(
            (p for p in (corpora_dir, tokenizers_dir) if p.exists()),
            None,
        )
        rows.append(
            {
                "id": m["id"],
                "group": m["group"],
                "name": m["name"],
                "description": m["description"],
                "status": "available" if present else "missing",
                "size_bytes": _dir_size_bytes(hit) if hit else None,
                "cache_path": str(hit) if hit else None,
                "required_vram_mb": None,
                "preload_at_startup": m["id"] in preload,
            }
        )
    return rows


def _vlm_roles_payload() -> Optional[Dict[str, Any]]:
    """The writer / general role snapshot for the Models tab (``notes``
    says when the writer falls back, is not installed, or the two models
    take turns in VRAM). None before the lifespan installs the roles."""
    from backend.api.vlm import get_vlm_roles

    roles = get_vlm_roles()
    if roles is None:
        return None
    return roles.snapshot()


def _vlm_description(spec: Any) -> str:
    if spec.retired:
        return "Retired: replaced by Qwen4 35B-A3B. Delete it to free the space."
    text = f"{spec.quant} GGUF, ~{spec.approx_vram_gb:.1f} GB VRAM"
    if spec.min_ram_gb is not None:
        text += f", {spec.min_ram_gb:.0f} GB RAM"
    return text


def _vlm_status_rows(preload: List[str]) -> List[Dict[str, Any]]:
    """Status rows for the registered VLM variants.

    A row is ``available`` only when GGUF, mmproj, AND the shared
    llama-server binary all exist — without the binary the weights can't
    be served, so the Download button must remain enabled to retry the
    binary fetch (``_ensure_target`` skips files already on disk).

    ``roles`` lists the roles (``writer`` / ``general``) using the model;
    ``writer_allowed`` says whether the writer role may pick it."""
    from backend.api.vlm import get_vlm_roles
    from backend.services.vlm_roles import ROLES
    from metascan.core.vlm_models import REGISTRY
    from metascan.utils.llama_server import binary_path, runtime_status

    vlm_roles = get_vlm_roles()
    role_models: Dict[str, Optional[str]] = (
        {r: vlm_roles.model_id(r) for r in ROLES} if vlm_roles is not None else {}
    )
    rows: List[Dict[str, Any]] = []
    vlm_dir = get_global_data_dir() / "models" / "vlm"
    binary_present = binary_path().exists()
    runtime = runtime_status()
    for mid, spec in REGISTRY.items():
        files = [vlm_dir / name for name in spec.local_files()]
        gguf = files[0]
        weights_present = all(f.exists() for f in files)
        present = weights_present and binary_present
        # Report whatever weights are on disk regardless of binary status, so
        # the user can see partial-download progress in the size column.
        size = sum(f.stat().st_size for f in files if f.exists())
        rows.append(
            {
                "id": mid,
                "group": "Tagging (VLM)",
                "name": spec.display_name,
                "description": _vlm_description(spec),
                "status": "available" if present else "missing",
                "size_bytes": size or None,
                "cache_path": str(gguf) if weights_present else None,
                "required_vram_mb": int(spec.min_vram_gb * 1024),
                "preload_at_startup": mid in preload,
                "is_vlm": True,
                "roles": [r for r, m in role_models.items() if m == mid],
                "writer_allowed": spec.writer_allowed,
                # Delete-only: never offered in the role pickers; a role
                # still configured with it moves to its replacement.
                "retired": spec.retired,
                "min_ram_gb": spec.min_ram_gb,
                # The shared llama.cpp runtime: an installed model whose
                # runtime is from an older release offers Download again
                # (it fetches only the runtime: the weights are present).
                "runtime_update": present and runtime["update_available"],
                "runtime_warning": runtime["warning"] if weights_present else "",
            }
        )
    return rows


def _hardware_info() -> Dict[str, Any]:
    """Detect hardware + tier; serialize to dict for the /hardware endpoint.

    Legacy fields (platform, cpu_count, cuda_available, gpu_name, vram_gb) are
    preserved for older clients during migration; new clients should read
    ``report.*`` and ``tier``.
    """
    report = detect_hardware()
    return {
        "tier": classify_tier(report).value,
        "report": report_to_dict(report),
        # Legacy fields preserved for older clients during migration.
        "platform": report.os,
        "cpu_count": report.cpu_count,
        "cuda_available": report.cuda is not None,
        "gpu_name": report.cuda.name if report.cuda else None,
        "vram_gb": report.cuda.vram_gb if report.cuda else None,
    }


# ----------------------------------------------------------------------
# Pydantic payloads
# ----------------------------------------------------------------------


class PreloadUpdate(BaseModel):
    id: str
    enabled: bool


class HFTokenBody(BaseModel):
    token: str


class ModelIdBody(BaseModel):
    id: str


# ----------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------


@router.get("/hardware")
async def get_hardware() -> Dict[str, Any]:
    return await asyncio.to_thread(_hardware_info)


@router.get("/inference-status")
async def get_inference_status() -> Dict[str, Any]:
    client = similarity._inference_client  # may be None pre-lifespan
    if client is None:
        return {"state": "idle", "model_key": None, "device": None, "dim": None}
    return client.snapshot()


@router.post("/inference/start", dependencies=GPU_FREE)
async def start_inference() -> Dict[str, Any]:
    """Spawn the inference worker in the background using the
    currently-configured CLIP model. The UI calls this when the user
    submits a content search while the worker is idle — without this
    nothing else would trigger a spawn (the UI coalesces pending queries
    until the ``models`` WS channel reports ``state=ready``)."""
    client = similarity._inference_client
    if client is None:
        raise HTTPException(status_code=503, detail="inference client not initialized")
    sim_cfg = load_app_config().get("similarity", {}) or {}
    model_key = str(sim_cfg.get("clip_model") or "small")
    device = str(sim_cfg.get("device") or "auto")
    await client.ensure_started(model_key=model_key, device=device)
    return client.snapshot()


@router.post("/inference/stop")
async def stop_inference() -> Dict[str, Any]:
    """Shut down the CLIP inference worker to free VRAM.

    The next content-search request will respawn it via
    ``_ensure_worker_ready`` — same path used when the server boots cold,
    so we don't need an "are you sure" guard against accidental shutdown.
    """
    client = similarity._inference_client
    if client is None:
        raise HTTPException(status_code=503, detail="inference client not initialized")
    await client.shutdown()
    return client.snapshot()


def _build_status_payload() -> Dict[str, Any]:
    """Synchronous worker that builds the models-status snapshot.

    Runs on a thread because the helpers below do non-trivial sync work:
    ``_clip_status_rows`` imports ``open_clip`` (which transitively loads
    torch on first call — tens of seconds cold on WSL /mnt/c), and
    ``_nltk_status_rows`` does ``Path.rglob`` over cache dirs that live on slow 9P-backed storage.

    Previously this was inlined into the async handler below, which
    pinned the asyncio event loop for ~30 s on first request and
    blocked every other incoming request from being dispatched during
    that window — including the startup ``GET /api/media`` and
    ``GET /api/filters`` that the page load waits on.
    """
    config = load_app_config()
    models_cfg = get_models_config(config)
    preload = models_cfg["preload_at_startup"]
    sim_cfg = config.get("similarity", {}) or {}

    # Writer training rows sit right after the VLM rows (they train the
    # writer VLM); paths resolve exactly as the training manager's do.
    training_paths = wta.asset_paths(config)
    rows = (
        _clip_status_rows(preload)
        + _nltk_status_rows(preload)
        + _vlm_status_rows(preload)
        + wta.status_rows(training_paths)
    )

    # Surface the currently-selected CLIP model + dim so the UI can render
    # the dim-mismatch banner alongside the model table.
    current_clip = str(sim_cfg.get("clip_model") or "small")
    current_dim = int(CLIP_MODELS.get(current_clip, {}).get("embedding_dim") or 0)

    report = detect_hardware()
    gates = feature_gates(report)
    # The filesystem pieces are checked on every call against the
    # config-resolved paths (feature_gates alone uses the defaults); the
    # dependency probe part stays cached / "not checked yet" (never spawns).
    gates["writer_training"] = writer_training_gate(
        report, training_paths.gate_paths(), probe=False
    )
    payload: Dict[str, Any] = {
        "models": rows,
        "hf_token_set": bool(models_cfg["huggingface_token"]),
        "current_clip_model": current_clip,
        "current_clip_dim": current_dim,
        "tier": classify_tier(report).value,
        "vlm_roles": _vlm_roles_payload(),
        "gates": {
            k: {
                "available": g.available,
                "recommended": g.recommended,
                "reason": g.reason,
                "reasons": list(g.reasons),
            }
            for k, g in gates.items()
        },
    }
    return payload


@router.get("/status")
async def get_status() -> Dict[str, Any]:
    return await asyncio.to_thread(_build_status_payload)


@router.post("/preload")
async def set_preload(body: PreloadUpdate) -> Dict[str, Any]:
    config = load_app_config()
    models_cfg = config.setdefault("models", {})
    preload = list(models_cfg.get("preload_at_startup") or [])
    if body.enabled and body.id not in preload:
        preload.append(body.id)
    elif not body.enabled and body.id in preload:
        preload.remove(body.id)
    models_cfg["preload_at_startup"] = preload
    await asyncio.to_thread(save_app_config, config)
    return {"preload_at_startup": preload}


class TagImageSizeBody(BaseModel):
    max_edge: int


@router.get("/tag-image-size")
async def get_tag_image_size() -> Dict[str, Any]:
    """The longest side (px) of an image sent to the VLM for tagging, and
    the sizes the owner may pick."""
    from backend.config import get_tag_image_max_edge
    from metascan.core.vlm_models import (
        TAG_IMAGE_MAX_EDGE_DEFAULT,
        TAG_IMAGE_MAX_EDGES,
    )

    return {
        "max_edge": get_tag_image_max_edge(load_app_config()),
        "choices": list(TAG_IMAGE_MAX_EDGES),
        "default": TAG_IMAGE_MAX_EDGE_DEFAULT,
    }


@router.post("/tag-image-size")
async def set_tag_image_size(body: TagImageSizeBody) -> Dict[str, Any]:
    """Store ``models.tag_image_max_edge`` (422 for a size not offered).
    The next tag request uses it; images already tagged keep their tags."""
    from metascan.core.vlm_models import TAG_IMAGE_MAX_EDGES

    if body.max_edge not in TAG_IMAGE_MAX_EDGES:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "invalid_tag_image_size",
                "choices": list(TAG_IMAGE_MAX_EDGES),
            },
        )
    config = load_app_config()
    config.setdefault("models", {})["tag_image_max_edge"] = body.max_edge
    await asyncio.to_thread(save_app_config, config)
    return await get_tag_image_size()


class ContextSizeBody(BaseModel):
    tokens: int


def _context_size() -> Dict[str, Any]:
    """The general model's context per request, and the sizes it can have on
    this GPU with the VRAM each adds to the model's own."""
    from backend.api.vlm import get_vlm_client
    from metascan.core import vlm_models as vm

    client = get_vlm_client()
    model_id = getattr(client, "preferred_model_id", None)
    if model_id not in vm.REGISTRY:
        return {"model_id": None, "tokens": None, "default": None, "choices": []}
    spec, vram = vm.REGISTRY[model_id], vm.detected_cuda_vram_gb()
    own = vm.serving_spec(spec, vram)
    choices = [{"tokens": vm.slot_context(own), "extra_gb": 0.0}]
    for tokens in vm.CONTEXT_CHOICES:
        served = vm.serving_spec(spec, vram, tokens)
        if vm.slot_context(served) == tokens > choices[-1]["tokens"]:
            extra = round(served.approx_vram_gb - own.approx_vram_gb, 1)
            choices.append({"tokens": tokens, "extra_gb": extra})
    current = vm.serving_spec(spec, vram, client.context_per_request)
    return {
        "model_id": model_id,
        "tokens": vm.slot_context(current),
        "default": vm.slot_context(own),
        "choices": choices,
    }


@router.get("/context-size")
async def get_context_size() -> Dict[str, Any]:
    return await asyncio.to_thread(_context_size)


@router.post("/context-size")
async def set_context_size(body: ContextSizeBody) -> Dict[str, Any]:
    """Store ``models.context_per_request`` (the model's own size clears it;
    422 for a size this GPU cannot hold). A loaded model restarts with it
    once idle."""
    from backend.api.vlm import get_vlm_roles

    now = await asyncio.to_thread(_context_size)
    offered = [c["tokens"] for c in now["choices"]]
    if body.tokens not in offered:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_context_size", "choices": offered},
        )
    wanted = None if body.tokens == now["default"] else body.tokens
    config = await asyncio.to_thread(load_app_config)
    config.setdefault("models", {})["context_per_request"] = wanted
    await asyncio.to_thread(save_app_config, config)
    roles = get_vlm_roles()
    if roles is not None:
        await roles.set_context(wanted)
    return await get_context_size()


class LlmProxyBody(BaseModel):
    enabled: bool


@router.get("/llm-proxy")
async def get_llm_proxy() -> Dict[str, Any]:
    """Whether external tools may use the managed llama-server, the path to
    give them, and the models (with their context sizes) they can name."""
    from backend.api import llm_proxy
    from backend.config import get_llm_proxy_enabled

    config = await asyncio.to_thread(load_app_config)
    return {
        "enabled": get_llm_proxy_enabled(config),
        "path": llm_proxy.PREFIX,
        "models": await asyncio.to_thread(llm_proxy.model_rows),
    }


@router.post("/llm-proxy")
async def set_llm_proxy(body: LlmProxyBody) -> Dict[str, Any]:
    """Store ``models.llm_proxy.enabled``; the next request obeys it."""
    config = await asyncio.to_thread(load_app_config)
    models_cfg = config.setdefault("models", {})
    if not isinstance(models_cfg.get("llm_proxy"), dict):
        models_cfg["llm_proxy"] = {}
    models_cfg["llm_proxy"]["enabled"] = body.enabled
    await asyncio.to_thread(save_app_config, config)
    return await get_llm_proxy()


@router.get("/hf-token")
async def get_hf_token_status() -> Dict[str, Any]:
    models_cfg = get_models_config(load_app_config())
    return {"set": bool(models_cfg["huggingface_token"])}


@router.post("/hf-token")
async def set_hf_token(body: HFTokenBody) -> Dict[str, Any]:
    config = load_app_config()
    models_cfg = config.setdefault("models", {})
    models_cfg["huggingface_token"] = body.token or ""
    await asyncio.to_thread(save_app_config, config)

    # Inject into the current process env so the inference worker
    # respawned for a model reload picks it up without a server restart.
    import os

    if body.token:
        os.environ["HF_TOKEN"] = body.token
        os.environ["HUGGING_FACE_HUB_TOKEN"] = body.token
    else:
        os.environ.pop("HF_TOKEN", None)
        os.environ.pop("HUGGING_FACE_HUB_TOKEN", None)
    return {"set": bool(body.token)}


@router.delete("/hf-token")
async def clear_hf_token() -> Dict[str, Any]:
    return await set_hf_token(HFTokenBody(token=""))


@router.post("/hf-token/test")
async def test_hf_token() -> Dict[str, Any]:
    token = get_models_config(load_app_config())["huggingface_token"]
    if not token:
        raise HTTPException(status_code=400, detail="no HuggingFace token configured")

    def _whoami() -> Dict[str, Any]:
        import urllib.request
        import urllib.error
        import json

        req = urllib.request.Request(
            "https://huggingface.co/api/whoami-v2",
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return {"ok": False, "status": e.code, "error": e.reason}
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {
            "ok": True,
            "name": body.get("name"),
            "fullname": body.get("fullname"),
            "type": body.get("type"),
        }

    return await asyncio.to_thread(_whoami)


@router.post("/download")
async def download_model(body: ModelIdBody) -> Dict[str, Any]:
    """Trigger an asynchronous download for the given model id.

    CLIP downloads are done by instantiating a one-shot ``EmbeddingManager``
    on a worker thread — the same code path the inference worker uses — so
    cache layout and auth stay consistent.

    NLTK downloads call their existing installer.
    """
    mid = body.id
    if mid.startswith("clip-"):
        key = mid.removeprefix("clip-")
        if key not in CLIP_MODELS:
            raise HTTPException(status_code=404, detail=f"unknown CLIP model: {mid}")

        asyncio.create_task(_download_clip(mid, key))
        return {"status": "started", "id": mid}

    if mid in {m["id"] for m in _NLTK_MODELS}:
        asyncio.create_task(_download_nltk(mid))
        return {"status": "started", "id": mid}

    from metascan.core.vlm_models import REGISTRY as _VLM_REGISTRY

    if mid in _VLM_REGISTRY:
        spec = _VLM_REGISTRY[mid]
        if spec.retired and not spec.weights_present(
            get_global_data_dir() / "models" / "vlm"
        ):
            # A retired model is not installed again (an installed one may
            # still fetch a runtime update through this route).
            raise HTTPException(
                409,
                detail={
                    "code": "model_retired",
                    "message": f"{mid} is retired: download Qwen4 35B-A3B instead",
                },
            )
        asyncio.create_task(_download_vlm(mid))
        return {"status": "started", "id": mid}

    if mid in wta.IDS:
        from backend.services.training_manager import get_training_manager

        manager = get_training_manager()

        async def _start() -> Dict[str, Any]:
            if mid == wta.CONVERTER_ID:
                paths = await asyncio.to_thread(wta.asset_paths)
                try:
                    wta.require_managed(paths)
                except wta.AssetError as exc:
                    raise HTTPException(exc.status, detail=exc.detail()) from None
                # A run's final convert step may execute from this dir.
                if (
                    manager is not None
                    and manager.status().get("state", "idle") != "idle"
                ):
                    raise HTTPException(
                        409,
                        detail={
                            "code": GPU_BUSY_TRAINING,
                            "message": GPU_BUSY_MESSAGE,
                        },
                    )
            if mid in _writer_deletes:
                raise HTTPException(
                    409,
                    detail={
                        "code": "delete_running",
                        "message": "A delete is running.",
                    },
                )
            # Single flight per id: a second click while one runs is a no-op.
            if mid in _writer_downloads:
                return {"status": "already_running", "id": mid}
            _writer_downloads.add(mid)
            asyncio.create_task(_download_writer_asset(mid))
            return {"status": "started", "id": mid}

        if manager is not None:
            async with manager.op_lock:
                return await _start()
        return await _start()

    raise HTTPException(status_code=404, detail=f"unknown model id: {mid}")


@router.delete("/{model_id}")
async def delete_model(model_id: str) -> Dict[str, Any]:
    """Delete cached weights for a non-CLIP model. CLIP weights live in the
    shared huggingface_hub cache and are not deleted here — that cache is
    managed by the HF tooling."""
    if model_id in wta.IDS:
        return await _delete_writer_asset(model_id)
    if model_id.startswith("clip-"):
        raise HTTPException(
            status_code=400,
            detail=(
                "CLIP weights live in the shared huggingface_hub cache. "
                "Use the `huggingface-cli delete-cache` tool to remove them."
            ),
        )
    from metascan.core.vlm_models import REGISTRY as _VLM_REGISTRY
    from metascan.utils.app_paths import get_global_data_dir

    if model_id in _VLM_REGISTRY:
        spec = _VLM_REGISTRY[model_id]
        vlm_dir = get_global_data_dir() / "models" / "vlm"
        for filename in spec.local_files():
            target = vlm_dir / filename
            if target.exists():
                await asyncio.to_thread(target.unlink)
        return {"ok": True}
    raise HTTPException(status_code=404, detail=f"unknown model id: {model_id}")


@router.post("/rebuild-index", dependencies=GPU_FREE)
async def rebuild_index() -> Dict[str, Any]:
    """Convenience wrapper that forwards to the existing similarity index
    rebuild endpoint so the Models tab can surface a 'Rebuild index' button
    next to the dim-mismatch banner."""
    return await similarity.build_index(rebuild=True)


# ----------------------------------------------------------------------
# Background download helpers
# ----------------------------------------------------------------------


def _broadcast_download(mid: str, event: str, **data: Any) -> None:
    ws_manager.broadcast_sync("models", event, {"id": mid, **data})


async def _download_clip(mid: str, key: str) -> None:
    _broadcast_download(mid, "download_progress", stage="starting", percent=0.0)

    def _load() -> None:
        mgr = EmbeddingManager(model_key=key, device="cpu")
        mgr._ensure_model_loaded()

    try:
        await asyncio.to_thread(_load)
    except Exception as e:
        logger.exception("CLIP download for %s failed", mid)
        _broadcast_download(mid, "download_error", error=str(e))
        return
    _broadcast_download(mid, "download_complete")


async def _download_nltk(mid: str) -> None:
    _broadcast_download(mid, "download_progress", stage="starting", percent=0.0)

    def _download() -> None:
        import nltk

        name = mid.removeprefix("nltk-")
        data_dir = _nltk_data_dir()
        data_dir.mkdir(parents=True, exist_ok=True)
        nltk.download(name, download_dir=str(data_dir), quiet=True)

    try:
        await asyncio.to_thread(_download)
    except Exception as e:
        logger.exception("NLTK download for %s failed", mid)
        _broadcast_download(mid, "download_error", error=str(e))
        return
    _broadcast_download(mid, "download_complete")


async def _download_vlm(mid: str) -> None:
    """Fetch a VLM GGUF + mmproj from HuggingFace and the llama-server
    binary from the pinned llama.cpp release. Reuses the resolver and
    downloader from ``setup_models`` so the CLI and the Models tab agree on
    target paths and archive layout."""
    _broadcast_download(mid, "download_progress", stage="starting", percent=0.0)

    from metascan.utils.llama_server import bundled_binary_stale

    if bundled_binary_stale():
        # The runtime is about to be replaced. On Windows a running
        # llama-server.exe (and its DLLs) cannot be overwritten, so stop
        # every VLM server first; the next request starts the new build.
        from backend.api.vlm import get_all_vlm_clients

        for client in get_all_vlm_clients():
            try:
                await client.shutdown()
            except Exception:
                logger.exception("Stopping a VLM server for the runtime update failed")

    def _run() -> None:
        from setup_models import _ensure_target, resolve_vlm_targets

        targets = resolve_vlm_targets(mid)
        for i, target in enumerate(targets):
            ws_manager.broadcast_sync(
                "models",
                "download_progress",
                {
                    "id": mid,
                    "stage": f"downloading ({i + 1}/{len(targets)})",
                    "percent": 0.0,
                },
            )
            _ensure_target(target)

    try:
        await asyncio.to_thread(_run)
    except Exception as e:
        logger.exception("VLM download for %s failed", mid)
        _broadcast_download(mid, "download_error", error=str(e))
        return
    # A newly installed writer default replaces the writer's fallback now.
    from backend.api.vlm import get_vlm_roles

    roles = get_vlm_roles()
    if roles is not None:
        try:
            await roles.refresh()
        except Exception:
            logger.exception("Refreshing the VLM roles after a download failed")
    _broadcast_download(mid, "download_complete")


# ----------------------------------------------------------------------
# Writer training assets (HF base weights, llama.cpp LoRA converter)
# ----------------------------------------------------------------------

# Ids with a download in flight (single flight per id).
_writer_downloads: "set[str]" = set()
# Ids with a delete in flight (a download of the same row is refused).
_writer_deletes: "set[str]" = set()


def _broadcast_gate_changed() -> None:
    """The writer_training gate's filesystem pieces changed: the training
    window refetches ``GET /api/writers/training``."""
    ws_manager.broadcast_sync("training", "gate_changed", {})


async def _download_writer_asset(mid: str) -> None:
    """Download the HF training weights or fetch the converter; progress on
    the ``models`` channel, ``training``/``gate_changed`` on success."""
    _writer_downloads.add(mid)
    try:
        _broadcast_download(mid, "download_progress", stage="starting", percent=0.0)
        paths = await asyncio.to_thread(wta.asset_paths)
        if mid == wta.BASE_ID:
            token = get_models_config(load_app_config())["huggingface_token"] or None
            _broadcast_download(
                mid, "download_progress", stage="downloading", percent=0.0
            )

            def progress(fraction: float) -> None:
                _broadcast_download(
                    mid, "download_progress", stage="downloading", percent=fraction
                )

            await asyncio.to_thread(
                wta.download_base, paths, token=token, on_progress=progress
            )
        else:
            _broadcast_download(
                mid, "download_progress", stage="fetching source", percent=0.0
            )
            await asyncio.to_thread(wta.fetch_converter, paths)
    except Exception as e:
        logger.exception("Writer training download for %s failed", mid)
        message = e.message if isinstance(e, wta.AssetError) else str(e)
        _broadcast_download(mid, "download_error", error=message)
        return
    finally:
        _writer_downloads.discard(mid)
    _broadcast_download(mid, "download_complete")
    _broadcast_gate_changed()


async def _delete_writer_asset(mid: str) -> Dict[str, Any]:
    """Delete the base weights (refused while a run would read them) or a
    metascan-managed converter dir (refused while training runs)."""
    from backend.services.training_manager import get_training_manager

    if mid in _writer_downloads:
        raise HTTPException(
            409,
            detail={"code": "download_running", "message": "A download is running."},
        )
    paths = await asyncio.to_thread(wta.asset_paths)
    manager = get_training_manager()

    async def _do() -> None:
        if mid == wta.BASE_ID:
            if manager is not None:
                run_ids = await asyncio.to_thread(
                    manager.runs_using_base, paths.base_dir
                )
                if run_ids:
                    raise HTTPException(
                        409,
                        detail={
                            "code": "training_uses_base",
                            "message": (
                                "Training runs use these weights (running, "
                                "paused or failed): cancel them first."
                            ),
                            "run_ids": run_ids,
                        },
                    )
            await asyncio.to_thread(wta.delete_base, paths)
            return
        if manager is not None and manager.status().get("state", "idle") != "idle":
            raise HTTPException(
                409,
                detail={"code": GPU_BUSY_TRAINING, "message": GPU_BUSY_MESSAGE},
            )
        try:
            await asyncio.to_thread(wta.delete_converter, paths)
        except wta.AssetError as exc:
            raise HTTPException(exc.status, detail=exc.detail()) from None

    _writer_deletes.add(mid)
    try:
        if manager is not None:
            # Serialised with training start / resume (no run can begin
            # reading the weights between the check and the removal).
            async with manager.op_lock:
                await _do()
        else:
            await _do()
    except OSError as exc:
        logger.exception("Writer training delete of %s failed", mid)
        raise HTTPException(
            500,
            detail={
                "code": "delete_failed",
                "message": f"Could not remove the files: {exc}",
            },
        ) from None
    finally:
        _writer_deletes.discard(mid)
        _broadcast_gate_changed()
    return {"ok": True}
