"""REST endpoints for the text-to-image (t2i) flow.

The T2iRunner singleton is installed by the FastAPI lifespan via
set_t2i_runner(). Prompt writing and caption resolution are review-only
(they write nothing); batches run on the server after POST /batches and
report on the ``t2i`` WebSocket channel. The image, path and output-preview
routes read only the DB (or nothing), so they work while the runner is down.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import datetime
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import AfterValidator, BaseModel, Field

from backend.config import (
    get_comfy_config,
    get_library_root,
    get_t2i_config,
    load_app_config,
)
from backend.api.categories import checked_category_ids
from backend.api.errors import trash_failed_error
from backend.dependencies import get_db, get_generation_process
from backend.services.t2i_service import T2iService
from backend.services.gpu_lock import GPU_FREE, gpu_busy_http_error
from metascan.core.library_paths import (
    output_root_problem,
    relative_to_library,
    resolve_under_library,
)
from metascan.core.comfy_bindings import BindingError
from metascan.core.comfy_client import ComfyError, GpuBusyError, PresetNotFoundError
from metascan.core.i2v_output import (
    I2vOutputError,
    output_prefix_warnings,
    resolve_output_target,
)
from metascan.core.t2i_captions import CaptionFilterError, CaptionStore
from metascan.core.t2i_characters import Library
from metascan.core.t2i_form import (
    ASPECT_RATIOS,
    SEED_MAX,
    SEED_POLICIES,
    T2iFormError,
    validate_form_patch,
)
from metascan.core.t2i_models import MODEL_PROFILES, effective_identity
from metascan.core.t2i_runner import (
    MAX_VARIANTS,
    BatchRequest,
    T2iConflictError,
    T2iNotFoundError,
    T2iRequestError,
    T2iUnavailableError,
    default_output_root,
)
from metascan.core.vlm_client import VlmError
from metascan.core.vlm_select import VlmSelectError
from metascan.core.writer_adapters import (
    WriterAdapterUnavailable,
    parse_adapter_writer_id,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/t2i", tags=["t2i"])

_runner: Optional[Any] = None


def set_t2i_runner(runner: Any) -> None:
    """Install the T2iRunner singleton. Pass None to clear (tests)."""
    global _runner
    _runner = runner


def get_t2i_runner() -> Any:
    return _runner


def _require_runner() -> Any:
    if _runner is None:
        raise HTTPException(status_code=503, detail="t2i runner is not running")
    return _runner


def _service() -> T2iService:
    return T2iService(get_db())


# What the runner and the stores raise, and the status each one means. The
# order matters: the t2i errors and PresetNotFoundError are RuntimeErrors,
# which are otherwise a 502.
_BAD_REQUEST = (
    T2iRequestError,
    BindingError,
    PresetNotFoundError,
    T2iFormError,
    CaptionFilterError,
)


def _http_error(exc: Exception) -> Optional[HTTPException]:
    """The HTTP answer for a runner error, or None for an unexpected one
    (which stays a 500 with a traceback in the log)."""
    if isinstance(exc, WriterAdapterUnavailable):
        # The dialog falls back to Base on this code.
        return HTTPException(
            status_code=409,
            detail={
                "code": exc.code,
                "message": str(exc),
                "writer_id": exc.writer_id,
            },
        )
    if isinstance(exc, _BAD_REQUEST):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, T2iNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, T2iConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, (T2iUnavailableError, VlmSelectError)):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, GpuBusyError):  # training took the GPU mid-submit
        return gpu_busy_http_error()
    if isinstance(exc, (ComfyError, VlmError, TimeoutError, RuntimeError)):
        return HTTPException(status_code=502, detail=str(exc))
    return None


class LoraSpec(BaseModel):
    """Typed, unlike I2V's free-form dicts: a missing name is a 422 here
    rather than a KeyError deep in the runner."""

    name: str
    strength: float


class CaptionFilterBody(BaseModel):
    filter: Optional[Dict[str, Any]] = None


def _writer_choice(value: str) -> str:
    if value in ("base", "base+taste") or parse_adapter_writer_id(value) is not None:
        return value
    raise ValueError("writer must be 'base', 'base+taste' or 'adapter:<id>'")


# The writers a request may ask for: the base writer, the base writer with
# taste examples, or a prompt-writer adapter (``adapter:<id>``).
WriterChoice = Annotated[str, AfterValidator(_writer_choice)]


class CaptionRequest(BaseModel):
    caption: str
    seed: int
    model: str
    # Caption directions for /prompt; None means the config's default.
    directions: Optional[bool] = None


class PromptRequest(CaptionRequest):
    # One draft per variant; variant k > 0 is written with angle k-1.
    variants: int = Field(default=1, ge=1, le=MAX_VARIANTS)
    writer: WriterChoice = "base"
    # The dialog's generation categories: an ``all``-scope adapter writes
    # with them as a CATEGORIES line (the user turn it was trained on).
    category_ids: List[int] = Field(default_factory=list)


class VariantPrompt(BaseModel):
    """One variant's prompt as Generate sends it. ``draft`` is what the
    writer produced (None: typed from scratch, writer ``manual``)."""

    prompt: str
    negative: Optional[str] = None
    draft: Optional[str] = None
    writer_id: Optional[str] = None
    # The VLM model that wrote ``draft`` (the /prompt draft's
    # ``writer_model``); checked against the writer-eligible models.
    writer_model: Optional[str] = None
    variant_index: int
    # What the drafts were written for (the /prompt response's
    # resolved_caption / direction / categories, a hand-back frame's
    # ``lineage`` or the tile's row): stored as the image's lineage.
    resolved_caption: Optional[str] = Field(default=None, max_length=8000)
    direction: Optional[str] = Field(default=None, max_length=8000)
    categories: Optional[List[str]] = Field(default=None, max_length=64)


class BatchBody(BaseModel):
    mode: str
    model: str
    preset_id: int
    megapixels: float
    seed: int
    seed_policy: str
    batch_size: int = 1
    count_per_batch: int = 1
    loras: List[LoraSpec] = Field(default_factory=list)
    # Manual fields
    caption: Optional[str] = None
    prompt: Optional[str] = None
    negative: Optional[str] = None
    aspect_ratio: Optional[str] = None
    # Random field
    filter: Optional[Dict[str, Any]] = None
    # Caption directions; None means the config's default.
    directions: Optional[bool] = None
    # Categories every image is tagged with at ingest; unknown ids are a 404
    # before the batch starts.
    category_ids: List[int] = Field(default_factory=list)
    # Prompt variants per caption, sharing its seeds, and who drafts them.
    variants: int = Field(default=1, ge=1, le=MAX_VARIANTS)
    writer: WriterChoice = "base"
    # Manual / a Random first batch: one prompt per variant (with drafts).
    # Absent: ``prompt``/``negative`` are the single typed prompt.
    prompts: Optional[List[VariantPrompt]] = None


def _list_slots(library: Library) -> List[str]:
    """What characters and wildcards can draw: the appearance's engine
    slots in their order (``person_appearance.yaml``), then every list by
    name, one per slot (``breasts.female`` and ``breasts.male`` are both
    ``breasts``)."""
    appearance = library.appearance
    ordered = list(appearance.engine.slots) if appearance is not None else []
    present = {key.split(".")[0] for key, values in library.lists.items() if values}
    return ordered + sorted(present - set(ordered))


def _csv_state(captions: CaptionStore) -> Dict[str, Any]:
    available = captions.available()
    return {
        "available": available,
        "total": captions.total(),
        "error": None if available else captions.error(),
    }


@router.get("/config")
async def t2i_config() -> Dict[str, Any]:
    runner = _require_runner()
    config = load_app_config()
    cfg = get_t2i_config(config)
    library_and_warnings = await asyncio.to_thread(runner.library.get)
    library, warnings = library_and_warnings
    cfg["models"] = [
        {
            "id": profile.id,
            "label": profile.label,
            "has_negative": profile.has_negative,
            "identity": effective_identity(profile, cfg["identity"]),
        }
        for profile in MODEL_PROFILES.values()
    ]
    # The library folder, and the saved root as the form shows it: relative
    # to it (null when a value saved before that rule lies outside it).
    cfg["library_root"] = get_library_root(config)
    cfg["output_root_relative"] = relative_to_library(
        cfg["output_root"], cfg["library_root"]
    )
    cfg["aspect_ratios"] = list(ASPECT_RATIOS)
    cfg["seed_policies"] = list(SEED_POLICIES)
    cfg["seed_max"] = SEED_MAX
    # The first call may build the caption index (about a second on the real
    # file), so it runs off the event loop.
    cfg["csv"] = await asyncio.to_thread(_csv_state, runner.captions)
    cfg["wildcards"] = {"slots": _list_slots(library), "warnings": warnings}
    return cfg


@router.get("/captions/meta")
async def caption_meta() -> Dict[str, Any]:
    runner = _require_runner()
    meta: Dict[str, Any] = await asyncio.to_thread(runner.captions.meta)
    return meta


@router.post("/captions/count")
async def count_captions(body: CaptionFilterBody) -> Dict[str, int]:
    runner = _require_runner()
    try:
        count = await asyncio.to_thread(runner.captions.count, body.filter)
        total = await asyncio.to_thread(runner.captions.total)
    except Exception as exc:
        mapped = _http_error(exc)
        if mapped is None:
            raise
        raise mapped from exc
    return {"count": count, "total": total}


@router.post("/captions/random")
async def random_caption(body: CaptionFilterBody) -> Dict[str, Any]:
    """One caption row chosen at random among those the filter keeps: the
    dialog's dice button, to preview what a Random run would draw from."""
    runner = _require_runner()
    captions: CaptionStore = runner.captions
    try:
        if not await asyncio.to_thread(captions.available):
            reason = await asyncio.to_thread(captions.error)
            raise HTTPException(
                status_code=503,
                detail=f"caption CSV unavailable: {reason or 'unknown error'}",
            )
        # count() raises for a bad filter (400); a filter that keeps nothing
        # is a 404, not a 400: it is a valid question with an empty answer.
        if await asyncio.to_thread(captions.count, body.filter) == 0:
            raise HTTPException(status_code=404, detail="no captions match the filter")
        picker = await asyncio.to_thread(captions.picker, body.filter, random.Random())
        row = await asyncio.to_thread(picker.next)
    except HTTPException:
        raise
    except Exception as exc:
        mapped = _http_error(exc)
        if mapped is None:
            raise
        raise mapped from exc
    return row.to_dict()


