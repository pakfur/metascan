"""Text-to-image runner: caption resolution, prompt writing, batches.

Layering mirrors I2vRunner: this is the only module that knows about
``t2i_images``; ``ComfyClient`` stays a generic job driver. Correlation
flows one way -- a batch stamps ``t2i_batch_id`` on every job it submits,
and ``handle_job_event`` (registered with ``ComfyClient.on_job_event``)
turns the finished jobs back into ``t2i_images`` rows and counters.

A batch is planned completely before anything happens (``start_batch``):
every static problem is a named error, the whole seed sequence is known,
and so is the seed the dialog should show afterwards (``next_seed``). Only
then is state created, events are emitted and a background task takes over.
That task is a producer (it writes the prompts) and a consumer (it submits
the jobs, at most ``window`` unfinished at a time) over a small queue;
whether they take turns or overlap follows ``unload_vlm_during_generation``
(spec 6.3). Every batch ends with exactly one terminal frame:
``batch_complete``, ``batch_cancelled`` or ``batch_error``.

State is in memory, event-loop only (no locks): a restart drops unsubmitted
steps, and jobs ComfyClient re-enqueues still ingest, without a form state.
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import copy
import dataclasses
import json
import logging
import os
import random
import re
import sqlite3
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    ContextManager,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    TypeVar,
)

from metascan.core.judgments import (
    DRAFT_WRITERS,
    WRITER_BASE,
    WRITER_BASE_TASTE,
    WRITER_FALLBACK,
    WRITER_MANUAL,
    WRITER_STRUCTURED,
    WriterModelError,
    check_writer_model,
    writer_id_allowed,
    normalize_prompt,
)
from metascan.core.comfy_bindings import Bindings, GenerationParams, resolve_bindings
from metascan.core.generation_categories import tag_generated_media
from metascan.core.library_paths import resolve_under_library
from metascan.core.i2v_output import I2vOutputError, resolve_output_target
from metascan.core.t2i_captions import CaptionPicker, CaptionRow, CaptionStore
from metascan.core.t2i_directions import (
    Direction,
    DirectionSettings,
    SnippetCache,
    build_direction,
)
from metascan.core.t2i_characters import (
    MarkedCaption,
    ResolvedCaption,
    mark_caption,
    resolve_caption,
)
from metascan.core import t2i_structured
from metascan.core.t2i_structured import StructuredError
from metascan.core.t2i_form import (
    ASPECT_RATIOS,
    SEED_MAX,
    SEED_POLICIES,
    T2I_MODES,
    T2iFormError,
    build_form_state,
    next_seed,
    normalize_loras,
    render_seconds,
    t2i_dims,
)
from metascan.core.t2i_models import (
    MODEL_PROFILES,
    T2iModelError,
    T2iModelProfile,
    effective_identity,
    get_profile,
)
from metascan.core.prompt_store import get_prompt_store
from metascan.core.t2i_prompt import (
    ComposedPrompts,
    add_categories_line,
    compose_guided_t2i_prompts,
    fallback_prompt,
    parse_t2i_output,
    strip_parentheses,
)
from metascan.core.taste_examples import variant_angles
from metascan.core.t2i_wildcards import LibraryCache
from metascan.core.scorecard_blind import blind_step
from metascan.core.vlm_client import (
    AdapterLoadingError,
    AdapterNotLoadedError,
    VlmError,
)
from metascan.core.vlm_models import REGISTRY as VLM_REGISTRY
from metascan.core.vlm_models import writer_missing_hint
from metascan.core.writer_adapters import (
    ADAPTER_LOADING,
    WriterAdapterUnavailable,
    parse_adapter_writer_id,
)
from metascan.core.vlm_select import VlmSelectError, pick_vlm_model
from metascan.utils.app_paths import get_data_dir
from metascan.utils.log_files import get_file_logger
from metascan.utils.path_utils import to_native_path, to_posix_path

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

EventCb = Callable[[str, str, Dict[str, Any]], None]
# (resolved caption, target model id) -> (examples, warning); never raises
# for an expected degrade (TasteExamplesService.examples_for).
TasteExamplesFn = Callable[[str, str], Awaitable[Tuple[List[str], Optional[str]]]]

# Warning texts the dialog shows verbatim.
WARN_VLM_UNAVAILABLE = "VLM unavailable - used the resolved caption"
WARN_NEGATIVE_IGNORED = "negative prompt ignored: the workflow has no MS_NEGATIVE node"
WARN_TASTE_PREFIX = "taste guidance unavailable: "
WARN_TASTE_UNCONFIGURED = WARN_TASTE_PREFIX + "no taste service is running"
WARN_TASTE_NO_PREAMBLE = (
    WARN_TASTE_PREFIX + "T2I_EXAMPLES_PREAMBLE is missing from meta_prompt.yml"
)
WARN_TYPED_PROMPT_ONCE = (
    "PROMPTS applies to written prompts: the typed prompt renders once"
)
# The structured writer (2-4 character tokens) takes no taste examples.
WARN_STRUCTURED_NO_TASTE = (
    "taste examples are not used for captions with two or more characters"
)
WARN_STRUCTURED_PROSE = (
    "structured prompt unavailable ({reason}) - the prompt was written as prose"
)
# The file t2i.structured_json_log appends to, in the logs directory.
STRUCTURED_LOG_NAME = "structured_prompts.log"

# Prompt variants per caption, and the writers a request may ask for
# (besides ``adapter:<id>``, a prompt-writer adapter, used without examples).
MAX_VARIANTS = 4
REQUEST_WRITERS: Tuple[str, ...] = (WRITER_BASE, WRITER_BASE_TASTE)

_VLM_TEMPERATURE = 0.6

# caption_image: a description, not a creative rewrite, so a cooler sampler;
# eight sentences of plain prose fit well inside the budget.
CAPTION_USER_PROMPT = "Describe this image."
CAPTION_TEMPERATURE = 0.3
CAPTION_MAX_TOKENS = 400
_CAPTION_BRACES_RE = re.compile(r"[{}]")
_CAPTION_UNDERSCORES_RE = re.compile(r"__+")


def plain_caption(raw: str) -> str:
    """A VLM's description as plain caption text: no parentheses, braces or
    ``__`` runs (the caption engine's markup: a ``{NAME}`` keeps its name and
    a ``__WORD__`` its word), no wrapping quotes, the whitespace of each line
    collapsed and blank lines dropped."""
    text = _CAPTION_BRACES_RE.sub("", raw or "")
    text = strip_parentheses(_CAPTION_UNDERSCORES_RE.sub(" ", text))
    lines = [" ".join(line.split()) for line in text.splitlines()]
    text = " ".join(line for line in lines if line).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def _no_hold(by: str) -> ContextManager[None]:
    return contextlib.nullcontext()


async def _nothing_to_wait_for() -> None:
    return None


# How long POST /batches waits for a busy writer to load a new adapter
# before refusing the Random batch (409 adapter_loading).
_ADAPTER_PREPARE_WAIT_S = 15.0
_VLM_TIMEOUT_S = 240.0
_TERMINAL_JOB_STATES = ("done", "failed", "cancelled")
# Finished batches remembered (so a cancel of one is "already over", not
# "unknown") and per-job snapshots kept before the oldest are evicted.
_FINISHED_KEEP = 50
_JOB_META_LIMIT = 2000


class T2iRequestError(RuntimeError):
    """Caller error -- the route answers 400 with the message."""


class T2iNotFoundError(RuntimeError):
    """An id the runner has never seen -- the route answers 404."""


class T2iConflictError(RuntimeError):
    """Another Random batch is running -- the route answers 409. The
    message starts with ``random_batch_active``."""


class T2iUnavailableError(RuntimeError):
    """The t2i runner cannot serve the request -- the route answers 503."""


@dataclass
class BatchRequest:
    mode: str
    model: str
    preset_id: int
    megapixels: float
    seed: int
    seed_policy: str
    batch_size: int = 1
    count_per_batch: int = 1
    loras: List[Dict[str, Any]] = field(default_factory=list)
    # Manual fields. A Random request may carry them too: one with a prompt
    # renders it as its first step (see ``_supplies_first_step``), one with
    # only a caption has a prompt written for it (``_names_first_caption``).
    caption: Optional[str] = None
    prompt: Optional[str] = None
    negative: Optional[str] = None
    aspect_ratio: Optional[str] = None
    # Random field
    filter: Optional[Dict[str, Any]] = None
    # Caption directions; None means the config's t2i.directions.enabled.
    directions: Optional[bool] = None
    # Categories every image of the batch is tagged with at ingest. The
    # route has already checked they exist; one deleted mid-batch is skipped.
    category_ids: List[int] = field(default_factory=list)
    # Prompt variants per caption (1..MAX_VARIANTS): each is its own step
    # sharing the caption's seeds. ``writer`` drafts the written ones.
    variants: int = 1
    writer: str = WRITER_BASE
    # Manual, or a Random batch's first caption: one supplied prompt per
    # variant, ``{prompt, negative, draft, writer_id, writer_model,
    # variant_index}``. None
    # means ``prompt``/``negative`` are the single supplied prompt (typed:
    # writer ``manual``, no draft).
    prompts: Optional[List[Dict[str, Any]]] = None
    # Set only by the writer-adapter scorecard (never by a route): every
    # image of the batch records it in ``t2i_images.scorecard_id``.
    scorecard_id: Optional[str] = None
    # The brief the scorecard batch renders (recorded with its batch id
    # before any job is submitted, so a late ingest finds the scorecard).
    scorecard_brief: Optional[int] = None


@dataclass
class BatchStarted:
    batch_id: str
    total_images: int
    warnings: List[str]


@dataclass
class PromptDraft:
    """One variant's draft from POST /api/t2i/prompt."""

    prompt: str
    negative: Optional[str]
    writer_id: str
    variant_index: int
    angle: Optional[str] = None
    # The VLM model that wrote it; None for a fallback draft.
    writer_model: Optional[str] = None


@dataclass
class PromptResult:
    prompt: str  # drafts[0]'s, kept for older clients
    negative: Optional[str]
    resolved_caption: str
    warnings: List[str]
    direction: Optional[str] = None
    direction_parts: List[str] = field(default_factory=list)
    drafts: List[PromptDraft] = field(default_factory=list)
    # The names of the request's category_ids: the drafts' lineage (an
    # ``all``-scope adapter wrote with them as its CATEGORIES line).
    categories: List[str] = field(default_factory=list)


@dataclass
class _Batch:
    """One planned batch: every input resolved, nothing rendered yet."""

    id: str
    req: BatchRequest  # normalised copy (loras cleaned); the caller's is untouched
    profile: T2iModelProfile
    bindings: Bindings
    loras: List[Dict[str, Any]]
    seeds: List[int]  # one per image, in render order (variants repeat theirs)
    # The planned seeds of each caption; every variant step of a caption
    # renders the same list, so siblings differ by prompt, not by seed.
    caption_seeds: List[List[int]]
    # One entry per step, in order: (caption index, variant index). A
    # caption's variant steps are consecutive.
    plan: List[Tuple[int, int]]
    # Images rendered once each step is done (cumulative, one per step).
    step_ends: List[int]
    variant_groups: List[str]  # one id per caption
    total_steps: int
    next_seed: Optional[int]  # the first unused seed after the run, if there is one
    root: str  # output root directory (absolute)
    prefix: str  # output prefix template, relative to the root
    content_mode: str
    identity: str
    directions: bool  # caption directions on for this batch
    direction_settings: DirectionSettings
    window: asyncio.Semaphore
    picker: Optional[CaptionPicker]
    warnings: List[str]
    started_at: str
    phase: str  # "prompting" | "rendering"
    prompting: bool  # still writing prompts (Random batches only)
    # The adapter GGUF the writer applies (writer ``adapter:<id>``), resolved
    # when the batch was planned; None for the base writer.
    lora_path: Optional[Path] = None
    # That adapter's base model, read from the registry at plan time.
    adapter_base: Optional[str] = None
    # An ``all``-scope adapter's CATEGORIES line: the batch's category names
    # (read at plan time); empty for the base writers and a one-category
    # adapter, which were trained without the line.
    adapter_categories: List[str] = field(default_factory=list)
    # The names of the batch's category_ids (read at plan time): every
    # written step's lineage.
    category_names: List[str] = field(default_factory=list)
    # The supplied caption's resolved text and direction (lineage for the
    # writer training data), worked out once.
    supplied_lineage: Optional[Tuple[Optional[str], Optional[str]]] = None
    step: Optional[Dict[str, Any]] = None  # snapshot of the step on show
    # Every step written so far, in order: a prompt can be written well ahead
    # of the render, and waits here until its images are the ones rendering.
    steps: List[Dict[str, Any]] = field(default_factory=list)
    shown: int = -1  # index in ``steps`` of the step on show
    images_done: int = 0
    images_failed: int = 0
    last_error: Optional[str] = None
    task: Optional["asyncio.Task[None]"] = None
    # Jobs submitted whose terminal job_update has not arrived. Each holds
    # one slot of ``window``; membership IS ownership of the slot, so a slot
    # is released exactly once however many events arrive.
    pending: Set[int] = field(default_factory=set)
    # "complete" | "cancelled" | "error" once the terminal frame is decided.
    finished: Optional[str] = None
    # Submitted jobs not yet accounted for: waiting for their image to be
    # ingested, or for a failed / cancelled update. A job leaves this set
    # exactly once, which is what makes every counter exact.
    unresolved: Set[int] = field(default_factory=set)
    # Jobs whose outputs have been announced and whose ingest is running.
    ingesting: Set[int] = field(default_factory=set)
    resolved: int = 0  # jobs accounted for; the batch ends when it reaches the total
    # Set by ``_retire``: the terminal frame went out (``wait_finished``).
    over: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def mode(self) -> str:
        return self.req.mode

    @property
    def total_images(self) -> int:
        return len(self.seeds)

    def step_seeds(self, index: int) -> List[int]:
        """The seeds of step ``index`` (0-based): its caption's, shared by
        every variant of that caption. The first is the prompt seed."""
        return list(self.caption_seeds[self.plan[index][0]])

    def variants_of(self, caption: int) -> int:
        return sum(1 for c, _ in self.plan if c == caption)

    @property
    def rendering_step(self) -> int:
        """Index (0-based) of the step being rendered: the first one whose
        images are not all accounted for. Renders run in submission order, so
        this is the step of the image ComfyUI is working on. Steps can differ
        in size (a shortened last caption), hence the cumulative ends."""
        index = bisect.bisect_right(self.step_ends, self.resolved)
        return min(index, self.total_steps - 1)

    @property
    def current_seed(self) -> Optional[int]:
        """The seed of the image being rendered (the first one not yet
        accounted for); once every image is, the next unused seed."""
        if self.resolved < len(self.seeds):
            return self.seeds[self.resolved]
        return self.next_seed