@router.get("/captions/tokens")
async def caption_tokens() -> Dict[str, Any]:
    """The tokens a caption may use: character names, owner-bound slots
    (``__HAIR__`` ...) and plain wildcard lists, for the caption box's
    ``__`` completion."""
    runner = _require_runner()
    try:
        return dict(await runner.caption_tokens())
    except Exception as exc:
        mapped = _http_error(exc)
        if mapped is None:
            raise
        raise mapped from exc


@router.post("/captions/resolve")
async def resolve_caption(body: CaptionRequest) -> Dict[str, Any]:
    runner = _require_runner()
    try:
        resolved = await runner.resolve(
            caption=body.caption, seed=body.seed, model=body.model
        )
    except Exception as exc:
        mapped = _http_error(exc)
        if mapped is None:
            raise
        raise mapped from exc
    return {
        "resolved_caption": resolved.text,
        "characters": resolved.characters,
        "attributes": resolved.attributes,
        "warnings": resolved.warnings,
    }


@router.post("/prompt", dependencies=GPU_FREE)
async def generate_prompt(body: PromptRequest) -> Dict[str, Any]:
    runner = _require_runner()
    category_ids = await checked_category_ids(body.category_ids)
    try:
        result = await runner.generate_prompt(
            caption=body.caption,
            seed=body.seed,
            model=body.model,
            directions=body.directions,
            variants=body.variants,
            writer=body.writer,
            category_ids=category_ids,
        )
    except Exception as exc:
        mapped = _http_error(exc)
        if mapped is None:
            raise
        raise mapped from exc
    return {
        "prompt": result.prompt,
        "negative": result.negative,
        "resolved_caption": result.resolved_caption,
        "warnings": result.warnings,
        "direction": result.direction,
        "direction_parts": result.direction_parts,
        "categories": result.categories,
        # drafts[0] is the top-level prompt/negative.
        "drafts": [
            {
                "prompt": d.prompt,
                "negative": d.negative,
                "writer_id": d.writer_id,
                "writer_model": d.writer_model,
                "variant_index": d.variant_index,
                "angle": d.angle,
            }
            for d in result.drafts
        ],
    }


async def _notify_process() -> None:
    """The owner started a batch: that clears a stop, and the panel updates now."""
    process = get_generation_process("t2i")
    if process is not None:
        await process.owner_batch_starting()
        process.poke()


@router.post("/batches", dependencies=GPU_FREE)
async def start_batch(body: BatchBody) -> Dict[str, Any]:
    runner = _require_runner()
    category_ids = await checked_category_ids(body.category_ids)
    request = BatchRequest(
        mode=body.mode,
        model=body.model,
        preset_id=body.preset_id,
        megapixels=body.megapixels,
        seed=body.seed,
        seed_policy=body.seed_policy,
        batch_size=body.batch_size,
        count_per_batch=body.count_per_batch,
        loras=[lora.model_dump() for lora in body.loras],
        caption=body.caption,
        prompt=body.prompt,
        negative=body.negative,
        aspect_ratio=body.aspect_ratio,
        filter=body.filter,
        directions=body.directions,
        category_ids=category_ids,
        variants=body.variants,
        writer=body.writer,
        prompts=(
            [entry.model_dump() for entry in body.prompts]
            if body.prompts is not None
            else None
        ),
    )
    try:
        started = await runner.start_batch(request)
    except Exception as exc:
        mapped = _http_error(exc)
        if mapped is None:
            raise
        raise mapped from exc
    await _notify_process()
    return {
        "batch_id": started.batch_id,
        "total_images": started.total_images,
        "warnings": started.warnings,
    }