@dataclass
class _Step:
    """One caption's worth of images: a prompt and the seeds it renders with."""

    index: int  # 0-based
    # Provenance: the given caption for a supplied step (Manual, or a Random
    # batch's first), the raw row for a drawn one.
    caption: str
    aspect_ratio: str
    seeds: List[int]
    prompt: str
    negative: Optional[str]
    warnings: List[str]
    width: int
    height: int
    direction: Optional[str] = None
    direction_parts: List[str] = field(default_factory=list)
    # Who wrote the prompt (judgments.WRITER_*): ``manual`` for a typed one.
    writer_id: Optional[str] = None
    # The VLM model id behind a base / base+taste draft (None otherwise).
    writer_model: Optional[str] = None
    variant_group: Optional[str] = None  # one id per caption
    variant_index: int = 0
    variants: int = 1  # steps the caption has
    # The writer's draft (None: typed from scratch). Rendered ``prompt`` may
    # be the owner's edit of it; the ingest records whether it differs.
    draft: Optional[str] = None
    # The caption as the writer saw it (tokens resolved for this step's
    # prompt seed); stored for the writer training data.
    resolved_caption: Optional[str] = None
    # A supplied step's direction as Generate Prompt wrote its drafts with
    # (lineage only; ``direction`` stays what this run itself directed).
    lineage_direction: Optional[str] = None
    # The category names of the request the prompt was written for (an
    # ``all``-scope adapter's CATEGORIES line); None for a typed prompt.
    categories: Optional[List[str]] = None
    # Manual only: the Negative box as typed (kept even if the workflow
    # cannot take it), for the image's form state.
    form_negative: Optional[str] = None

    @property
    def prompt_seed(self) -> int:
        """The seed the step's plain wildcards were drawn with: its first
        image's. The characters do not use it; they follow the caption."""
        return self.seeds[0]


@dataclass
class _CaptionContext:
    """What every variant of one written caption shares, worked out once:
    the caption (drawn or named), its ratio and size, the resolved text,
    the direction and the taste examples."""

    index: int  # caption index in the batch
    caption: str
    aspect_ratio: str
    width: int
    height: int
    seeds: List[int]
    resolved_text: str
    direction: Optional[Direction]
    examples: List[str]
    warnings: List[str]
    # Set when the caption is written structured (t2i_structured.applies).
    marked: Optional[MarkedCaption] = None


def default_output_root(comfy_output_root: Any) -> Path:
    """``<comfy.output_root>/t2i``, as an absolute path.

    Absolute because ``resolve_output_target`` refuses a relative root and
    ``comfy.output_root`` defaults to the relative ``data/storyboards``.
    """
    base = Path(to_native_path(str(comfy_output_root)))
    return Path(os.path.abspath(base / "t2i"))


def t2i_output_root(
    configured: Any, comfy_output_root: Any, library_root: Any = None
) -> Path:
    """The folder every T2I image is written under: the configured
    ``t2i.output_root`` when it is set -- relative to ``library_root``
    (``library_paths.resolve_under_library``; an absolute value saved
    before that rule is used as is) -- else :func:`default_output_root`.
    The dated folders of ``t2i.output_prefix`` sit below it. One place for
    both readers: the runner places each batch here (``_placement``), and a
    full clean's re-ingest checks it for a drive that is not mounted."""
    resolved = resolve_under_library(configured, library_root)
    if resolved is not None:
        return resolved
    return default_output_root(comfy_output_root)


def plan_seeds(
    policy: str, first: int, requested: int, rng: random.Random
) -> List[int]:
    """The seed of every image in a run, ``first`` first.

    Increment and decrement stop early -- the list is shorter than
    ``requested`` -- rather than leave ``0..SEED_MAX``, wrap or repeat a
    seed. Fixed repeats ``first``; random draws the rest from ``rng``.
    """
    seeds = [first]
    while len(seeds) < requested:
        following = next_seed(policy, seeds[-1], rng)
        if following is None:
            break
        seeds.append(following)
    return seeds


def _check_seed(seed: Any) -> int:
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= SEED_MAX:
        raise T2iRequestError(f"Seed must be a whole number from 0 to {SEED_MAX}")
    return int(seed)


def _check_count(value: Any, label: str, maximum: int) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= maximum
    ):
        raise T2iRequestError(f"{label} must be a whole number from 1 to {maximum}")
    return int(value)


def _check_aspect(aspect: Any) -> None:
    if aspect not in ASPECT_RATIOS:
        raise T2iRequestError(
            f"Aspect ratio {aspect!r} is not supported; use one of "
            f"{', '.join(ASPECT_RATIOS)}"
        )


def _supplies_first_step(req: BatchRequest) -> bool:
    """A Random request that carries a prompt (or one per variant in
    ``prompts``) renders it as its first caption (the dialog's Generate
    Prompt, then Generate): nothing is drawn and no prompt is written for
    it, the rest are drawn as usual. A blank prompt supplies nothing, and
    neither does a caption or ratio without one."""
    if req.mode != "random":
        return False
    if req.prompts:
        return True
    return isinstance(req.prompt, str) and req.prompt.strip() != ""


def _check_writer(writer: Any) -> str:
    if writer not in REQUEST_WRITERS and parse_adapter_writer_id(writer) is None:
        raise T2iRequestError(
            f"Unknown writer {writer!r}; use one of {', '.join(REQUEST_WRITERS)} "
            "or adapter:<id>"
        )
    return str(writer)


def _optional_text(value: Any, label: str) -> Optional[str]:
    if value is None or isinstance(value, str):
        return value
    raise T2iRequestError(f"{label} must be text")


# Bounds on the lineage a prompts[] entry may carry (never logged).
LINEAGE_TEXT_MAX = 8000
LINEAGE_CATEGORIES_MAX = 64
LINEAGE_CATEGORY_NAME_MAX = 200


def _check_lineage(raw: Dict[str, Any], index: int) -> Optional[Dict[str, Any]]:
    """The entry's lineage -- ``resolved_caption`` (what the writer was
    given), ``direction`` and ``categories`` (the CATEGORIES names) -- or
    None when it carries no ``resolved_caption`` (an older client; the
    runner then rebuilds it). Errors name the field, never its text."""
    resolved = raw.get("resolved_caption")
    if resolved is None:
        return None
    label = f"Variant {index + 1}"
    if not isinstance(resolved, str) or len(resolved) > LINEAGE_TEXT_MAX:
        raise T2iRequestError(
            f"{label}: resolved_caption must be text of at most "
            f"{LINEAGE_TEXT_MAX} characters"
        )
    direction = raw.get("direction")
    if direction is not None and (
        not isinstance(direction, str) or len(direction) > LINEAGE_TEXT_MAX
    ):
        raise T2iRequestError(
            f"{label}: direction must be text of at most {LINEAGE_TEXT_MAX} "
            "characters"
        )
    categories = raw.get("categories")
    if categories is not None:
        if (
            not isinstance(categories, list)
            or len(categories) > LINEAGE_CATEGORIES_MAX
            or not all(
                isinstance(c, str) and 0 < len(c) <= LINEAGE_CATEGORY_NAME_MAX
                for c in categories
            )
        ):
            raise T2iRequestError(
                f"{label}: categories must be at most {LINEAGE_CATEGORIES_MAX} "
                f"names of 1 to {LINEAGE_CATEGORY_NAME_MAX} characters"
            )
        categories = list(categories)
    return {
        "resolved_caption": resolved,
        "direction": direction if direction and direction.strip() else None,
        "categories": categories,
    }


def _check_prompts(
    req: BatchRequest, variants: int, db: Any = None
) -> Optional[List[Dict[str, Any]]]:
    """The supplied per-variant prompts, normalised and ordered by
    ``variant_index``; None when the request has none. A prompt without a
    draft was typed from scratch, so its writer is ``manual`` whatever the
    entry says; one with a draft must name the writer that drafted it.

    There may be fewer entries than ``variants`` (1..variants): the
    supplied caption then renders just those, and every later caption of a
    Random batch still gets ``variants``. The dialog sends the one draft on
    show when the drafts it holds no longer match the Variants picker, so a
    writer's draft is never recorded as a typed prompt."""
    if req.prompts is None:
        return None
    if (
        not isinstance(req.prompts, list)
        or not req.prompts
        or len(req.prompts) > variants
    ):
        got = len(req.prompts) if isinstance(req.prompts, list) else "none"
        raise T2iRequestError(
            f"prompts must hold 1 to {variants} entries, one per variant "
            f"(variants={variants}, got {got})"
        )
    entries: List[Dict[str, Any]] = []
    for raw in req.prompts:
        if not isinstance(raw, dict):
            raise T2iRequestError("each prompts entry must be an object")
        index = raw.get("variant_index")
        if isinstance(index, bool) or not isinstance(index, int):
            raise T2iRequestError("variant_index must be a whole number")
        prompt = raw.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise T2iRequestError(f"Variant {index + 1}'s prompt is empty")
        negative = _optional_text(raw.get("negative"), "negative")
        draft = _optional_text(raw.get("draft"), "draft")
        writer_id = raw.get("writer_id")
        if draft is None:
            writer_id = WRITER_MANUAL
        elif not writer_id_allowed(writer_id, db, "t2i"):
            if parse_adapter_writer_id(writer_id) is not None:
                # A draft by an adapter that has gone (deleted, failed, the
                # other kind): 409, so a stale client falls back to Base.
                raise WriterAdapterUnavailable(
                    str(writer_id), "not a ready text-to-image adapter"
                )
            raise T2iRequestError(
                f"writer_id {writer_id!r} of variant {index + 1} is not a writer "
                f"that drafts prompts ({', '.join(DRAFT_WRITERS)} or a ready adapter)"
            )
        try:
            writer_model = check_writer_model(
                writer_id, raw.get("writer_model"), db, "t2i"
            )
        except WriterModelError as exc:
            raise T2iRequestError(f"Variant {index + 1}: {exc}") from exc
        entries.append(
            {
                "prompt": prompt,
                "negative": negative,
                "draft": draft,
                "writer_id": writer_id,
                "writer_model": writer_model,
                "variant_index": index,
                # A typed prompt has no lineage, whatever the entry says.
                "lineage": _check_lineage(raw, index) if draft is not None else None,
            }
        )
    entries.sort(key=lambda e: e["variant_index"])
    if [e["variant_index"] for e in entries] != list(range(len(entries))):
        raise T2iRequestError(
            f"variant_index values must be 0 to {len(entries) - 1}, each once"
        )
    return entries


async def _gather_or_cancel(coros: List[Awaitable[_T]]) -> List[_T]:
    """Run ``coros`` concurrently and return their results in order. The
    first failure cancels the rest and is raised as itself (not as an
    ExceptionGroup), so callers map it like a sequential failure."""
    tasks = [asyncio.ensure_future(c) for c in coros]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for t in done:
            if not t.cancelled() and t.exception() is not None:
                raise t.exception()  # type: ignore[misc]
        return [t.result() for t in tasks]
    finally:
        rest = [t for t in tasks if not t.done()]
        for t in rest:
            t.cancel()
        if rest:
            await asyncio.gather(*rest, return_exceptions=True)


def _names_first_caption(req: BatchRequest) -> bool:
    """A Random request that names a caption but carries no prompt (the
    dialog's Prompt box is empty, its Caption box is not): step 1 has a prompt
    written for THAT caption and no caption is drawn for it; the rest are
    drawn as usual. A prompt wins over a caption, and a blank caption names
    nothing."""
    return (
        req.mode == "random"
        and not _supplies_first_step(req)
        and isinstance(req.caption, str)
        and req.caption.strip() != ""
    )