@router.get("/batches")
async def list_batches() -> List[Dict[str, Any]]:
    runner = _require_runner()
    rows: List[Dict[str, Any]] = runner.active_batches()
    return rows


@router.get("/jobs/{job_id}")
async def pending_job(job_id: int) -> Dict[str, Any]:
    """A queued / running image's caption, prompt and settings, read-only
    (the dialog's placeholder tile). 404 for a job that is not a T2I one,
    and for a scorecard job (blind until graded)."""
    runner = _require_runner()
    job = await asyncio.to_thread(get_db().get_generation_job, job_id)
    info = runner.pending_job_info(job) if job and job.get("t2i_batch_id") else None
    if info is None:
        raise HTTPException(status_code=404, detail=f"No image job {job_id}")
    result: Dict[str, Any] = info
    return result


@router.post("/batches/{batch_id}/cancel")
async def cancel_batch(batch_id: str) -> Dict[str, str]:
    """Cancel a batch. Idempotent: one that is already over answers the same
    ``cancelled``; only an id the runner has never seen is a 404."""
    runner = _require_runner()
    try:
        await runner.cancel_batch(batch_id)
    except Exception as exc:
        mapped = _http_error(exc)
        if mapped is None:
            raise
        raise mapped from exc
    return {"status": "cancelled"}