def _profile(model: Any) -> T2iModelProfile:
    try:
        return get_profile(model)
    except (T2iModelError, TypeError):
        raise T2iRequestError(
            f"Unknown model {model!r}; known models: {', '.join(MODEL_PROFILES)}"
        ) from None


class T2iRunner:
    def __init__(
        self,
        db: Any,
        comfy: Any,
        get_vlm: Callable[[], Any],
        captions: CaptionStore,
        library: LibraryCache,
        output_root: Path,
        get_config: Callable[[], Dict[str, Any]],
        unload_vlm_during_generation: bool = True,
        vlm_installed: Optional[Callable[[str], bool]] = None,
        directions: Optional[SnippetCache] = None,
        get_all_vlms: Optional[Callable[[], List[Any]]] = None,
        taste_examples: Optional[TasteExamplesFn] = None,
        writer_adapter: Optional[Callable[[int], Optional[Path]]] = None,
        # The library folder a configured ``t2i.output_root`` is relative to
        # (backend.config.get_library_root, read per batch); None = none.
        get_library_root: Optional[Callable[[], Optional[str]]] = None,
        vlm_activity_hold: Optional[Callable[[str], ContextManager[None]]] = None,
    ) -> None:
        self.db = db
        # Holds Tagging while the writer prompts (injected by the lifespan:
        # metascan/core never imports backend); default: no hold.
        self._vlm_hold = vlm_activity_hold or _no_hold
        # Adapter id -> its GGUF when the writer's llama-server serves it
        # (``VlmRoles.adapter_path``); None: no adapter can be used.
        self.writer_adapter = writer_adapter
        self._get_library_root = get_library_root or (lambda: None)
        self.comfy = comfy
        # The prompt-writer client; ``get_all_vlms`` lists every distinct
        # VLM client (writer and general roles) -- unloading for ComfyUI
        # frees them all. Without it only the writer is unloaded.
        self.get_vlm = get_vlm
        self.get_all_vlms = get_all_vlms
        # Says whether a model's files are on disk (None: trust the picker).
        # A model that is not installed is "no VLM" -- the resolved caption
        # is the prompt -- not a failure to retry.
        self.vlm_installed = vlm_installed
        self.captions = captions  # public: the routes read them too
        # Snippet lists for caption directions; None turns directions off.
        self.directions = directions
        self.library = library
        # ✓ prompts for the "base+taste" writer; None means guidance
        # is unavailable (a step warning says so and the writer is "base").
        self.taste_examples = taste_examples
        # Where t2i.structured_json_log writes (None: <data dir>/../logs, the
        # server log's directory; tests point it at a temp dir).
        self.structured_log_dir: Optional[Path] = None
        self.output_root = Path(output_root)
        self.unload_vlm_during_generation = unload_vlm_during_generation
        # Called afresh for every prompt and every batch, so an edit to the
        # config file applies to the next request without a restart.
        self._get_config = get_config
        self._on_event: List[EventCb] = []
        self._batches: Dict[str, _Batch] = {}
        self._finished: "OrderedDict[str, _Batch]" = OrderedDict()
        # job id -> batch id, for every submitted job whose terminal update
        # has not arrived; and the per-job snapshot the ingest will need.
        self._job_batch: Dict[int, str] = {}
        self._job_meta: Dict[int, Dict[str, Any]] = {}
        # Ingest tasks spawned by handle_job_event; held so they are not
        # garbage-collected mid-flight and can be drained by aclose().
        self._ingest_tasks: Set["asyncio.Task[None]"] = set()
        # Last filename number handed out (epoch seconds). Two images in the
        # same second must not share one -- see _next_output_number.
        self._last_output_number = 0
        # True while the I2V runner is writing prompts with the shared VLM;
        # wired in lifespan. Keeps a render here from unloading it.
        self.prompting_elsewhere: Callable[[], bool] = lambda: False
        # Awaited between prompt steps of a Random batch; the T2I background
        # process blocks it while the owner has paused T2I (wired in lifespan).
        self.wait_unpaused: Callable[[], Awaitable[None]] = _nothing_to_wait_for
        # Prompt steps mid-call to the writer right now (a pause waits them out).
        self._writing = 0

    def is_writing(self) -> bool:
        """True while a prompt step is mid-call to the writer VLM."""
        return self._writing > 0

    def is_prompting(self) -> bool:
        """True while any Random batch is still writing prompts."""
        return any(b.prompting for b in self._batches.values())

    def on_event(self, cb: EventCb) -> None:
        self._on_event.append(cb)

    def _emit(self, channel: str, event: str, data: Dict[str, Any]) -> None:
        for cb in self._on_event:
            try:
                cb(channel, event, data)
            except Exception:
                logger.warning("t2i on_event callback failed", exc_info=True)

    def _next_output_number(self) -> int:
        """Epoch seconds, bumped past the previous value so numbers are
        strictly increasing within this process. (Across a restart the
        collector's no-clobber tail is the backstop.)"""
        number = max(int(time.time()), self._last_output_number + 1)
        self._last_output_number = number
        return number

    # ---- caption resolution and prompt writing (review-only) --------------

    async def _resolve(
        self, profile: T2iModelProfile, caption: str, seed: int, cfg: Dict[str, Any]
    ) -> ResolvedCaption:
        identity = effective_identity(profile, cfg["identity"])
        library, _ = await asyncio.to_thread(self.library.get)
        return resolve_caption(caption, seed, identity, library)

    async def resolve(self, *, caption: str, seed: int, model: str) -> ResolvedCaption:
        """Expand a caption's tokens for ``seed`` in ``model``'s identity
        style. Pure of the VLM; an empty caption is allowed (the dialog
        resolves as the user types)."""
        profile = _profile(model)
        _check_seed(seed)
        return await self._resolve(profile, caption, seed, self._get_config())

    async def caption_tokens(self) -> Dict[str, List[Dict[str, str]]]:
        """The tokens a caption may use, for the caption box's completion:
        the character names (with their gender), the owner-bound
        characteristic slots and the plain wildcard lists, each as
        ``{token, kind, note}`` with ``token`` spelled as it is typed."""
        library, _ = await asyncio.to_thread(self.library.get)
        cfg = library.config
        characters = [
            {"token": f"__{n}__", "kind": "character", "note": cfg.noun_female}
            for n in cfg.female_names
        ] + [
            {"token": f"__{n}__", "kind": "character", "note": cfg.noun_male}
            for n in cfg.male_names
        ]
        slots = [
            {"token": f"__{s.upper()}__", "kind": "slot", "note": "the owner's"}
            for s in cfg.token_slots
        ]
        taken = set(cfg.token_slots)
        wildcard_names = sorted({key.split(".", 1)[0] for key in library.lists} - taken)
        wildcards = [
            {"token": f"__{w.upper()}__", "kind": "wildcard", "note": "random pick"}
            for w in wildcard_names
        ]
        return {"tokens": characters + slots + wildcards}

    async def _usable_model(self, vlm: Any) -> Tuple[Optional[str], str]:
        """The model to ask and, when there is none, the warning to show:
        the picker found no loadable model (``WARN_VLM_UNAVAILABLE``), or
        the prompt-writer model it found is not installed (says which, and
        to download it in Models)."""
        try:
            model_id = pick_vlm_model(vlm, role="writer")
        except VlmSelectError:
            return None, WARN_VLM_UNAVAILABLE
        check = self.vlm_installed
        if check is not None and not await asyncio.to_thread(check, model_id):
            return None, f"{writer_missing_hint(model_id)} - used the resolved caption"
        return model_id, WARN_VLM_UNAVAILABLE

    async def caption_image(self, path: Path) -> Tuple[str, str]:
        """``(caption, writer_model)``: the prompt-writer VLM looks at the
        image at ``path`` and describes it (``IMAGE_CAPTION_SYSTEM``), for
        :meth:`generate_prompt` to rewrite like a typed caption. The Upscale
        dialog uses it for an image with no prompt, or one written for
        another model family.

        The caption is made plain text for the caption engine: no
        parentheses (ComfyUI weights), no ``{NAME}`` braces or ``__TOKEN__``
        markers, which ``resolve_caption`` would read as characters and
        wildcards. Raises ``T2iUnavailableError`` (503) when there is no
        writer to ask, ``T2iRequestError`` (400) for a file the VLM cannot
        read, and ``VlmError`` (502) when it fails or says nothing. The
        caption is never logged: it describes the user's image."""
        vlm = self.get_vlm()
        if vlm is None:
            raise T2iUnavailableError("The prompt writer is not running")
        if not vlm.is_image_path(path):
            raise T2iRequestError("Only an image can be captioned")
        if not await asyncio.to_thread(path.is_file):
            raise T2iRequestError("The image is missing")
        model_id, unavailable = await self._usable_model(vlm)
        if model_id is None:
            # The warning ends with what generate_prompt does instead; here
            # nothing is done instead.
            raise T2iUnavailableError(
                unavailable.split(" - used the resolved caption")[0]
            )
        try:
            with self._vlm_hold("Prompt writer"):
                await vlm.ensure_started(model_id)
                raw = await vlm.generate_text(
                    system_prompt=get_prompt_store().get("IMAGE_CAPTION_SYSTEM"),
                    user_prompt=CAPTION_USER_PROMPT,
                    image_path=path,
                    temperature=CAPTION_TEMPERATURE,
                    max_tokens=CAPTION_MAX_TOKENS,
                    timeout=_VLM_TIMEOUT_S,
                )
        except TimeoutError:
            raise
        except OSError as exc:
            raise VlmError(f"the VLM could not be used: {exc}") from exc
        caption = plain_caption(raw)
        if not caption:
            raise VlmError("the VLM returned an empty caption")
        return caption, model_id

    async def _adapter_lora(self, writer: str) -> Optional[Path]:
        """The GGUF to apply for ``writer``: None for the base writers; for
        ``adapter:<id>`` its file, when the registry says it is a servable
        T2I adapter and the writer's llama-server serves it. Raises
        ``WriterAdapterUnavailable`` otherwise (the route answers 409)."""
        adapter_id = parse_adapter_writer_id(writer)
        if adapter_id is None:
            return None
        if not await asyncio.to_thread(writer_id_allowed, writer, self.db, "t2i"):
            raise WriterAdapterUnavailable(writer, "not a ready text-to-image adapter")
        path = self.writer_adapter(adapter_id) if self.writer_adapter else None
        if path is None:
            raise WriterAdapterUnavailable(
                writer, "the prompt writer does not serve it"
            )
        return path

    async def _adapter_base(self, writer: str) -> Optional[str]:
        """The base model of adapter ``writer`` (None: not an adapter)."""
        adapter_id = parse_adapter_writer_id(writer)
        if adapter_id is None:
            return None
        row = await asyncio.to_thread(self.db.get_writer_adapter, adapter_id)
        return str(row["base_model"]) if row else None

    async def _category_names(self, category_ids: Sequence[int]) -> List[str]:
        """The current names of ``category_ids`` (unknown ids dropped)."""
        if not category_ids:
            return []
        wanted = {int(c) for c in category_ids}
        rows = await asyncio.to_thread(self.db.list_categories)
        return [str(r["name"]) for r in rows if int(r["id"]) in wanted]

    async def _adapter_categories(self, writer: str, names: List[str]) -> List[str]:
        """``names`` when ``writer`` is an ``all``-scope adapter (its user
        turn carries them as the CATEGORIES line it was trained with); []
        for any other writer."""
        adapter_id = parse_adapter_writer_id(writer)
        if adapter_id is None or not names:
            return []
        row = await asyncio.to_thread(self.db.get_writer_adapter, adapter_id)
        if row is None or str(row.get("scope", "")).strip().lower() != "all":
            return []
        return list(names)

    @staticmethod
    def _for_adapter(
        composed: ComposedPrompts, categories: List[str]
    ) -> ComposedPrompts:
        """``composed`` with an adapter's CATEGORIES line (none: unchanged)."""
        if not categories:
            return composed
        return composed._replace(user=add_categories_line(composed.user, categories))

    async def _supplied_lineage(
        self, batch: _Batch, step: _Step
    ) -> Tuple[Optional[str], Optional[str]]:
        """``(resolved caption, direction)`` rebuilt for a supplied drafted
        step whose entry carried no lineage (an older client): the caption
        re-resolved and re-directed for the step's prompt seed -- right only
        when the drafts were written for that seed, hence the fallback.
        Lineage only: nothing here changes what renders, and a failure is
        just a missing value. No caption: neither."""
        req = batch.req
        if req.prompts is None or not isinstance(req.caption, str):
            return None, None
        if not req.caption.strip():
            return None, None
        if batch.supplied_lineage is None:
            warnings: List[str] = []
            resolved: Optional[str] = None
            direction: Optional[str] = None
            try:
                library, _ = await asyncio.to_thread(self.library.get)
                resolved = resolve_caption(
                    req.caption, step.prompt_seed, batch.identity, library
                ).text
                if batch.directions and self.directions is not None:
                    row = await self._find_row(req.caption, warnings)
                    found = await self._direction(
                        row,
                        step.prompt_seed,
                        batch.content_mode,
                        batch.direction_settings,
                        batch.directions,
                        warnings,
                    )
                    direction = found.text if found else None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # The type only: a message could quote the caption.
                logger.warning(
                    "t2i batch %s: no caption lineage (%s)",
                    batch.id,
                    type(exc).__name__,
                )
            batch.supplied_lineage = (resolved, direction)
        return batch.supplied_lineage

    async def _vlm_prompt(
        self,
        vlm: Any,
        model_id: str,
        profile: T2iModelProfile,
        system_prompt: str,
        user_prompt: str,
        lora_path: Optional[Path] = None,
    ) -> Tuple[str, Optional[str]]:
        """One VLM round trip: start the model, ask, split off the negative.
        ``lora_path``: the adapter to apply (the base model when None; the
        request then carries no ``lora`` field at all).
        Raises VlmError, TimeoutError or RuntimeError; an OSError (the spawn
        of a missing or non-executable llama-server, a dropped connection)
        becomes a VlmError so callers handle it like any other VLM failure."""
        extra: Dict[str, Any] = {}
        if lora_path is not None:
            extra["lora_path"] = lora_path
        try:
            with self._vlm_hold("Prompt writer"):
                await vlm.ensure_started(model_id)
                raw = await vlm.generate_text(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=_VLM_TEMPERATURE,
                    max_tokens=profile.max_tokens,
                    timeout=_VLM_TIMEOUT_S,
                    **extra,
                )
        except TimeoutError:
            raise  # a TimeoutError is an OSError: callers already know it
        except OSError as exc:
            raise VlmError(f"the VLM could not be used: {exc}") from exc
        prompt, negative = parse_t2i_output(profile, raw)
        if not prompt.strip():
            raise VlmError("the VLM returned an empty prompt")
        return prompt, negative

    def _write_structured_log(self, entry: str) -> None:
        """Append one entry to logs/structured_prompts.log (the opt-in
        t2i.structured_json_log). It holds captions and prompts, so it is a
        file of its own and never reaches server.log; a failed write is
        logged by its type and never fails the prompt."""
        try:
            directory = self.structured_log_dir or get_data_dir().parent / "logs"
            directory.mkdir(parents=True, exist_ok=True)
            get_file_logger(directory / STRUCTURED_LOG_NAME).info(entry)
        except Exception as exc:
            logger.warning("structured JSON log not written (%s)", type(exc).__name__)

    async def _marked(
        self, profile: T2iModelProfile, caption: str, seed: int, writer: str
    ) -> Optional[MarkedCaption]:
        """The marked caption when ``caption`` is written structured: the
        profile asks for it, the writer is a base writer (an adapter was
        trained on prose) and the caption names 2-4 characters. Else None."""
        if not profile.structured or writer not in REQUEST_WRITERS:
            return None
        library, _ = await asyncio.to_thread(self.library.get)
        marked = mark_caption(caption, seed, library)
        return marked if t2i_structured.applies(profile, marked) else None

    async def _structured_prompt(
        self,
        vlm: Any,
        model_id: str,
        profile: T2iModelProfile,
        marked: MarkedCaption,
        content_mode: str,
        direction: Optional[str],
        angle: Optional[str],
    ) -> Tuple[str, Optional[str], List[str]]:
        """``(prompt, negative, warnings)`` from the structured writer: the
        grammar-constrained JSON, asked once more with :func:`check`'s list
        when it found problems (the reply with fewer problems wins), then
        rendered by code. Raises StructuredError for a reply that cannot be
        used, and what :meth:`_vlm_prompt`'s call raises."""
        system, user = t2i_structured.compose(marked, content_mode, direction, angle)
        grammar = t2i_structured.grammar(marked.cast)

        async def ask(turn: str) -> str:
            try:
                with self._vlm_hold("Prompt writer"):
                    await vlm.ensure_started(model_id)
                    reply: str = await vlm.generate_text(
                        system_prompt=system,
                        user_prompt=turn,
                        temperature=_VLM_TEMPERATURE,
                        max_tokens=t2i_structured.MAX_TOKENS,
                        timeout=_VLM_TIMEOUT_S,
                        grammar=grammar,
                    )
            except TimeoutError:
                raise
            except OSError as exc:
                raise VlmError(f"the VLM could not be used: {exc}") from exc
            return reply

        raw = await ask(user)
        data = t2i_structured.parse(raw, marked.cast)
        problems = t2i_structured.check(data, marked.cast, marked.text)
        first: Optional[Dict[str, Any]] = None
        first_problems = list(problems)
        if problems:
            first = data
            again = await ask(t2i_structured.retry_user(user, raw, problems))
            try:
                second = t2i_structured.parse(again, marked.cast)
            except StructuredError:
                second = None
            if second is not None:
                left = t2i_structured.check(second, marked.cast, marked.text)
                if len(left) <= len(problems):
                    data, problems = second, left
        prompt, negative = t2i_structured.render(data, marked.cast, profile)
        if self._get_config().get("structured_json_log") is True:
            entry = t2i_structured.log_entry(
                marked.source,
                model_id,
                data,
                problems,
                first=first,
                first_problems=first_problems,
            )
            await asyncio.to_thread(self._write_structured_log, entry)
        leftover = t2i_structured.leftover_warning(
            data, marked.cast, marked.text, problems
        )
        notes = [leftover] if leftover else []
        return prompt, negative, notes

    async def _find_row(
        self, caption: str, warnings: List[str]
    ) -> Optional[CaptionRow]:
        """The CSV row with exactly this caption; a failing lookup is a warning."""
        try:
            return await asyncio.to_thread(self.captions.find, caption)
        except Exception as exc:  # never fail a prompt over a direction
            logger.warning("t2i direction lookup failed: %s", exc)
            warnings.append(
                f"caption direction skipped: lookup failed ({self._reason(exc)})"
            )
            return None

    async def _direction(
        self,
        row: Optional[CaptionRow],
        seed: int,
        content_mode: str,
        settings: DirectionSettings,
        enabled: bool,
        warnings: List[str],
    ) -> Optional[Direction]:
        """The direction for this caption, or None. Warnings go to ``warnings``."""
        if not enabled or self.directions is None or row is None:
            return None
        snippets, list_warnings = await asyncio.to_thread(self.directions.get)
        direction = build_direction(row, seed, content_mode, settings, snippets)
        if direction is None:
            return None
        # A rejected or unreadable snippet line shows where its absence would.
        warnings.extend(w for w in list_warnings if w not in warnings)
        warnings.extend(direction.warnings)
        if not direction.text:
            return None
        logger.info("t2i direction for row %d: %s", row.id, ", ".join(direction.parts))
        return direction

    @staticmethod
    def _angle(variant: int) -> Optional[str]:
        """Variant 0 has no angle; variant k leads with angle k-1 of
        ``T2I_VARIANT_ANGLES`` (hot-reloaded; a shorter list wraps round, an
        empty one means no angles)."""
        if variant <= 0:
            return None
        angles = variant_angles(get_prompt_store())
        if not angles:
            return None
        return angles[(variant - 1) % len(angles)]

    async def _examples_for(
        self, writer: str, resolved_text: str, model: str
    ) -> Tuple[List[str], Optional[str]]:
        """Taste examples for one caption, or ``([], warning)``. Only the
        ``base+taste`` writer asks; anything going wrong degrades to the
        unguided writer, never fails the write."""
        if writer != WRITER_BASE_TASTE:
            return [], None
        fetch = self.taste_examples
        if fetch is None:
            return [], WARN_TASTE_UNCONFIGURED
        try:
            examples, warning = await fetch(resolved_text, model)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the service never raises; belt and braces
            logger.warning("t2i taste examples failed: %s", type(exc).__name__)
            return [], WARN_TASTE_PREFIX + "internal error"
        return list(examples), warning

    @staticmethod
    def _guided_writer(composed: ComposedPrompts) -> str:
        return WRITER_BASE_TASTE if composed.examples_used else WRITER_BASE

    async def generate_prompt(
        self,
        *,
        caption: str,
        seed: int,
        model: str,
        directions: Optional[bool] = None,
        variants: int = 1,
        writer: str = WRITER_BASE,
        category_ids: Sequence[int] = (),
    ) -> PromptResult:
        """Resolve ``caption`` and have the VLM write ``model``'s prompt for
        it, once per variant (variant k > 0 with its angle). Writes nothing.
        An adapter writes every variant without an angle (it was trained
        without one; its variants differ by sampling), and an ``all``-scope
        adapter gets a ``CATEGORIES`` line naming ``category_ids`` -- the
        user turn it was trained on.
        ``writer = base+taste`` adds the owner's ✓ prompts as examples
        (fetched once for all variants); when none can be had the drafts are
        ``base`` and a warning says why. ``writer = adapter:<id>`` writes
        with that adapter applied, without examples (409 when it cannot be
        served).

        No VLM, or none loadable on this hardware, is not an error: the
        resolved caption is the prompt (see ``fallback_prompt``) and a
        warning says so. A VLM that is there but fails (VlmError, timeout)
        propagates -- the user retries; only a running batch retries once by
        itself and then falls back, so an unattended run never dies on one
        bad call."""
        profile = _profile(model)
        _check_seed(seed)
        variants = _check_count(variants, "Variants", MAX_VARIANTS)
        writer = _check_writer(writer)
        if not isinstance(caption, str) or not caption.strip():
            raise T2iRequestError("Caption is empty")
        lora_path = await self._adapter_lora(writer)
        category_names = await self._category_names(category_ids)
        cfg = self._get_config()
        resolved = await self._resolve(profile, caption, seed, cfg)
        warnings = list(resolved.warnings)
        marked = (
            await self._marked(profile, caption, seed, writer)
            if lora_path is None
            else None
        )

        enabled = (
            cfg["directions"]["enabled"] if directions is None else bool(directions)
        )
        row = (
            await self._find_row(caption, warnings)
            if enabled and self.directions is not None
            else None
        )
        direction = await self._direction(
            row,
            seed,
            cfg["content_mode"],
            DirectionSettings.from_config(cfg["directions"]),
            enabled,
            warnings,
        )
        text = direction.text if direction else None
        parts = list(direction.parts) if direction else []

        vlm = self.get_vlm()
        model_id, unavailable = (
            await self._usable_model(vlm)
            if vlm is not None
            else (None, WARN_VLM_UNAVAILABLE)
        )
        drafts: List[PromptDraft] = []
        if vlm is None or model_id is None:
            prompt, negative = fallback_prompt(profile, resolved.text, text)
            warnings.append(unavailable)
            drafts = [
                PromptDraft(prompt, negative, WRITER_FALLBACK, k, None)
                for k in range(variants)
            ]
        else:
            adapter_base = await self._adapter_base(writer)
            if adapter_base is not None and adapter_base != model_id:
                raise WriterAdapterUnavailable(
                    writer, f"it is built on {adapter_base}, the writer runs {model_id}"
                )
            adapter_categories = await self._adapter_categories(writer, category_names)
            examples: List[str] = []
            taste_warning: Optional[str] = None
            if marked is None:
                examples, taste_warning = await self._examples_for(
                    writer, resolved.text, profile.id
                )
            elif writer == WRITER_BASE_TASTE:
                taste_warning = WARN_STRUCTURED_NO_TASTE
            if taste_warning:
                warnings.append(taste_warning)
            # The variants are independent: write them concurrently, as many
            # at once as the writer's llama-server has slots.
            spec = VLM_REGISTRY.get(model_id)
            slots = asyncio.Semaphore(max(1, spec.parallel_slots if spec else 1))

            async def write(k: int) -> PromptDraft:
                angle = None if lora_path is not None else self._angle(k)
                if marked is not None:
                    try:
                        async with slots:
                            s_prompt, s_negative, notes = await self._structured_prompt(
                                vlm,
                                model_id,
                                profile,
                                marked,
                                cfg["content_mode"],
                                text,
                                angle,
                            )
                        warnings.extend(n for n in notes if n not in warnings)
                        return PromptDraft(
                            s_prompt, s_negative, WRITER_STRUCTURED, k, angle, model_id
                        )
                    except StructuredError as exc:
                        note = WARN_STRUCTURED_PROSE.format(reason=exc)
                        if note not in warnings:
                            warnings.append(note)
                composed = self._for_adapter(
                    compose_guided_t2i_prompts(
                        profile,
                        resolved.text,
                        cfg["content_mode"],
                        text,
                        angle,
                        examples,
                    ),
                    adapter_categories,
                )
                async with slots:
                    prompt, negative = await self._vlm_prompt(
                        vlm,
                        model_id,
                        profile,
                        composed.system,
                        composed.user,
                        lora_path,
                    )
                return PromptDraft(
                    prompt,
                    negative,
                    writer if lora_path is not None else self._guided_writer(composed),
                    k,
                    angle,
                    model_id,
                )

            try:
                drafts = await _gather_or_cancel([write(k) for k in range(variants)])
            except AdapterLoadingError as exc:
                raise WriterAdapterUnavailable(
                    writer, str(exc), code=ADAPTER_LOADING
                ) from exc
            except AdapterNotLoadedError as exc:
                raise WriterAdapterUnavailable(writer, str(exc)) from exc
            if examples and not any(d.writer_id == WRITER_BASE_TASTE for d in drafts):
                warnings.append(WARN_TASTE_NO_PREAMBLE)
        first = drafts[0]
        return PromptResult(
            first.prompt,
            first.negative,
            resolved.text,
            warnings,
            text,
            parts,
            drafts,
            category_names,
        )

    # ---- batch planning ----------------------------------------------------

    async def _placement(self, cfg: Dict[str, Any]) -> Tuple[str, str]:
        """``(root, prefix)`` for this run, validated once upfront.

        A blank ``output_root`` means ``<comfy.output_root>/t2i``, created
        on demand. A configured one must already be a directory: a typo must
        not silently grow a new tree.
        """
        configured = str(cfg["output_root"]).strip()
        prefix = str(cfg["output_prefix"])
        library_root = self._get_library_root() if configured else None
        root = t2i_output_root(configured, self.output_root, library_root)
        if configured:
            if not await asyncio.to_thread(root.is_dir):
                raise T2iRequestError(
                    f"Image output directory does not exist: {root} -- fix it "
                    "in the Text to Image configuration"
                )
        else:
            try:
                await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
            except OSError as exc:
                raise T2iRequestError(
                    f"Cannot create the default image output directory {root}: {exc}"
                ) from exc
        try:
            # A dry run: the same call renders every image's path later.
            resolve_output_target(str(root), prefix, datetime.now(), 0)
        except I2vOutputError as exc:
            raise T2iRequestError(str(exc)) from exc
        return str(root), prefix

    async def _plan_batch(self, req: BatchRequest, cfg: Dict[str, Any]) -> _Batch:
        """Validate ``req`` against everything that can be checked without
        rendering and build the batch. Raises before any state exists; the
        only side effects are the default output folder and the caption
        picker."""
        if req.mode not in T2I_MODES:
            raise T2iRequestError(
                f"Unknown mode {req.mode!r}; use one of {', '.join(T2I_MODES)}"
            )
        profile = _profile(req.model)
        if req.seed_policy not in SEED_POLICIES:
            raise T2iRequestError(
                f"Unknown seed policy {req.seed_policy!r}; use one of "
                f"{', '.join(SEED_POLICIES)}"
            )
        seed = _check_seed(req.seed)
        try:
            # Any ratio will do: this only proves the budget is usable, so a
            # Random batch cannot fail on it mid-run.
            t2i_dims("1:1", req.megapixels, profile.dim_multiple)
        except T2iFormError as exc:
            raise T2iRequestError(str(exc)) from exc
        batch_size = _check_count(req.batch_size, "Batch size", cfg["max_batch_size"])
        per_step = _check_count(
            req.count_per_batch, "Count per batch", cfg["max_count_per_batch"]
        )
        if req.mode == "manual" and batch_size != 1:
            raise T2iRequestError(
                f"A Manual batch has a batch size of 1 (got {batch_size}); "
                "use Count per Batch for more images"
            )
        if req.seed_policy == "fixed" and per_step != 1:
            raise T2iRequestError(
                "A Fixed seed would render the same image "
                f"{per_step} times per step: count per batch must be 1 "
                "(pick Increment, Decrement or Randomize for more)"
            )
        variants = _check_count(req.variants, "Variants", MAX_VARIANTS)
        writer = _check_writer(req.writer)
        prompts = await asyncio.to_thread(_check_prompts, req, variants, self.db)
        # Only a batch that writes prompts needs its adapter served; Manual
        # renders the prompts it was given (their lineage is checked above).
        lora_path = await self._adapter_lora(writer) if req.mode == "random" else None
        adapter_base = await self._adapter_base(writer) if lora_path else None
        category_names = await self._category_names(req.category_ids)
        adapter_categories = (
            await self._adapter_categories(writer, category_names) if lora_path else []
        )

        if isinstance(req.preset_id, bool) or not isinstance(req.preset_id, int):
            raise T2iRequestError("preset_id must be a whole number")
        preset = await asyncio.to_thread(self.db.get_workflow_preset, req.preset_id)
        if preset is None:
            raise T2iRequestError(f"Preset {req.preset_id} does not exist")
        if preset.get("kind") != "t2i":
            raise T2iRequestError(
                f"Preset '{preset.get('name')}' is kind {preset.get('kind')!r}, "
                "not a text-to-image (t2i) workflow"
            )
        # BindingError propagates: the route answers 400 with its message.
        bindings = resolve_bindings(json.loads(preset["workflow_json"]), "t2i")
        loras = normalize_loras(req.loras)  # T2iFormError propagates the same way
        if loras and bindings.lora_stack is None:
            raise T2iRequestError(
                "This preset has no MS_LORA_STACK node; clear the lora "
                "list or register a workflow that has one"
            )

        picker: Optional[CaptionPicker] = None
        supplied = _supplies_first_step(req)
        if req.mode == "manual":
            if prompts is None and (
                not isinstance(req.prompt, str) or not req.prompt.strip()
            ):
                raise T2iRequestError("Prompt is empty")
            _check_aspect(req.aspect_ratio)
        else:
            if supplied or _names_first_caption(req):
                _check_aspect(req.aspect_ratio)  # no CSV row to take one from
            if not await asyncio.to_thread(self.captions.available):
                reason = await asyncio.to_thread(self.captions.error)
                raise T2iRequestError(
                    f"caption CSV unavailable: {reason or 'unknown error'}"
                )
            # CaptionFilterError propagates (a bad filter, or no match).
            picker = await asyncio.to_thread(
                self.captions.picker, req.filter, random.Random()
            )

        root, prefix = await self._placement(cfg)

        # One seed list per caption; each caption expands to its variant
        # steps, which all render that same list (images differ by prompt).
        # A supplied caption has one step per supplied prompt: one typed
        # prompt renders once, whatever ``variants`` says.
        captions = 1 if req.mode == "manual" else batch_size
        first_supplied = req.mode == "manual" or supplied
        first_variants = len(prompts) if prompts is not None else 1
        warnings: List[str] = []
        if first_supplied and prompts is None and variants > 1:
            warnings.append(WARN_TYPED_PROMPT_ONCE)

        def variants_for(caption: int) -> int:
            return first_variants if caption == 0 and first_supplied else variants

        requested = captions * per_step
        planned = plan_seeds(req.seed_policy, seed, requested, random.Random())
        caption_seeds = [
            planned[start : start + per_step]
            for start in range(0, len(planned), per_step)
        ]
        plan: List[Tuple[int, int]] = []
        step_ends: List[int] = []
        seeds: List[int] = []
        for caption, own in enumerate(caption_seeds):
            for variant in range(variants_for(caption)):
                plan.append((caption, variant))
                seeds.extend(own)
                step_ends.append(len(seeds))
        if len(planned) < requested:
            wanted = sum(variants_for(c) * per_step for c in range(captions))
            warnings.append(
                f"seed range exhausted: {req.seed_policy} from {seed} allows only "
                f"{len(seeds)} image(s), so the run was shortened from "
                f"{wanted} to {len(seeds)}"
            )
        # The seed the dialog shows once the run is over: increment/decrement
        # step past the last image, fixed repeats its own, and random plans one
        # more draw so the seed box still moves on. None means "the range ran
        # out": no unused seed remains.
        following = next_seed(req.seed_policy, planned[-1], random.Random())
        # A negative the workflow has no node for is dropped, once, loudly:
        # the user typed one (Manual, or a Random first step) or the model
        # writes one (each step a Random batch draws).
        if prompts is not None:
            typed_negative = any(
                e["negative"] is not None and e["negative"].strip() for e in prompts
            )
        else:
            typed_negative = (
                isinstance(req.negative, str) and req.negative.strip() != ""
            )
        if req.mode == "manual":
            has_negative = typed_negative
        else:
            drawn_steps = batch_size - (1 if supplied else 0)
            has_negative = (drawn_steps > 0 and profile.has_negative) or (
                supplied and typed_negative
            )
        if has_negative and bindings.negative is None:
            warnings.append(WARN_NEGATIVE_IGNORED)

        return _Batch(
            id=uuid.uuid4().hex,
            req=dataclasses.replace(
                req, loras=loras, variants=variants, writer=writer, prompts=prompts
            ),
            profile=profile,
            bindings=bindings,
            loras=loras,
            seeds=seeds,
            caption_seeds=caption_seeds,
            plan=plan,
            step_ends=step_ends,
            variant_groups=[uuid.uuid4().hex for _ in caption_seeds],
            total_steps=len(plan),
            next_seed=following,
            root=root,
            prefix=prefix,
            content_mode=cfg["content_mode"],
            identity=effective_identity(profile, cfg["identity"]),
            directions=(
                cfg["directions"]["enabled"]
                if req.directions is None
                else bool(req.directions)
            ),
            direction_settings=DirectionSettings.from_config(cfg["directions"]),
            window=asyncio.Semaphore(cfg["window"]),
            picker=picker,
            warnings=warnings,
            started_at=datetime.now(timezone.utc).isoformat(),
            phase="prompting" if req.mode == "random" else "rendering",
            prompting=req.mode == "random",
            lora_path=lora_path,
            adapter_base=adapter_base,
            adapter_categories=adapter_categories,
            category_names=category_names,
        )

    async def start_batch(self, req: BatchRequest) -> BatchStarted:
        """Validate and plan a batch, register it and announce it.

        Every static problem raises before anything is created (a bad
        request leaves no batch and emits no event). A Random batch is
        refused while another one is active; Manual batches are unlimited.
        """
        if req.scorecard_id is not None and req.scorecard_brief is None:
            raise T2iRequestError("A scorecard batch needs its scorecard_brief")
        cfg = self._get_config()
        batch = await self._plan_batch(req, cfg)
        if batch.mode == "random" and not any(
            other.mode == "random" for other in self._batches.values()
        ):
            await self._prepare_adapter(batch)
        if batch.req.scorecard_id is not None:
            # Before registration and before any job exists: an ingest after
            # a restart (no snapshot) still finds the batch's scorecard.
            assert batch.req.scorecard_brief is not None  # checked above
            await asyncio.to_thread(
                self.db.add_scorecard_batch,
                batch.id,
                batch.req.scorecard_id,
                int(batch.req.scorecard_brief),
            )
        # No await between this check and the registration below, so two
        # concurrent Random requests cannot both pass it.
        if batch.mode == "random":
            for other in self._batches.values():
                if other.mode == "random":
                    raise T2iConflictError(
                        f"random_batch_active: Random batch {other.id} is still "
                        "running; wait for it to finish or cancel it"
                    )
        self._batches[batch.id] = batch
        self._emit(
            "t2i",
            "batch_started",
            self._with_scorecard(
                batch,
                {
                    "batch_id": batch.id,
                    "mode": batch.mode,
                    "total_steps": batch.total_steps,
                    "total_images": batch.total_images,
                },
            ),
        )
        self._emit_progress(batch)
        batch.task = asyncio.create_task(
            self._run(batch), name=f"t2i-batch-{batch.id[:8]}"
        )
        return BatchStarted(
            batch_id=batch.id,
            total_images=batch.total_images,
            warnings=list(batch.warnings),
        )

    async def _prepare_adapter(self, batch: _Batch) -> None:
        """Load a Random batch's adapter before the batch exists: one
        registered since the writer spawned restarts it once the writer is
        idle -- before the batch takes its own hold. Still busy (or gone):
        the batch is refused with 409 ``adapter_loading`` /
        ``adapter_unavailable``; nothing has rendered, the user retries."""
        if batch.lora_path is None:
            return
        vlm = self.get_vlm()
        prepare = getattr(vlm, "prepare_lora", None)
        if not callable(prepare):
            return
        writer = batch.req.writer
        try:
            await prepare(batch.lora_path, wait_s=_ADAPTER_PREPARE_WAIT_S)
        except AdapterLoadingError as exc:
            raise WriterAdapterUnavailable(
                writer, str(exc), code=ADAPTER_LOADING
            ) from exc
        except AdapterNotLoadedError as exc:
            raise WriterAdapterUnavailable(writer, str(exc)) from exc
        except (VlmError, OSError) as exc:
            # Any other VLM trouble is the steps' to retry and fall back.
            logger.warning("t2i batch: adapter not prepared: %s", exc)

    # ---- batch state as data ----------------------------------------------

    def _emit_progress(self, batch: _Batch) -> None:
        if batch.finished is not None:
            return  # the terminal frame has the final counters
        data: Dict[str, Any] = {
            "batch_id": batch.id,
            "phase": batch.phase,
            "images_done": batch.images_done,
            "images_failed": batch.images_failed,
            "images_total": batch.total_images,
            "seed": batch.current_seed,
            "next_seed": batch.next_seed,
        }
        if batch.last_error is not None:
            data["last_error"] = batch.last_error
        self._emit("t2i", "batch_progress", data)

    def active_batches(self) -> List[Dict[str, Any]]:
        """Every registered batch, oldest first, as JSON-ready rows."""
        return [
            self._with_scorecard(
                b,
                {
                    "batch_id": b.id,
                    "mode": b.mode,
                    "state": b.phase,
                    "total_steps": b.total_steps,
                    "step": self._public_step(b, b.step),
                    "images_total": b.total_images,
                    "images_done": b.images_done,
                    "images_failed": b.images_failed,
                    "seed": b.current_seed,
                    "next_seed": b.next_seed,
                    "started_at": b.started_at,
                },
            )
            for b in self._batches.values()
        ]

    @staticmethod
    def _with_scorecard(batch: _Batch, data: Dict[str, Any]) -> Dict[str, Any]:
        """``data`` plus ``scorecard_id`` for a scorecard batch (only then:
        an ordinary batch's frames keep their documented shape). The
        training window owns such a batch; the T2I dialog never adopts or
        cancels it."""
        if batch.req.scorecard_id is not None:
            data["scorecard_id"] = batch.req.scorecard_id
        return data

    # ---- the run: prompts, then jobs ------------------------------------------

    @staticmethod
    def _reason(exc: BaseException) -> str:
        """One short line about ``exc``, for a warning."""
        return " ".join(str(exc).split())[:160] or type(exc).__name__

    async def _write_prompt(
        self,
        batch: _Batch,
        resolved_text: str,
        direction: Optional[str] = None,
        angle: Optional[str] = None,
        examples: Tuple[str, ...] = (),
        marked: Optional[MarkedCaption] = None,
    ) -> Tuple[str, Optional[str], List[str], str, Optional[str]]:
        """``(prompt, negative, warnings, writer_id, writer_model)`` for one
        step of a running batch (``writer_model``: the VLM model asked, None
        for a fallback).

        An unattended run never dies on one bad VLM call: a call that fails
        is tried once more (starting the model again first), then the
        resolved caption is used and a warning says so. Cancellation is
        never swallowed, and neither is anything that is not a VLM failure.
        The writer is ``base+taste`` only when the examples actually went
        into the prompt (a hot reload can drop the preamble they need).
        A ``marked`` caption is written structured first; when that cannot
        be used (a bad reply, or a VLM failure) the step is written as prose
        as usual, with a warning.
        """
        profile = batch.profile

        def fall_back(
            warning: str,
        ) -> Tuple[str, Optional[str], List[str], str, Optional[str]]:
            prompt, negative = fallback_prompt(profile, resolved_text, direction)
            return prompt, negative, [warning], WRITER_FALLBACK, None

        vlm = self.get_vlm()
        if vlm is None:
            return fall_back(WARN_VLM_UNAVAILABLE)
        model_id, unavailable = await self._usable_model(vlm)
        if model_id is None:
            return fall_back(unavailable)
        lora_path = batch.lora_path
        if lora_path is not None:
            adapter_base = batch.adapter_base
            if adapter_base != model_id:
                return fall_back(
                    f"writer {batch.req.writer} is built on {adapter_base}, the "
                    f"writer runs {model_id} - used the resolved caption"
                )
        prose_notes: List[str] = []
        if marked is not None and lora_path is None:
            try:
                s_prompt, s_negative, s_notes = await self._structured_prompt(
                    vlm,
                    model_id,
                    profile,
                    marked,
                    batch.content_mode,
                    direction,
                    angle,
                )
                return s_prompt, s_negative, s_notes, WRITER_STRUCTURED, model_id
            except asyncio.CancelledError:
                raise
            except (StructuredError, VlmError, TimeoutError, RuntimeError) as exc:
                # The type only: a VLM error's text could quote the reply.
                logger.warning(
                    "t2i batch %s: structured prompt failed (%s); writing prose",
                    batch.id,
                    type(exc).__name__,
                )
                reason = (
                    str(exc) if isinstance(exc, StructuredError) else self._reason(exc)
                )
                prose_notes.append(WARN_STRUCTURED_PROSE.format(reason=reason))
        composed = self._for_adapter(
            compose_guided_t2i_prompts(
                profile, resolved_text, batch.content_mode, direction, angle, examples
            ),
            batch.adapter_categories,
        )
        notes = prose_notes + (
            [WARN_TASTE_NO_PREAMBLE] if examples and not composed.examples_used else []
        )
        failure: BaseException = VlmError("no attempt was made")
        for attempt in (1, 2):
            try:
                prompt, negative = await self._vlm_prompt(
                    vlm, model_id, profile, composed.system, composed.user, lora_path
                )
                return (
                    prompt,
                    negative,
                    notes,
                    (
                        batch.req.writer
                        if lora_path is not None
                        else self._guided_writer(composed)
                    ),
                    model_id,
                )
            except asyncio.CancelledError:
                raise
            except AdapterNotLoadedError as exc:
                # Retrying cannot load it (and would wait again): fall back.
                return fall_back(
                    f"writer {batch.req.writer} unavailable "
                    f"({self._reason(exc)}) - used the resolved caption"
                )
            except (VlmError, TimeoutError, RuntimeError) as exc:
                failure = exc
                logger.warning(
                    "t2i batch %s: VLM attempt %d failed: %s", batch.id, attempt, exc
                )
        return fall_back(
            f"VLM failed ({self._reason(failure)}) - used the resolved caption"
        )

    def _supplied_step(self, batch: _Batch, index: int, variant: int = 0) -> _Step:
        """A step the request itself carries -- a Manual batch's, or a
        Random batch's first caption's: its prompt, ratio, caption and
        negative exactly as given (one per variant from ``prompts``, else the
        single typed ``prompt``). Nothing is drawn and the model is not
        asked; a typed prompt is the ``manual`` writer with no draft."""
        req = batch.req
        aspect = str(req.aspect_ratio)
        width, height = t2i_dims(aspect, req.megapixels, batch.profile.dim_multiple)
        caption, _ = batch.plan[index]
        if req.prompts is not None:
            entry = req.prompts[variant]
            prompt, raw_negative = str(entry["prompt"]), entry["negative"]
            draft, writer_id = entry["draft"], entry["writer_id"]
            writer_model = entry.get("writer_model")
        else:
            prompt, raw_negative = str(req.prompt), req.negative
            draft, writer_id, writer_model = None, WRITER_MANUAL, None
        blank = not isinstance(raw_negative, str) or not raw_negative.strip()
        lineage = entry.get("lineage") if req.prompts is not None else None
        step = _Step(
            index=index,
            caption=req.caption or "",
            aspect_ratio=aspect,
            seeds=batch.step_seeds(index),
            prompt=prompt,
            negative=None if blank else raw_negative,
            warnings=[],
            width=width,
            height=height,
            writer_id=writer_id,
            writer_model=writer_model,
            variant_group=batch.variant_groups[caption],
            variant_index=variant,
            variants=batch.variants_of(caption),
            draft=draft,
            form_negative=raw_negative,
        )
        if lineage is not None and draft is not None:
            # Exactly what Generate Prompt (or the step it was handed back
            # from, or the tile's row) recorded for these drafts.
            step.resolved_caption = lineage["resolved_caption"]
            step.lineage_direction = lineage["direction"]
            step.categories = lineage["categories"]
        return step

    async def _caption_context(self, batch: _Batch, index: int) -> _CaptionContext:
        """Draw (or take the named) caption for the caption of step
        ``index`` and work out everything its variants share."""
        caption_index, _ = batch.plan[index]
        warnings: List[str] = []
        row: Optional[CaptionRow] = None
        if caption_index == 0 and _names_first_caption(batch.req):
            # The caption the user named: nothing is drawn for this step. Its
            # ratio was checked when the batch was planned.
            caption, aspect = str(batch.req.caption), str(batch.req.aspect_ratio)
            if batch.directions and self.directions is not None:
                row = await self._find_row(caption, warnings)
        else:
            if batch.picker is None:
                raise RuntimeError("a Random batch has no caption picker")
            row = await asyncio.to_thread(batch.picker.next)
            caption, aspect = row.caption, row.aspect_ratio
        seeds = batch.step_seeds(index)
        megapixels = batch.req.megapixels
        multiple = batch.profile.dim_multiple
        try:
            width, height = t2i_dims(aspect, megapixels, multiple)
        except T2iFormError as exc:
            # One odd row must not end an unattended run.
            warnings.append(
                f"aspect ratio {aspect!r} of this caption is unusable ({exc}); "
                "used 1:1"
            )
            aspect = "1:1"
            width, height = t2i_dims(aspect, megapixels, multiple)
        library, _ = await asyncio.to_thread(self.library.get)
        resolved = resolve_caption(caption, seeds[0], batch.identity, library)
        warnings.extend(resolved.warnings)
        direction = await self._direction(
            row,
            seeds[0],
            batch.content_mode,
            batch.direction_settings,
            batch.directions,
            warnings,
        )
        marked = (
            await self._marked(batch.profile, caption, seeds[0], batch.req.writer)
            if batch.lora_path is None
            else None
        )
        examples: List[str] = []
        if marked is not None:
            if batch.req.writer == WRITER_BASE_TASTE:
                warnings.append(WARN_STRUCTURED_NO_TASTE)
        elif self.get_vlm() is not None:  # no VLM: nothing to guide
            examples, taste_warning = await self._examples_for(
                batch.req.writer, resolved.text, batch.profile.id
            )
            if taste_warning:
                warnings.append(taste_warning)
        return _CaptionContext(
            index=caption_index,
            caption=caption,
            aspect_ratio=aspect,
            width=width,
            height=height,
            seeds=seeds,
            resolved_text=resolved.text,
            direction=direction,
            examples=examples,
            warnings=warnings,
            marked=marked,
        )

    async def _random_step(
        self, batch: _Batch, context: _CaptionContext, index: int, variant: int
    ) -> _Step:
        """Write one variant of a caption: variant 0 plainly, variant k with
        its angle; every variant gets the caption's examples."""
        direction = context.direction
        prompt, negative, notes, writer_id, writer_model = await self._write_prompt(
            batch,
            context.resolved_text,
            direction.text if direction else None,
            # An adapter was trained without angles: its variants differ by
            # sampling alone.
            None if batch.lora_path is not None else self._angle(variant),
            tuple(context.examples),
            context.marked,
        )
        return _Step(
            index=index,
            caption=context.caption,
            aspect_ratio=context.aspect_ratio,
            seeds=list(context.seeds),
            prompt=prompt,
            negative=negative,
            warnings=list(context.warnings) + notes,
            width=context.width,
            height=context.height,
            direction=direction.text if direction else None,
            direction_parts=list(direction.parts) if direction else [],
            writer_id=writer_id,
            writer_model=writer_model,
            variant_group=batch.variant_groups[context.index],
            variant_index=variant,
            variants=batch.variants_of(context.index),
            # What the writer produced is the draft; nobody edits it here.
            draft=prompt,
            resolved_caption=context.resolved_text,
            categories=list(batch.category_names),
        )

    def _announce_step(self, batch: _Batch, step: _Step) -> None:
        """Keep a written step and, if it is the one being rendered, show it."""
        batch.steps.append(
            {
                "step": step.index + 1,
                "total_steps": batch.total_steps,
                "caption": step.caption,
                "aspect_ratio": step.aspect_ratio,
                "seed": step.prompt_seed,
                "prompt": step.prompt,
                "negative": step.negative,
                "warnings": list(step.warnings),
                "direction": step.direction,
                "direction_parts": list(step.direction_parts),
                "variant_index": step.variant_index,
                "variants": step.variants,
                # Which caption of how many (the dialog's "Batch k/N"), and
                # the step's lineage: the hand-back keeps it so the next
                # Generate records the writer's draft, not a typed prompt.
                "caption_index": batch.plan[step.index][0],
                "captions": len(batch.caption_seeds),
                "writer_id": step.writer_id,
                "writer_model": step.writer_model,
                "draft": step.draft,
                # What the drafts were written for, so a hand-back sends it
                # back with them (None for a typed prompt).
                "lineage": (
                    {
                        "resolved_caption": step.resolved_caption,
                        "direction": self._lineage_direction(step),
                        "categories": step.categories,
                    }
                    if step.draft is not None
                    else None
                ),
            }
        )
        self._show_step(batch)

    @staticmethod
    def _lineage_direction(step: _Step) -> Optional[str]:
        """The direction the step's prompt was written with."""
        if step.direction is not None:
            return step.direction
        return step.lineage_direction

    def _show_step(self, batch: _Batch) -> None:
        """Put the step being rendered on show (``batch_step``): its caption,
        prompt and ratio are what the dialog's boxes hold while its images
        render, and only the seed moves. A prompt written ahead of the render
        -- every one, with the VLM unloaded for the render; the next one,
        otherwise -- is kept and shown when its turn comes, never before."""
        index = batch.rendering_step
        if index == batch.shown or index >= len(batch.steps):
            return
        batch.shown = index
        batch.step = batch.steps[index]
        self._emit(
            "t2i",
            "batch_step",
            {"batch_id": batch.id, **(self._public_step(batch, batch.step) or {})},
        )

    @staticmethod
    def _public_step(
        batch: _Batch, step: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """A copy of ``step`` for the wire. A scorecard batch is judged
        blind: its frames and listing never carry the prompt or the writer."""
        if step is None:
            return None
        out = copy.deepcopy(step)
        return blind_step(out) if batch.req.scorecard_id is not None else out

    def _set_phase(self, batch: _Batch, phase: str) -> None:
        if batch.phase != phase and batch.finished is None:
            batch.phase = phase
            self._emit_progress(batch)

    async def _produce(self, batch: _Batch, queue: "asyncio.Queue[_Step]") -> None:
        """Write the prompts, one step at a time, and hand each to the
        consumer. A Manual batch has one step and never asks the VLM; neither
        does the first step of a Random batch whose request supplies it.

        While a Random batch writes, it holds the writer client
        (``VlmClient.hold``): background VLM work (the tag drain) does not
        evict the writer between two prompts, it waits for the batch."""
        vlm = self.get_vlm() if batch.mode == "random" else None
        hold = getattr(vlm, "hold", None)
        with hold() if callable(hold) else contextlib.nullcontext():
            await self._produce_steps(batch, queue)

    async def _produce_steps(
        self, batch: _Batch, queue: "asyncio.Queue[_Step]"
    ) -> None:
        try:
            context: Optional[_CaptionContext] = None
            for index, (caption, variant) in enumerate(batch.plan):
                if batch.mode == "manual" or (
                    caption == 0 and _supplies_first_step(batch.req)
                ):
                    step = self._supplied_step(batch, index, variant)
                    if step.draft is not None and step.resolved_caption is None:
                        # No lineage came with the entry: rebuild it.
                        resolved, direction = await self._supplied_lineage(batch, step)
                        step.resolved_caption = resolved
                        step.lineage_direction = direction
                    if step.draft is not None and step.categories is None:
                        step.categories = list(batch.category_names)
                else:
                    # A pause stops the writing between steps, never inside one.
                    await self.wait_unpaused()
                    if context is None or context.index != caption:
                        context = await self._caption_context(batch, index)
                    self._writing += 1
                    try:
                        step = await self._random_step(batch, context, index, variant)
                    finally:
                        self._writing -= 1
                self._announce_step(batch, step)
                await queue.put(step)
        finally:
            batch.prompting = False

    async def _unload_vlm(self, batch: Optional[_Batch]) -> None:
        """Free the GPU for ComfyUI: shut down each distinct VLM client
        that has a model loaded, once -- except the prompt writer while
        another Random batch is still writing prompts with it. Only called
        when unloading is on. Failing to unload never stops the run."""
        writer = self.get_vlm()
        clients: List[Any] = (
            list(self.get_all_vlms()) if self.get_all_vlms is not None else []
        )
        if writer is not None and not any(c is writer for c in clients):
            clients.insert(0, writer)
        writer_busy = self.prompting_elsewhere() or any(
            other is not batch and other.mode == "random" and other.prompting
            for other in self._batches.values()
        )
        for vlm in clients:
            if vlm is None or not vlm.model_id:
                continue
            if vlm is writer and writer_busy:
                continue
            try:
                await vlm.shutdown()
            except Exception as exc:
                logger.warning("could not unload the VLM before rendering: %s", exc)

    def _negative_for(self, batch: _Batch, step: _Step) -> Optional[str]:
        """The negative to send: only a workflow that binds MS_NEGATIVE can
        take one (the start warning already said so), and only a real one."""
        if batch.bindings.negative is None:
            return None
        if step.negative is None or not step.negative.strip():
            return None
        return step.negative

    def _register_job(self, batch: _Batch, job_id: int, step: _Step, seed: int) -> None:
        """Remember a submitted job: it owns a window slot until its terminal
        job_update, and the ingest will need what the dialog showed."""
        batch.pending.add(job_id)
        batch.unresolved.add(job_id)
        self._job_batch[job_id] = batch.id
        manual = batch.mode == "manual"
        self._job_meta[job_id] = {
            "mode": batch.mode,
            "filter": None if manual else copy.deepcopy(batch.req.filter),
            "model": batch.req.model,
            "caption": step.caption or None,
            "prompt_seed": step.prompt_seed,
            "aspect_ratio": step.aspect_ratio,
            "megapixels": batch.req.megapixels,
            "loras": [dict(entry) for entry in batch.loras],
            "prompt": step.prompt,
            "writer_id": step.writer_id,
            "writer_model": step.writer_model,
            "variant_group": step.variant_group,
            "variant_index": step.variant_index,
            "draft": step.draft,
            "resolved_caption": step.resolved_caption,
            "direction": self._lineage_direction(step),
            "categories": step.categories,
            # The Negative box as the dialog had it: Manual keeps what was
            # typed even if the workflow could not take it.
            "negative": step.form_negative if manual else step.negative,
            "category_ids": list(batch.req.category_ids),
            "scorecard_id": batch.req.scorecard_id,
        }
        while len(self._job_meta) > _JOB_META_LIMIT:
            self._job_meta.pop(next(iter(self._job_meta)))

    def _release_slot(self, batch: _Batch, job_id: int) -> None:
        if job_id in batch.pending:
            batch.pending.discard(job_id)
            batch.window.release()

    @staticmethod
    async def _landed(submit: "Optional[asyncio.Future[int]]") -> Optional[int]:
        """The job id of a submit that was in flight, once it has landed;
        None if it failed (or never started)."""
        if submit is None:
            return None
        try:
            return await submit
        except BaseException:
            return None

    async def _submit_registered(
        self,
        batch: _Batch,
        step: _Step,
        seed: int,
        params: GenerationParams,
        target: Any,
    ) -> int:
        """comfy.submit, then remember the job in the same step of the loop:
        ComfyClient may announce the job's end a loop iteration after submit
        returns, and by then the runner has to know the job."""
        job_id = int(
            await self.comfy.submit(
                batch.req.preset_id,
                params,
                output_dir=target.directory,
                output_name=target.stem,
                t2i_batch_id=batch.id,
            )
        )
        self._register_job(batch, job_id, step, seed)
        if batch.req.scorecard_id is not None:
            await self._record_scorecard_job(batch, job_id, step)
        return job_id

    async def _record_scorecard_job(
        self, batch: _Batch, job_id: int, step: _Step
    ) -> None:
        """Persist the job's writer lineage: after a restart the in-memory
        snapshot is gone, and an image without its writer can never pair."""
        assert batch.req.scorecard_id is not None
        assert batch.req.scorecard_brief is not None
        try:
            await asyncio.to_thread(
                self.db.add_scorecard_job,
                job_id,
                batch.id,
                batch.req.scorecard_id,
                int(batch.req.scorecard_brief),
                step.writer_id,
                step.writer_model,
                step.variant_index,
            )
        except Exception:
            logger.warning(
                "could not record scorecard job %s of batch %s",
                job_id,
                batch.id,
                exc_info=True,
            )

    async def _submit_one(self, batch: _Batch, step: _Step, seed: int) -> int:
        """Submit one image. Called holding a window slot: on success the
        slot belongs to the job (its terminal update frees it), on failure it
        is released here."""
        inflight: "Optional[asyncio.Future[int]]" = None
        try:
            params = GenerationParams(
                positive=step.prompt,
                seed=seed,
                width=step.width,
                height=step.height,
                batch_size=1,
                negative=self._negative_for(batch, step),
                loras=[dict(entry) for entry in batch.loras],
            )
            target = resolve_output_target(
                batch.root, batch.prefix, datetime.now(), self._next_output_number()
            )
            # Shielded: ComfyClient.submit writes the job row and only then
            # queues it, so a cancel landing in between must not lose the id
            # -- the row would sit queued and run after the next restart.
            submitting = asyncio.ensure_future(
                self._submit_registered(batch, step, seed, params, target)
            )
            inflight = submitting
            return await asyncio.shield(submitting)
        except asyncio.CancelledError:
            # A submit that landed registered its job (the cancel will reach
            # it, and the job owns the slot); one that failed never did.
            if await self._landed(inflight) is None:
                batch.window.release()
            raise
        except BaseException:
            batch.window.release()
            raise

    async def _consume(self, batch: _Batch, queue: "asyncio.Queue[_Step]") -> None:
        """Submit every image of every step, keeping at most ``window`` jobs
        unfinished."""
        for _ in range(batch.total_steps):
            step = await queue.get()
            self._set_phase(batch, "rendering")
            for seed in step.seeds:
                await batch.window.acquire()
                await self._submit_one(batch, step, seed)

    @staticmethod
    async def _await_all(*tasks: "asyncio.Task[None]") -> None:
        """Wait for every task. If one fails, or this coroutine is cancelled,
        the rest are cancelled and awaited before the error is re-raised, so
        nothing is left running."""
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def _run(self, batch: _Batch) -> None:
        """The batch's background task: write the prompts, then submit the
        jobs -- in that order when unloading is on, overlapped when it is off
        (spec 6.3). Anything that goes wrong ends the batch with one
        ``batch_error``."""
        tag = batch.id[:8]
        try:
            # With unloading on every prompt is written before the first job
            # goes out, so the queue must hold every step; with it off the
            # writer may only run a step or two ahead of the renderer.
            queue: "asyncio.Queue[_Step]" = asyncio.Queue(
                maxsize=batch.total_steps if self.unload_vlm_during_generation else 1
            )
            producer = asyncio.create_task(
                self._produce(batch, queue), name=f"t2i-produce-{tag}"
            )
            if self.unload_vlm_during_generation:
                await self._await_all(producer)
                self._set_phase(batch, "rendering")
                await self._unload_vlm(batch)
                await self._consume(batch, queue)
            else:
                consumer = asyncio.create_task(
                    self._consume(batch, queue), name=f"t2i-consume-{tag}"
                )
                await self._await_all(producer, consumer)
        except asyncio.CancelledError:
            raise  # cancel_batch / aclose own what happens next
        except Exception as exc:
            logger.warning("t2i batch %s failed: %s", batch.id, exc, exc_info=True)
            await self._abort_batch(batch, "error", self._reason(exc))

    # ---- ending a batch -----------------------------------------------------------

    def _retire(self, batch: _Batch, kind: str, error: Optional[str] = None) -> None:
        """Emit the batch's one terminal frame and move it out of the active
        list (the last few finished batches stay known)."""
        event = {
            "complete": "batch_complete",
            "cancelled": "batch_cancelled",
            "error": "batch_error",
        }[kind]
        data: Dict[str, Any] = {
            "batch_id": batch.id,
            "images_done": batch.images_done,
            "images_failed": batch.images_failed,
            "images_total": batch.total_images,
            # Whatever neither rendered nor failed: cancelled, or never submitted.
            "images_cancelled": max(
                0, batch.total_images - batch.images_done - batch.images_failed
            ),
            "next_seed": batch.next_seed,
        }
        if error is not None:
            data["error"] = error
        if batch.last_error is not None:
            data["last_error"] = batch.last_error
        self._emit("t2i", event, data)
        for job_id in sorted(batch.pending | batch.unresolved):
            self._release_slot(batch, job_id)
            self._job_batch.pop(job_id, None)
            self._job_meta.pop(job_id, None)
        # Nothing is owed once the batch is over: a straggler's event finds
        # nothing to account for (its image is still kept).
        batch.unresolved.clear()
        batch.ingesting.clear()
        self._batches.pop(batch.id, None)
        self._finished[batch.id] = batch
        batch.over.set()
        while len(self._finished) > _FINISHED_KEEP:
            self._finished.popitem(last=False)
        batch.picker = None  # let the caption index go

    async def _abort_batch(
        self, batch: _Batch, kind: str, error: Optional[str] = None
    ) -> bool:
        """Stop a batch for good: cancel its run, cancel every job still
        unfinished in ComfyUI, give back the window and emit the terminal
        frame. False if the batch is already over."""
        if batch.finished is not None:
            return False
        # First, before any await: from here nothing else may emit a
        # terminal frame for this batch.
        batch.finished = kind
        task = batch.task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.wait({task})
        targets = sorted(batch.pending)
        if targets:
            results = await asyncio.gather(
                *(self.comfy.cancel(job_id) for job_id in targets),
                return_exceptions=True,
            )
            for job_id, result in zip(targets, results):
                if isinstance(result, BaseException):
                    logger.warning(
                        "could not cancel t2i job %s of batch %s: %s",
                        job_id,
                        batch.id,
                        result,
                    )
        # The cancelled jobs' own updates have usually done this already;
        # a cancel that failed has not, and must leave nothing behind either.
        for job_id in targets:
            self._release_slot(batch, job_id)
            self._job_batch.pop(job_id, None)
            self._job_meta.pop(job_id, None)
        self._retire(batch, kind, error)
        return True

    async def cancel_batch(self, batch_id: str) -> bool:
        """Cancel a batch: stop its run (even mid VLM call) and cancel every
        unfinished job. False if it is known but already over; unknown ids
        raise ``T2iNotFoundError``."""
        batch = self._batches.get(batch_id)
        if batch is None:
            if batch_id in self._finished:
                return False
            raise T2iNotFoundError(f"No t2i batch {batch_id}")
        # Shielded: a caller that goes away mid-cancel must not leave the
        # batch half-cancelled.
        return await asyncio.shield(self._abort_batch(batch, "cancelled"))

    async def wait_batch(self, batch_id: str) -> None:
        """Wait for a batch's run to end: every prompt written and every job
        submitted -- not for the jobs to finish. Returns at once for a batch
        that is already over."""
        batch = self._batches.get(batch_id) or self._finished.get(batch_id)
        if batch is None:
            raise T2iNotFoundError(f"No t2i batch {batch_id}")
        task = batch.task
        if task is not None and not task.done():
            await asyncio.wait({task})

    async def wait_finished(self, batch_id: str) -> Dict[str, Any]:
        """Wait for a batch's terminal frame (every image rendered, failed
        or cancelled) and return ``{result, images_done, images_failed}``;
        ``result`` is ``complete`` / ``cancelled`` / ``error``."""
        batch = self._batches.get(batch_id) or self._finished.get(batch_id)
        if batch is None:
            raise T2iNotFoundError(f"No t2i batch {batch_id}")
        await batch.over.wait()
        return {
            "result": batch.finished,
            "images_done": batch.images_done,
            "images_failed": batch.images_failed,
        }

    async def unload_vlms(self) -> None:
        """Free the GPU for ComfyUI the way a Random batch does before it
        renders (only with ``unload_vlm_during_generation`` on; a writer a
        Random batch is still prompting with is left alone)."""
        if self.unload_vlm_during_generation:
            await self._unload_vlm(None)

    # ---- a pending job, read-only ------------------------------------------------

    def pending_job_info(self, job: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """What a queued or running image was submitted with, for the
        dialog's read-only view of its placeholder tile: the job row's
        params (what ComfyUI gets) plus the in-memory ``_job_meta`` (caption,
        model, writer). A restart loses the meta, so those fields are then
        None. None for a scorecard job: its prompt stays blind until graded.
        Never writes anything."""
        meta = self._job_meta.get(int(job["id"])) or {}
        if meta.get("scorecard_id"):
            return None
        try:
            params: Dict[str, Any] = json.loads(job.get("params") or "{}")
        except (TypeError, ValueError):
            params = {}
        if not isinstance(params, dict):
            params = {}
        loras = meta.get("loras")
        if loras is None:
            loras = params.get("loras") or []
        resolved = meta.get("resolved_caption")
        return {
            "job_id": int(job["id"]),
            "state": job.get("state"),
            "created_at": job.get("created_at"),
            "started_at": job.get("started_at"),
            "mode": meta.get("mode"),
            "caption": meta.get("caption"),
            "resolved_caption": resolved if resolved != meta.get("caption") else None,
            "prompt": params.get("positive"),
            "negative": meta.get("negative"),
            "seed": params.get("seed"),
            "model": meta.get("model"),
            "preset_id": job.get("preset_id"),
            "aspect_ratio": meta.get("aspect_ratio"),
            "megapixels": meta.get("megapixels"),
            "width": params.get("width") or None,
            "height": params.get("height") or None,
            "steps": params.get("steps"),
            "loras": [dict(entry) for entry in loras if isinstance(entry, dict)],
            "writer_id": meta.get("writer_id"),
            "writer_model": meta.get("writer_model"),
            "variant_index": meta.get("variant_index"),
        }

    # ---- job events ---------------------------------------------------------------

    def handle_job_event(self, event: str, payload: Dict[str, Any]) -> None:
        """Registered via comfy_client.on_job_event. Sync; never raises."""
        try:
            if event == "job_update":
                self._on_job_update(payload)
            elif event == "job_outputs":
                self._on_job_outputs(payload)
        except Exception:
            logger.warning("t2i job event handling failed", exc_info=True)

    def _on_job_update(self, payload: Dict[str, Any]) -> None:
        """A job ended: free its window slot and account for it."""
        state = payload.get("state")
        if state not in _TERMINAL_JOB_STATES:
            return
        job_id = payload.get("job_id")
        if not isinstance(job_id, int):
            return
        batch_id = self._job_batch.pop(job_id, None)
        if batch_id is None:
            return  # not ours, or already handled
        if state != "done":
            # A done job's snapshot belongs to its ingest (job_outputs comes
            # first and the ingest may still be running); the others end here.
            self._job_meta.pop(job_id, None)
        batch = self._batches.get(batch_id)
        if batch is None:
            return
        self._release_slot(batch, job_id)
        if batch.finished is not None:
            return  # winding down: the abort owns the counters
        if state == "failed":
            self._settle(
                batch, job_id, failure=str(payload.get("error") or "the job failed")
            )
        elif state == "cancelled":
            self._settle(batch, job_id, cancelled=True)
        elif job_id not in batch.ingesting:
            # ComfyClient announces a job's outputs before it marks it done,
            # so a done job that is neither being ingested nor already
            # accounted for has produced nothing to wait for.
            self._settle(batch, job_id, failure="the job finished without an image")

    def _on_job_outputs(self, payload: Dict[str, Any]) -> None:
        job_id = payload.get("job_id")
        if not isinstance(job_id, int):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("t2i handle_job_event: no running loop", exc_info=True)
            return
        # Read now, hand to the task: by the time it runs the job's done
        # update may already have dropped the link, and the snapshot is the
        # ingest's to take (spec 6.4).
        batch_id = self._job_batch.get(job_id)
        meta = self._job_meta.pop(job_id, None)
        batch = self._batches.get(batch_id) if batch_id is not None else None
        if batch is not None:
            batch.ingesting.add(job_id)
        task = loop.create_task(
            self._ingest_outputs(payload, batch_id, meta), name=f"t2i-ingest-{job_id}"
        )
        self._ingest_tasks.add(task)
        task.add_done_callback(self._ingest_tasks.discard)

    def _form_state(
        self,
        job: Dict[str, Any],
        meta: Optional[Dict[str, Any]],
        params: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """The dialog exactly as submitted, for this image; None when the
        runner has no snapshot (after a restart) or it does not validate --
        an image is never lost over its form."""
        if meta is None:
            return None
        try:
            return build_form_state(
                mode=meta.get("mode"),
                filter=meta.get("filter"),
                caption=meta.get("caption"),
                model=meta.get("model"),
                preset_id=job.get("preset_id"),
                megapixels=meta.get("megapixels"),
                aspect_ratio=meta.get("aspect_ratio"),
                seed=params.get("seed"),
                prompt=meta.get("prompt"),
                negative=meta.get("negative"),
                loras=meta.get("loras"),
            )
        except T2iFormError as exc:
            logger.warning(
                "t2i ingest: the form state of job %s is unusable (%s); "
                "stored without one",
                job.get("id"),
                exc,
            )
            return None

    async def _insert_images(
        self,
        job: Dict[str, Any],
        meta: Optional[Dict[str, Any]],
        batch_id: str,
        files: List[Any],
    ) -> List[str]:
        """One ``t2i_images`` row per file: the as-rendered facts from the
        job's stored params and the snapshot. Returns the POSIX paths that
        got a row; a file that cannot be recorded is logged and skipped."""
        try:
            params = json.loads(job["params"])
        except (TypeError, ValueError):
            params = {}
        if not isinstance(params, dict):
            params = {}
        known = meta if meta is not None else {}
        form = self._form_state(job, meta, params)
        draft = known.get("draft")
        rendered = params.get("positive")
        # Unknown after a restart (no snapshot); else 1 when the rendered
        # prompt is not the writer's draft once whitespace is normalized.
        edited: Optional[int] = None
        if meta is not None:
            edited = int(
                draft is not None
                and normalize_prompt(str(draft))
                != normalize_prompt(str(rendered or ""))
            )
        render_s = render_seconds(job.get("started_at"), job.get("finished_at"))
        scorecard_id = known.get("scorecard_id")
        writer_id = known.get("writer_id")
        writer_model = known.get("writer_model")
        variant_index = known.get("variant_index")
        if meta is None:
            # After a restart the snapshot is gone, but a scorecard image
            # must still be tagged (blind, never training data) and keep its
            # writer, or its brief can never pair.
            record = None
            job_lookup = getattr(self.db, "scorecard_job", None)
            if callable(job_lookup) and job.get("id") is not None:
                record = await asyncio.to_thread(job_lookup, int(job["id"]))
            if record is not None:
                scorecard_id = record["scorecard_id"]
                writer_id = record["writer_id"]
                writer_model = record["writer_model"]
                variant_index = record["variant_index"]
            else:
                lookup = getattr(self.db, "scorecard_id_for_batch", None)
                if callable(lookup):
                    scorecard_id = await asyncio.to_thread(lookup, batch_id)
        inserted: List[str] = []
        for entry in files:
            posix = to_posix_path(entry)
            try:
                await asyncio.to_thread(
                    self.db.create_t2i_image,
                    file_path=posix,
                    batch_id=batch_id,
                    model=known.get("model"),
                    preset_id=job.get("preset_id"),
                    caption=known.get("caption"),
                    prompt_used=params.get("positive"),
                    negative_used=params.get("negative"),
                    seed=params.get("seed"),
                    prompt_seed=known.get("prompt_seed"),
                    width=params.get("width"),
                    height=params.get("height"),
                    megapixels=known.get("megapixels"),
                    aspect_ratio=known.get("aspect_ratio"),
                    loras=(
                        known.get("loras") if meta is not None else params.get("loras")
                    ),
                    render_s=render_s,
                    comfy_prompt_id=job.get("comfy_prompt_id"),
                    form_state=form,
                    writer_id=writer_id,
                    writer_model=writer_model,
                    variant_group=known.get("variant_group"),
                    variant_index=variant_index,
                    draft_prompt=draft,
                    edited=edited,
                    resolved_caption=known.get("resolved_caption"),
                    direction=known.get("direction"),
                    prompt_categories=known.get("categories"),
                    scorecard_id=scorecard_id,
                )
            except sqlite3.IntegrityError:
                logger.warning("t2i ingest: %s already has a row; skipped", posix)
                continue
            except Exception:
                logger.warning(
                    "Could not ingest t2i image %s for job %s",
                    entry,
                    job.get("id"),
                    exc_info=True,
                )
                continue
            inserted.append(posix)
        return inserted

    async def _ingest_outputs(
        self,
        payload: Dict[str, Any],
        batch_id: Optional[str],
        meta: Optional[Dict[str, Any]],
    ) -> None:
        """Record the images a job produced and account for the job.
        ``batch_id`` is what the runner remembered when the outputs were
        announced (None after a restart); it is what lets a failed database
        read still fail the right job. The row's own ``t2i_batch_id`` wins."""
        job_id = payload["job_id"]
        files = list(payload.get("files") or [])
        inserted: List[str] = []
        try:
            job = await asyncio.to_thread(self.db.get_generation_job, job_id)
            if job is None or not job.get("t2i_batch_id"):
                return  # a job of another feature: not ours to account for
            batch_id = str(job["t2i_batch_id"])
            inserted = await self._insert_images(job, meta, batch_id, files)
            # Before the images are announced, so a client refetching on
            # t2i_images_changed already sees their categories.
            if meta is not None:
                await tag_generated_media(
                    self.db, inserted, meta.get("category_ids") or [], self._emit
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Could not ingest the outputs of t2i job %s: %s",
                job_id,
                exc,
                exc_info=True,
            )
        self._account_ingest(batch_id, job_id, inserted, bool(files))

    def _account_ingest(
        self, batch_id: Optional[str], job_id: int, inserted: List[str], had_files: bool
    ) -> None:
        """Announce the new images, then account for the job -- unless its
        batch is over (a restart, a cancel): the images are kept and shown,
        but no counter moves and no second terminal frame can happen."""
        if inserted and batch_id is not None:
            self._emit(
                "t2i",
                "t2i_images_changed",
                {"batch_id": batch_id, "files": [to_native_path(p) for p in inserted]},
            )
        batch = self._batches.get(batch_id) if batch_id is not None else None
        if batch is None or batch.finished is not None:
            return
        if inserted:
            self._settle(batch, job_id, images=len(inserted))
        elif had_files:
            self._settle(batch, job_id, failure="the job's image could not be recorded")
        else:
            self._settle(batch, job_id, failure="the job produced no image")

    def _settle(
        self,
        batch: _Batch,
        job_id: int,
        *,
        images: int = 0,
        failure: Optional[str] = None,
        cancelled: bool = False,
    ) -> None:
        """Account for one job, once; the last one ends the batch."""
        if job_id not in batch.unresolved:
            return
        batch.unresolved.discard(job_id)
        batch.ingesting.discard(job_id)
        batch.resolved += 1
        if not cancelled:
            if failure is not None:
                batch.images_failed += 1
                batch.last_error = failure
            else:
                batch.images_done += images
            self._show_step(batch)  # before the progress that says it moved
            self._emit_progress(batch)
        if batch.resolved >= batch.total_images:
            batch.finished = "complete"
            self._retire(batch, "complete")

    async def aclose(self) -> None:
        """Stop every batch's run and let the ingests in flight finish, so no
        image that ComfyUI already produced is lost. The jobs already in
        ComfyUI are left to ComfyClient."""
        tasks = [b.task for b in self._batches.values() if b.task and not b.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        ingests = [t for t in self._ingest_tasks if not t.done()]
        if ingests:
            await asyncio.gather(*ingests, return_exceptions=True)