@router.get("/images")
async def list_images(
    limit: int = Query(60, ge=1, le=200), before_id: Optional[int] = None
) -> List[Dict[str, Any]]:
    return await _service().list_images(limit, before_id)


@router.patch("/images/{image_id}")
async def update_image_form_state(
    image_id: int, body: Dict[str, Any]
) -> Dict[str, Any]:
    """Autosave the dialog's form into one image's editable ``form_state``.

    Partial: send only what changed, or the whole form. The image's
    as-rendered columns (``prompt_used``, ``seed``, ``model``, ...) are
    facts about the picture and not reachable from here. Needs neither the
    runner nor ComfyUI, so it works while either is down.
    """
    try:
        patch = validate_form_patch(body)
    except T2iFormError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    row = await _service().update_form_state(image_id, patch)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No t2i image {image_id}")
    return row


@router.delete("/images/{image_id}")
async def delete_image(image_id: int) -> Dict[str, str]:
    try:
        deleted = await _service().delete_image(image_id)
    except OSError as exc:  # trash_file: neither trashed nor deleted
        raise trash_failed_error(f"Deleting T2I image {image_id}", exc) from None
    if not deleted:
        raise HTTPException(status_code=404, detail=f"No t2i image {image_id}")
    return {"status": "deleted"}


@router.post("/scorecards/{scorecard_id}/delete-graded")
async def delete_graded_scorecard_images(scorecard_id: str) -> Dict[str, Any]:
    """Delete a scorecard's graded images, keeping their grades, lineage and
    thumbnails in tombstones (the scorecard still counts them); ungraded
    ones stay. 409 ``scorecard_running`` while that scorecard renders."""
    from backend.services.scorecard import running_scorecard

    running = running_scorecard()
    if running is not None and running.get("scorecard_id") == scorecard_id:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "scorecard_running",
                "message": "This scorecard is still rendering: wait for it to finish.",
            },
        )
    return await _service().delete_graded_scorecard_images(scorecard_id)


@router.get("/paths")
async def list_paths() -> List[str]:
    """Native paths of every generated image still in the library, for the
    smart-folder "Generated with T2I" rule. One flat list rather than a
    per-image flag on /api/media, so the grid's covering indexes stay put."""
    return await _service().list_paths()


@router.get("/output-preview")
def output_preview(root: str = "", prefix: str = "") -> Dict[str, Any]:
    """Where an image generated right now would land, for the T2I config
    tab's live preview. Always 200: a problem with the (unsaved, mid-edit)
    values is data for the form -- ``error`` -- not a failed request.

    ``root`` is relative to the library root, as it is saved. A blank
    ``root`` previews the default root, ``<comfy.output_root>/t2i``,
    which is created on demand and so is never checked for existence; a
    given one must be an existing directory, as at generation time. Sync on
    purpose (threadpool): it stats a possibly slow mount."""
    warnings = output_prefix_warnings(prefix)
    given = root.strip()
    config = load_app_config()
    if given:
        library_root = get_library_root(config)
        problem = output_root_problem(given, library_root)
        if problem:
            return {"path": None, "error": problem, "warnings": warnings}
        resolved = resolve_under_library(given, library_root)
        assert resolved is not None  # given is not blank
        base = resolved
    else:
        base = default_output_root(get_comfy_config(config)["output_root"])
    try:
        target = resolve_output_target(
            str(base), prefix, datetime.now(), int(time.time())
        )
    except I2vOutputError as exc:
        return {"path": None, "error": str(exc), "warnings": warnings}
    if given and not base.is_dir():
        return {
            "path": None,
            "error": f"Directory does not exist: {base}",
            "warnings": warnings,
        }
    return {
        "path": str(target.directory / f"{target.stem}.png"),
        "error": None,
        "warnings": warnings,
    }
