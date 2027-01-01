"""Asyncio supervisor for the long-running Qwen3-VL inference server.

Spawns and manages a ``llama-server`` subprocess running an Abliterated
Qwen3-VL GGUF. Exposes typed async methods that POST to llama-server's
OpenAI-compatible ``/v1/chat/completions`` endpoint, plus lifecycle hooks
(``ensure_started``, ``swap_model``, ``shutdown``).

Mirrors :class:`metascan.core.inference_client.InferenceClient` for the
pieces that overlap. Diverges where the underlying transport differs:
llama-server speaks HTTP rather than NDJSON over stdio, so the reader-loop
is replaced by per-request HTTP calls and a periodic /health probe.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Iterator,
    TypeVar,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)

import httpx

from metascan.core.gpu_guard import GPU_BUSY_MESSAGE, gpu_reserved
from metascan.core.vlm_models import (
    VlmModelSpec,
    detected_cuda_vram_gb,
    get_spec,
    serving_spec,
)
from metascan.utils.app_paths import get_global_data_dir
from metascan.utils.llama_server import binary_path, runtime_status

logger = logging.getLogger(__name__)


STATE_IDLE = "idle"
STATE_SPAWNING = "spawning"
STATE_LOADING = "loading"
STATE_READY = "ready"
STATE_ERROR = "error"
STATE_STOPPED = "stopped"


_RESPAWN_BACKOFF_SECONDS = (1.0, 3.0, 10.0)

# A request whose client was evicted (swapped out for the other role)
# while it ran is retried this many times after re-ensuring residency.
_EVICTION_RETRIES = 5

# True inside background VLM work (the post-embedding tag drain, the retag
# job): when the roles take turns, such work never force-evicts the other
# role -- it waits for it to go idle (VlmRoles._make_room) -- and it is
# itself preempted by interactive requests (it is retried after an
# eviction). Set with ``background_vlm_work()``; tasks inherit it.
_BACKGROUND_WORK: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "vlm_background_work", default=False
)


@contextlib.contextmanager
def background_vlm_work() -> Iterator[None]:
    """Mark the VLM calls made inside (and in tasks created inside) as
    background work."""
    token = _BACKGROUND_WORK.set(True)
    try:
        yield
    finally:
        _BACKGROUND_WORK.reset(token)


def is_background_vlm_work() -> bool:
    return _BACKGROUND_WORK.get()


# The clients (by id) the current task -- and tasks it created -- holds
# (``VlmClient.hold``): a caller's own hold is not someone else's work, so
# it never makes that caller wait for itself.
_OWN_HOLDS: contextvars.ContextVar[Tuple[int, ...]] = contextvars.ContextVar(
    "vlm_own_holds", default=()
)


_T = TypeVar("_T")


StatusCb = Callable[[str, Dict[str, Any]], None]
ProgressCb = Callable[[Dict[str, Any]], None]


class VlmError(RuntimeError):
    """Raised when llama-server returns a non-2xx response or invalid body."""


class VlmNotReady(VlmError):
    """The client cannot serve the request right now and nothing is wrong
    with the request: retired, explicitly unloaded, not started, reload
    backing off, or the GPU held by training. Queued work should wait."""


class AdapterNotLoadedError(VlmError):
    """A request asked for a LoRA adapter this client's llama-server does not
    (and will not) load -- it was removed from ``lora_paths``."""


class AdapterLoadingError(AdapterNotLoadedError):
    """A request asked for an adapter registered after the server spawned,
    and the server stayed busy (requests in flight or waiting, a hold such
    as a T2I Random batch prompting) for ``lora_wait_s``: it is never
    restarted under that work. The restart happens at its next idle."""


# How long a request for a newly registered adapter waits for the server to
# go idle before it is refused (``AdapterLoadingError``).
LORA_IDLE_WAIT_S = 60.0


# The longest silence of a forwarded request (``forward_chat``): a long answer
# that is not streamed sends nothing until it is done. llama-server's own
# default; a tool that hangs up earlier ends the request.
FORWARD_READ_TIMEOUT_S = 3600.0


_runtime_warned: Set[str] = set()


def _warn_if_runtime_outdated() -> None:
    """Log, once per message per process, that the llama.cpp runtime is older
    than the pinned release (an old download or an old self-built override).
    Models it already served keep working; newer ones may not load."""
    try:
        warning = runtime_status()["warning"]
    except Exception:  # never block a spawn on the check
        logger.debug("llama.cpp runtime check failed", exc_info=True)
        return
    if warning and warning not in _runtime_warned:
        _runtime_warned.add(warning)
        logger.warning("%s", warning)


def _free_port() -> int:
    """Pick an ephemeral port. The OS guarantees uniqueness inside this host."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass(frozen=True)
class LlmCounters:
    """llama-server's token counts at one moment (``VlmClient.counters``)."""

    # Requests being answered, and those of them still reading their prompt.
    busy: int
    reading: int
    # Tokens of finished requests, and the seconds spent writing them. The
    # server adds a request's tokens only once it ends.
    done_tokens: int
    done_seconds: float
    # Tokens the running requests have written so far.
    running_tokens: int

    @property
    def tokens(self) -> int:
        return self.done_tokens + self.running_tokens


def _parse_counters(metrics: str, slots: List[Dict[str, Any]]) -> LlmCounters:
    totals: Dict[str, float] = {}
    for line in metrics.splitlines():
        name, _, value = line.partition(" ")
        if name.startswith("llamacpp:") and "{" not in name:
            totals[name[len("llamacpp:") :]] = float(value)
    # A slot no request used yet has no ``next_token``.
    written = [
        int((s.get("next_token") or [{}])[0].get("n_decoded") or 0)
        for s in slots
        if s.get("is_processing")
    ]
    return LlmCounters(
        busy=len(written),
        reading=written.count(0),
        done_tokens=int(totals["tokens_predicted_total"]),
        done_seconds=totals["tokens_predicted_seconds_total"],
        running_tokens=sum(written),
    )


def _request_failed(e: Exception, timeout: float) -> str:
    """What a failed request tells the user. httpx's timeouts have no text."""
    if isinstance(e, httpx.TimeoutException):
        return (
            f"the model did not answer within {timeout:.0f} s. It may be short "
            "of GPU memory because another program is using the GPU"
        )
    return f"llama-server request failed: {str(e) or type(e).__name__}"


class VlmClient:
    """Supervises one llama-server subprocess. One per distinct model the
    writer / general roles name (``backend.services.vlm_roles.VlmRoles``)."""

    def __init__(
        self,
        *,
        spawn_override: Optional[Callable[[str], str]] = None,
        lora_paths: Sequence[Path] = (),
    ) -> None:
        self._spawn_override = spawn_override
        # LoRA adapters (GGUF) the next llama-server spawn loads, in order:
        # ``--lora <p>`` each, plus ``--lora-init-without-apply``. That flag
        # does NOT zero them (llama.cpp b10456 and b13418 start every adapter
        # at scale 1.0, and a request with no ``lora`` field gets them all),
        # so the health probe zeroes them before READY and every request
        # names its adapters (``_lora_field``). VlmRoles sets it for
        # the writer from the adapter registry. ``_loaded_lora_paths`` is
        # what the running server was spawned with: a request's adapter
        # position is its index there.
        self.lora_paths: Tuple[Path, ...] = tuple(Path(p) for p in lora_paths)
        self._loaded_lora_paths: Tuple[Path, ...] = ()
        self.lora_wait_s = LORA_IDLE_WAIT_S
        self._lora_restart_lock = asyncio.Lock()
        # Tokens per request the owner asked for (VlmRoles sets it; None: the
        # model's own). Applied by the next spawn (``serving_spec``).
        self.context_per_request: Optional[int] = None
        # The model the role(s) this client serves are configured for
        # (set by backend.services.vlm_roles.VlmRoles); pick_vlm_model
        # starts it when nothing is loaded. None: no role preference.
        self.preferred_model_id: Optional[str] = None
        # Set by VlmRoles when no role uses this client any more: a caller
        # still holding it must not respawn the old model untracked.
        self.retired = False
        # Awaited before a llama-server is spawned; VlmRoles uses it to make
        # room in VRAM (shut the other role's client down) when the two
        # role models do not fit together.
        self.before_spawn: Optional[Callable[["VlmClient"], Awaitable[None]]] = None
        # Requests in flight (generate_tags / generate_text / chat_stream),
        # so a swap can wait for them before shutting this client down.
        self._in_flight = 0
        # Of those, the ones made as background work (see
        # ``background_vlm_work``): an interactive swap preempts them.
        self._background_in_flight = 0
        # Callers waiting for this client to become resident (ensure_started
        # / a re-ensure), and how many of them are interactive.
        self._residency_waiters = 0
        self._interactive_waiters = 0
        # Holds (``hold()``): a run of requests (a T2I Random batch writing
        # its prompts) that background work must not evict between items.
        self._holds = 0
        self._idle_event = asyncio.Event()
        self._idle_event.set()
        self._last_request_end = float("-inf")
        # True after VlmRoles evicted this client to make room for the
        # other role's model: the next request re-ensures residency instead
        # of failing "not ready". Cleared by an explicit shutdown (unload
        # for ComfyUI, /unload) and by a new spawn.
        self.swapped_out = False
        self._evictions = 0
        # Bumped by every explicit shutdown(): a background re-ensure that
        # began before one must not spawn after it (an unload for ComfyUI
        # wins over a swap back).
        self._explicit_stops = 0
        # Failed background reloads (a swapped-out model that would not
        # come back): requests inside the backoff fail fast instead of
        # evicting the other role again for every attempt.
        self._reload_failures = 0
        self._reload_failed_at: Optional[float] = None
        # True once the current load reached READY: a client evicted
        # between that and its loader's waiter resuming did load.
        self._ready_seen = False
        # Cleared for the whole of an eviction's shutdown: a request or a
        # re-ensure waits for it instead of hitting the dying server.
        self._quiesced = asyncio.Event()
        self._quiesced.set()

        self._proc: Optional[subprocess.Popen] = None  # type: ignore[type-arg]
        self._stderr_task: Optional[asyncio.Task[None]] = None
        self._waiter_task: Optional[asyncio.Task[None]] = None
        self._health_task: Optional[asyncio.Task[None]] = None

        self._base_url: Optional[str] = None
        self._port: Optional[int] = None
        self._model_id: Optional[str] = None
        self._spec: Optional[VlmModelSpec] = None

        self._stderr_ring: List[str] = []
        self._stderr_ring_max = 200

        self._start_lock = asyncio.Lock()
        self._request_lock = asyncio.Lock()
        self._ready_event = asyncio.Event()

        self._state = STATE_IDLE
        self._last_progress: Dict[str, Any] = {}
        self._last_error: Optional[str] = None

        self._stopping = False
        self._respawn_attempts = 0

        self._on_status_cbs: List[StatusCb] = []
        self._on_progress_cbs: List[ProgressCb] = []

        self._http: Optional[httpx.AsyncClient] = None

    # ---- Observability -------------------------------------------------

    @property
    def state(self) -> str:
        return self._state

    @property
    def model_id(self) -> Optional[str]:
        return self._model_id

    @property
    def base_url(self) -> Optional[str]:
        return self._base_url

    @property
    def last_error(self) -> Optional[str]:
        return self._last_error

    @property
    def pid(self) -> Optional[int]:
        """The running llama-server's process id."""
        proc = self._proc
        return proc.pid if proc is not None and proc.poll() is None else None

    async def counters(self, timeout: float = 1.5) -> Optional[LlmCounters]:
        """What llama-server is doing right now, for the GPU meter; None when
        it cannot say (not ready, busy reading an image, an old build). Reads
        numbers only, never a prompt or an answer."""
        http = self._http
        if http is None or self._state != STATE_READY:
            return None
        try:
            metrics = await http.get("/metrics", timeout=timeout)
            slots = await http.get("/slots", timeout=timeout)
            metrics.raise_for_status()
            slots.raise_for_status()
            return _parse_counters(metrics.text, slots.json())
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, KeyError):
            return None

    def snapshot(self) -> Dict[str, Any]:
        return {
            "state": self._state,
            "model_id": self._model_id,
            "base_url": self._base_url,
            "progress": dict(self._last_progress),
            "error": self._last_error,
        }

    def on_status(self, cb: StatusCb) -> None:
        self._on_status_cbs.append(cb)

    def on_progress(self, cb: ProgressCb) -> None:
        self._on_progress_cbs.append(cb)

    def _set_state(self, new_state: str, **extra: Any) -> None:
        if new_state == self._state and not extra:
            return
        self._state = new_state
        payload = {"state": new_state, **extra, **self.snapshot()}
        for cb in list(self._on_status_cbs):
            try:
                cb(new_state, payload)
            except Exception:
                logger.exception("on_status callback raised")

    # ---- Lifecycle -----------------------------------------------------

    async def ensure_started(
        self, model_id: str, *, unless_stopped_since: Optional[int] = None
    ) -> None:
        """Bring the worker to STATE_READY; idempotent.

        ``unless_stopped_since`` (an ``_explicit_stops`` value captured when
        a background caller's work was requested) makes it refuse to spawn
        with ``VlmError`` once an explicit shutdown landed after that; a
        model already loaded (deliberately reloaded) is still used.

        Holds ``_start_lock`` for the duration of the call, including any
        wait for the server to become ready. Concurrent callers serialize
        — acceptable for the singleton FastAPI pattern but worth knowing
        if a hot path could fan out: prefer one ``ensure_started`` from the
        coordinator and have other callers await the resulting state.
        """
        if self.retired:
            raise VlmNotReady("client retired")
        with self._waiting_for_residency():
            await self._ensure_started(model_id, unless_stopped_since)

    async def _ensure_started(
        self, model_id: str, unless_stopped_since: Optional[int]
    ) -> None:
        await self._quiesced.wait()
        async with self._start_lock:
            if (
                self._state in (STATE_LOADING, STATE_READY)
                and self._model_id == model_id
                and not self._stopping
            ):
                if self._state == STATE_LOADING:
                    await self._wait_ready(timeout=600.0)
                return
            if (
                unless_stopped_since is not None
                and self._explicit_stops != unless_stopped_since
            ):
                raise VlmNotReady("VLM was unloaded; not bringing it back")
            await self.start(
                model_id,
                wait_ready=True,
                _unless_stopped_since=unless_stopped_since,
            )

    async def start(
        self,
        model_id: str,
        *,
        wait_ready: bool = True,
        ready_timeout: float = 300.0,
        _unless_stopped_since: Optional[int] = None,
    ) -> None:
        """Spawn ``model_id``. ``_unless_stopped_since`` (an
        ``_explicit_stops`` value) makes a background re-ensure give up
        when an explicit shutdown landed after it began."""
        if self.retired:
            raise VlmNotReady("client retired")
        if self._proc is not None and self._proc.poll() is None:
            if (
                model_id == self._model_id
                and self._state in (STATE_LOADING, STATE_READY)
                and not self._stopping
            ):
                if wait_ready:
                    await self._wait_ready(ready_timeout)
                return
            await self._stop()

        if gpu_reserved():
            # Writer training holds the GPU: never load a model under it.
            raise VlmNotReady(GPU_BUSY_MESSAGE)
        if self.before_spawn is not None:
            await self.before_spawn(self)
        if self.retired:
            raise VlmNotReady("client retired")
        if gpu_reserved():
            raise VlmNotReady(GPU_BUSY_MESSAGE)
        if (
            _unless_stopped_since is not None
            and self._explicit_stops != _unless_stopped_since
        ):
            raise VlmNotReady("VLM was unloaded; not bringing it back")

        # On a large GPU the big models serve more slots (serving_spec).
        self._spec = self._wanted_spec(model_id)
        self._model_id = model_id
        self._last_error = None
        self._last_progress = {}
        self._ready_event.clear()
        self._stopping = False
        self._health_task = None
        self._ready_seen = False
        self._set_state(STATE_SPAWNING)

        # The adapter list this spawn loads (positions index into it).
        self._loaded_lora_paths = tuple(self.lora_paths)
        if self._spawn_override is not None:
            self._base_url = self._spawn_override(model_id)
            self._proc = None
        else:
            self._port = _free_port()
            self._base_url = f"http://127.0.0.1:{self._port}"
            cmd = self._build_command(self._spec, self._port)
            _warn_if_runtime_outdated()
            logger.info("Spawning llama-server for %s on port %d", model_id, self._port)
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            self._stderr_task = asyncio.create_task(
                self._stderr_loop(), name="vlm-stderr"
            )
            self._waiter_task = asyncio.create_task(
                self._wait_exit(), name="vlm-waiter"
            )

        self._http = httpx.AsyncClient(base_url=self._base_url, timeout=120.0)
        self._set_state(STATE_LOADING)

        # Probe /health asynchronously — flip to READY when it returns 200.
        self._health_task = asyncio.create_task(
            self._health_probe_loop(), name="vlm-health"
        )

        if wait_ready:
            await self._wait_ready(ready_timeout)

    def _build_command(self, spec: VlmModelSpec, port: int) -> List[str]:
        """Build the llama-server argv from the model spec."""
        models_dir = get_global_data_dir() / "models" / "vlm"
        gguf = models_dir / spec.gguf_filename
        mmproj = models_dir / spec.mmproj_filename
        # ``--ctx-size`` is the TOTAL context window split across
        # ``--parallel`` slots — each slot sees ctx_size / parallel_slots
        # tokens. The 8B and 30B-A3B specs use 4 slots, so the default
        # 32768 budget (``spec.ctx_size``) gives 8192 per slot; 2B / 4B
        # (2 slots) get 16384 per slot. The Qwen3-VL meta-prompts in
        # ``meta_prompt_templates`` can run ~1300 tokens (Pony, longest)
        # plus 1-2k for the image embedding plus the user-tunable
        # max_tokens output (up to 1000), so the prior 8192 budget
        # collapsed under parallel_slots=4 with "request exceeds the
        # available context size" errors. ``qwen38-27b`` overrides
        # ctx_size to 65536 — its hybrid attention makes KV cache cheap
        # enough to afford the larger budget.
        cmd = [
            str(binary_path()),
            "--model",
            str(gguf),
            "--mmproj",
            str(mmproj),
            # The name responses carry; without it llama-server reports the
            # GGUF's full local path (the proxy passes responses through).
            "--alias",
            spec.model_id,
            "--port",
            str(port),
            "--host",
            "127.0.0.1",
            "--parallel",
            str(spec.parallel_slots),
            "--ctx-size",
            str(spec.ctx_size),
            "--n-gpu-layers",
            "99",
            # Token totals for the GPU meter (``counters``).
            "--metrics",
        ]
        cmd += list(spec.extra_args)
        if self.lora_paths:
            # The adapters load at scale 1.0 whatever the flag says; the
            # health probe zeroes them (``_zero_lora_scales``) before READY,
            # and a request picks one with ``"lora": [{"id": <position>,
            # "scale": 1.0}]`` or none with every id at 0.0 (``_lora_field``).
            for path in self.lora_paths:
                cmd += ["--lora", str(path)]
            cmd.append("--lora-init-without-apply")
        return cmd

    # ---- LoRA adapters ---------------------------------------------------

    @property
    def loaded_lora_paths(self) -> Tuple[Path, ...]:
        """The adapters the running (or last spawned) server loaded."""
        return self._loaded_lora_paths

    @property
    def loras_stale(self) -> bool:
        """True when the server was spawned with a different adapter list
        than ``lora_paths`` now asks for (a restart would change it)."""
        return tuple(self.lora_paths) != self._loaded_lora_paths

    def _wanted_spec(self, model_id: str) -> VlmModelSpec:
        return serving_spec(
            get_spec(model_id), detected_cuda_vram_gb(), self.context_per_request
        )

    @property
    def context_stale(self) -> bool:
        """True when the server was spawned with another context size than
        ``context_per_request`` now gives (a restart would change it)."""
        if self._spec is None or self._model_id is None:
            return False
        return self._spec.ctx_size != self._wanted_spec(self._model_id).ctx_size

    def lora_position(self, path: Path) -> Optional[int]:
        """``path``'s ``id`` for a request to the running server, or None."""
        try:
            return self._loaded_lora_paths.index(Path(path))
        except ValueError:
            return None

    def _lora_field(self, lora_id: Optional[int]) -> Optional[List[Dict[str, Any]]]:
        """The request's ``lora`` value, or None for no field.

        An adapter request names only its adapter: llama-server applies the
        ids a list names and treats the ones it leaves out as 0. A base
        request to a server that loaded adapters names every id at 0.0,
        since a missing field (or an empty list) applies each adapter at its
        server-wide scale, which ``--lora-init-without-apply`` leaves at 1.0.
        With no adapters loaded the body keeps the pre-adapter shape.
        Read right before the POST, with the server it goes to."""
        if lora_id is not None:
            return [{"id": int(lora_id), "scale": 1.0}]
        if self._loaded_lora_paths:
            return [
                {"id": i, "scale": 0.0} for i in range(len(self._loaded_lora_paths))
            ]
        return None

    async def _zero_lora_scales(self) -> bool:
        """Set every loaded adapter's server-wide scale to 0 (see
        ``_lora_field``). True when there is nothing to zero or the server
        accepted it."""
        if not self._loaded_lora_paths or self._http is None:
            return True
        body = [{"id": i, "scale": 0.0} for i in range(len(self._loaded_lora_paths))]
        try:
            r = await self._http.post("/lora-adapters", json=body)
        except httpx.HTTPError as e:
            logger.debug("zeroing LoRA scales failed: %s", type(e).__name__)
            return False
        if r.status_code != 200:
            logger.debug("zeroing LoRA scales: HTTP %s", r.status_code)
            return False
        return True

    async def restart_for_loras(self) -> bool:
        """Stop a resident server spawned with a stale adapter list (or
        context size) so its
        next request brings it back with ``lora_paths`` (an eviction: the
        model comes back on demand, nothing is reloaded speculatively). A
        server that is not running just spawns with the new list next time.
        The caller makes sure it is idle. True when it was stopped."""
        if not (self.loras_stale or self.context_stale) or self._state not in (
            STATE_SPAWNING,
            STATE_LOADING,
            STATE_READY,
        ):
            return False
        logger.info("Restarting VLM %s for its new settings", self._model_id)
        await self.evict()
        return True

    def _busy_for_restart(self) -> bool:
        """Requests in flight or waiting for residency, a hold taken by
        someone else (the caller's own hold does not count), or a load."""
        others_holds = self._holds - _OWN_HOLDS.get().count(id(self))
        return (
            self._in_flight > 0
            or self._residency_waiters > 0
            or others_holds > 0
            or self._is_loading()
        )

    async def prepare_lora(self, path: Path, wait_s: Optional[float] = None) -> None:
        """Make sure the server that will answer loads ``path`` (see
        ``_ensure_lora``), waiting at most ``wait_s`` (default
        ``lora_wait_s``) for it to be idle; a T2I Random batch calls it
        before it starts."""
        await self._ensure_lora(path, wait_s)

    def _lora_ready(self, path: Path) -> bool:
        return path in self._loaded_lora_paths and not self.loras_stale

    async def _ensure_lora(self, path: Path, wait_s: Optional[float] = None) -> None:
        """Make sure the server that will answer loads ``path``.

        An adapter registered after the server spawned restarts it with the
        new list -- but only once nothing is in flight or waiting, no hold
        is taken and nothing is loading: no request is ever evicted, and a
        T2I Random batch's prompting hold is never broken for it. Busy for
        ``lora_wait_s``: ``AdapterLoadingError`` (the pending restart still
        happens at the next idle). An adapter no longer wanted (deleted)
        raises ``AdapterNotLoadedError`` -- unless the running server still
        has it, which serves until it restarts."""
        path = Path(path)
        if path in self._loaded_lora_paths and not self.loras_stale:
            return
        if path in self._loaded_lora_paths and self._is_resident():
            return  # still loaded; the pending restart waits for idle
        if path not in self.lora_paths:
            raise AdapterNotLoadedError(f"adapter {path.parent.name} is not loaded")
        deadline = time.monotonic() + (self.lora_wait_s if wait_s is None else wait_s)
        while True:
            if self._state not in (STATE_SPAWNING, STATE_LOADING, STATE_READY):
                return  # the next spawn loads the current list
            if self._lora_ready(path):
                return  # another caller's restart already loaded it
            if not self._busy_for_restart():
                break
            if time.monotonic() >= deadline:
                raise AdapterLoadingError(
                    f"adapter {path.parent.name} is not loaded yet: the writer "
                    "is busy"
                )
            await asyncio.sleep(0.02)
        # Single flight: two callers that saw the writer idle in the same
        # tick restart it once (the second finds it stopped, or reloaded).
        async with self._lora_restart_lock:
            if path not in self._loaded_lora_paths:
                await self.restart_for_loras()

    async def _wait_ready(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)
        except asyncio.TimeoutError as e:
            msg = f"llama-server did not become ready within {timeout:.0f}s"
            if self._state in (STATE_SPAWNING, STATE_LOADING):
                # The load is abandoned: tear the process down and land in
                # ERROR rather than leaving a zombie LOADING (its /health
                # probe cancelled, the process alive) that wait_loaded /
                # wait_idle would wait out for the full load timeout.
                logger.error("%s; stopping it", msg)
                self._last_error = msg
                await self._stop()
                self._set_state(STATE_ERROR, error=msg)
            raise TimeoutError(msg) from e
        if self._state == STATE_READY:
            return
        if self._ready_seen and self.swapped_out and self._state == STATE_STOPPED:
            # Loaded, then evicted for the other role before this waiter
            # resumed: the start succeeded; the next request re-ensures.
            logger.info("VLM %s loaded and was swapped out at once", self._model_id)
            return
        if self._state != STATE_READY:
            raise RuntimeError(
                f"llama-server ended in state {self._state}: "
                f"{self._last_error or 'no error reported'}"
            )

    async def _health_probe_loop(self) -> None:
        """Poll /health until it returns 200, then flip to READY."""
        assert self._http is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 600.0
        while loop.time() < deadline:
            if self._stopping:
                return
            try:
                r = await self._http.get("/health")
                # Not READY until the adapters' server-wide scales are 0:
                # a refused zeroing is retried with the next probe.
                if r.status_code == 200 and await self._zero_lora_scales():
                    self._respawn_attempts = 0
                    self._reload_failures = 0
                    self._reload_failed_at = None
                    self._ready_seen = True
                    # Resident again; the swap grace counts from here so the
                    # requests that waited for this load run before the
                    # other role can evict it.
                    self.swapped_out = False
                    self._last_request_end = time.monotonic()
                    self._ready_event.set()
                    self._set_state(STATE_READY)
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
        if self._stopping or self._state != STATE_LOADING:
            return
        self._last_error = "llama-server /health never returned 200"
        logger.error(self._last_error)
        self._ready_event.set()
        self._set_state(STATE_ERROR, error=self._last_error)

    async def swap_model(
        self,
        new_model_id: str,
        *,
        ready_timeout: float = 300.0,
    ) -> None:
        """Tear down the current llama-server and bring up a new one.

        Caller is responsible for cancelling/draining any in-flight tagging
        jobs before calling — this method does not preserve a request queue
        across the swap.
        """
        if new_model_id == self._model_id and self._state == STATE_READY:
            return
        await self.shutdown()
        await self.start(new_model_id, wait_ready=True, ready_timeout=ready_timeout)

    async def evict(self) -> None:
        """Shut down to make room for the other role's model, remembering
        that the next request should bring this model back. The client is
        non-resident for the whole shutdown (``swapped_out`` first,
        ``_quiesced`` cleared), so a request killed by the terminate -- or
        one that starts meanwhile -- waits and re-ensures instead of hitting
        the dying server. An explicit ``shutdown()`` landing meanwhile
        clears ``swapped_out`` and wins. A client that is not resident
        (already stopped by an explicit shutdown, in error) is left alone:
        marking it ``swapped_out`` would let its next request bring it
        back behind that shutdown's back."""
        if self._state not in (STATE_SPAWNING, STATE_LOADING, STATE_READY):
            return
        self._evictions += 1
        self.swapped_out = True
        self._quiesced.clear()
        try:
            await self._stop()
        finally:
            self._quiesced.set()

    def _is_resident(self) -> bool:
        return (
            self._state == STATE_READY
            and not self._stopping
            and self._quiesced.is_set()
        )

    def _is_loading(self) -> bool:
        """Spawning or loading with a live /health probe. A LOADING state
        whose probe task has finished (cancelled, crashed) is abandoned,
        not in progress."""
        if self._state == STATE_SPAWNING:
            return True
        if self._state != STATE_LOADING:
            return False
        return self._health_task is None or not self._health_task.done()

    async def wait_loaded(self, timeout: float) -> bool:
        """Wait up to ``timeout`` s for a spawn / load in progress to end.
        True when it is no longer spawning or loading."""
        deadline = time.monotonic() + timeout
        while self._is_loading():
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.02)
        return True

    async def shutdown(self) -> None:
        """Explicit unload (ComfyUI, /unload, server exit): nothing brings
        the model back until a caller deliberately ensure_started()s it."""
        self.swapped_out = False
        self._explicit_stops += 1
        await self._stop()

    async def _stop(self) -> None:
        self._stopping = True
        proc = self._proc
        if proc is not None and proc.poll() is None:
            # Wrap the blocking proc.wait() calls in run_in_executor so the
            # asyncio event loop stays free during shutdown — otherwise an
            # uncooperative llama-server can freeze the entire FastAPI server
            # for up to 5s on SIGTERM (and longer if SIGKILL is needed).
            loop = asyncio.get_running_loop()
            try:
                proc.terminate()
                try:
                    await asyncio.wait_for(
                        loop.run_in_executor(None, proc.wait), timeout=5.0
                    )
                except asyncio.TimeoutError:
                    proc.kill()
                    await loop.run_in_executor(None, proc.wait)
            except Exception:
                logger.exception("error terminating llama-server")
        self._proc = None
        for t in (self._stderr_task, self._waiter_task, self._health_task):
            if t is not None and not t.done():
                t.cancel()
        self._stderr_task = None
        self._waiter_task = None
        self._health_task = None
        if self._http is not None:
            try:
                await self._http.aclose()
            except Exception:
                pass
            self._http = None
        # Wake anyone waiting for READY (a start that was in progress): they
        # see STOPPED and raise instead of waiting out the ready timeout.
        self._ready_event.set()
        self._ready_event.clear()
        self._set_state(STATE_STOPPED)

    # ---- Reader / supervisor ------------------------------------------

    async def _stderr_loop(self) -> None:
        """Drain llama-server stderr — DO NOT remove. The pipe buffer fills
        within seconds during model load and the process hangs silently
        otherwise. Mirrors InferenceClient._stderr_loop.

        Routine lines (per-request slot/health chatter, the chat-template
        dump on load, JSON metadata) go to DEBUG so a 10k-image scan doesn't
        bury the server log. Lines that look like errors are promoted to
        WARNING so they remain visible at the default level. The full ring
        buffer is still attached to crash reports by ``_wait_exit``.
        """
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        loop = asyncio.get_running_loop()
        try:
            while True:
                line = await loop.run_in_executor(None, proc.stderr.readline)
                if not line:
                    return
                text = line.decode("utf-8", errors="replace").rstrip()
                if not text:
                    continue
                self._stderr_ring.append(text)
                if len(self._stderr_ring) > self._stderr_ring_max:
                    self._stderr_ring = self._stderr_ring[-self._stderr_ring_max :]
                lower = text.lower()
                if (
                    "error" in lower
                    or "failed" in lower
                    or "fatal" in lower
                    or "abort" in lower
                ):
                    logger.warning("llama-server: %s", text)
                else:
                    logger.debug("llama-server: %s", text)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("vlm stderr drainer crashed")

    # NOTE: real-binary crash recovery is exercised by manual testing during
    # Phase 5/6 integration, not unit tests — the fake-server fixture uses
    # spawn_override which bypasses the subprocess we'd need to crash.
    async def _wait_exit(self) -> None:
        proc = self._proc
        if proc is None:
            return
        loop = asyncio.get_running_loop()
        try:
            rc = await loop.run_in_executor(None, proc.wait)
        except asyncio.CancelledError:
            return
        if self._stopping:
            return
        tail = "\n".join(self._stderr_ring[-20:])
        self._last_error = f"llama-server exited unexpectedly (rc={rc})" + (
            f": {tail[-1000:]}" if tail else ""
        )
        logger.error(self._last_error)
        self._ready_event.set()
        self._set_state(STATE_ERROR, error=self._last_error)

    # ---- In-flight tracking --------------------------------------------

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def interactive_in_flight(self) -> int:
        return max(0, self._in_flight - self._background_in_flight)

    @property
    def interactive_waiters(self) -> int:
        """Interactive callers waiting for this client to be resident."""
        return self._interactive_waiters

    @contextlib.contextmanager
    def _waiting_for_residency(self) -> Iterator[None]:
        interactive = not is_background_vlm_work()
        self._residency_waiters += 1
        self._interactive_waiters += int(interactive)
        try:
            yield
        finally:
            self._residency_waiters -= 1
            self._interactive_waiters -= int(interactive)

    @contextlib.contextmanager
    def hold(self) -> Iterator[None]:
        """Keep this client busy for background swaps across a run of
        requests (a T2I Random batch writing prompts): background work
        waits for the hold to end instead of evicting between items.
        Interactive swaps still evict after their bounded wait."""
        self._holds += 1
        token = _OWN_HOLDS.set(_OWN_HOLDS.get() + (id(self),))
        try:
            yield
        finally:
            _OWN_HOLDS.reset(token)
            self._holds -= 1
            self._last_request_end = time.monotonic()

    def busy_for_background(self, grace: float) -> bool:
        """True while background work must not evict this client: requests
        in flight or waiting for it, a hold, a spawn / load, or its last
        request ended less than ``grace`` s ago."""
        return (
            self._in_flight > 0
            or self._residency_waiters > 0
            or self._holds > 0
            or self._is_loading()
            or time.monotonic() - self._last_request_end < grace
        )

    def background_only(self) -> bool:
        """True when this client is serving background work and nothing
        else (it may be preempted: such requests are retried after an
        eviction). False while it is idle, loading, held, or serving / awaited
        by an interactive caller."""
        return (
            self._background_in_flight > 0
            and self._holds == 0
            and self._interactive_waiters == 0
            and self.interactive_in_flight == 0
            and not self._is_loading()
        )

    def _begin_request(self) -> None:
        self._in_flight += 1
        if is_background_vlm_work():
            self._background_in_flight += 1
        self._idle_event.clear()

    def _end_request(self) -> None:
        self._in_flight = max(0, self._in_flight - 1)
        if is_background_vlm_work():
            self._background_in_flight = max(0, self._background_in_flight - 1)
        self._last_request_end = time.monotonic()
        if self._in_flight == 0:
            self._idle_event.set()

    async def wait_idle(self, timeout: float, grace: float = 0.0) -> bool:
        """Wait up to ``timeout`` s until no request is in flight, the
        server is not spawning / loading (someone is about to use it), and
        the last request ended at least ``grace`` s ago (a batch between two
        items is not idle). True when idle, False on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            now = time.monotonic()
            if (
                self._in_flight == 0
                and not self._is_loading()
                and now - self._last_request_end >= grace
            ):
                return True
            if now >= deadline:
                return False
            await asyncio.sleep(min(0.02, max(0.0, deadline - now)))

    def _reload_backoff_remaining(self) -> float:
        """Seconds until a failed background reload may be tried again."""
        if self._reload_failed_at is None or self._reload_failures == 0:
            return 0.0
        idx = min(self._reload_failures, len(_RESPAWN_BACKOFF_SECONDS)) - 1
        backoff = _RESPAWN_BACKOFF_SECONDS[idx]
        return max(0.0, self._reload_failed_at + backoff - time.monotonic())

    def _note_reload_failure(self) -> None:
        self._reload_failures += 1
        self._reload_failed_at = time.monotonic()

    async def _ensure_resident(self, *, since: Optional[int] = None) -> None:
        """Bring a swapped-out model back (background re-ensure). Waits out
        an eviction in progress; gives up when an explicit shutdown landed
        after ``since`` (an ``_explicit_stops`` value captured when the
        request began; default: now). A reload that failed is not retried
        inside its backoff: the request fails fast rather than evicting
        the other role again for every attempt."""
        stops = self._explicit_stops if since is None else since
        with self._waiting_for_residency():
            await self._ensure_resident_locked(stops)

    async def _ensure_resident_locked(self, stops: int) -> None:
        await self._quiesced.wait()
        if self.retired:
            raise VlmNotReady("client retired")
        async with self._start_lock:
            if self._is_resident():
                return
            if self._explicit_stops != stops:
                raise VlmNotReady("VLM was unloaded; not bringing it back")
            remaining = self._reload_backoff_remaining()
            if remaining > 0:
                raise VlmNotReady(
                    f"VLM reload failed {self._reload_failures}x "
                    f"({self._last_error or 'no error reported'}); "
                    f"retry in {remaining:.0f}s"
                )
            model_id = self.preferred_model_id
            assert model_id is not None
            try:
                await self.start(model_id, wait_ready=True, _unless_stopped_since=stops)
            except Exception:
                if self._state != STATE_READY and self._explicit_stops == stops:
                    self._note_reload_failure()
                raise

    async def _resident_request(self, call: Callable[[], Awaitable[_T]]) -> _T:
        """Run one request, bringing the model back first when VlmRoles
        swapped this client out for the other role -- and again if it was
        swapped out while the request (or its re-ensure) ran."""
        attempt = 0
        stops = self._explicit_stops
        while True:
            epoch = self._evictions
            try:
                if (
                    self.swapped_out
                    and self.preferred_model_id
                    and not self._is_resident()
                ):
                    await self._ensure_resident(since=stops)
                    epoch = self._evictions
                    if not self._is_resident():
                        # The load reached READY and was evicted before
                        # its waiter resumed (``_ready_seen``): bring it
                        # back again rather than run against a stopped
                        # server.
                        if attempt < _EVICTION_RETRIES:
                            attempt += 1
                            continue
                        raise VlmError(
                            "VLM was swapped out again before the request "
                            f"could run ({_EVICTION_RETRIES} retries)"
                        )
                self._begin_request()
                try:
                    result = await call()
                finally:
                    self._end_request()
            except Exception:
                if self._evictions != epoch and attempt < _EVICTION_RETRIES:
                    attempt += 1
                    continue
                raise
            if not result and self._evictions != epoch and attempt < _EVICTION_RETRIES:
                attempt += 1
                continue
            return result

    # ---- Inference methods -------------------------------------------

    async def generate_tags(
        self,
        image_path: Path,
        *,
        timeout: float = 60.0,
        image_max_edge: Optional[int] = None,
    ) -> list[str]:
        """Tag a single image (see ``_generate_tags_impl``). The image is
        sent with its longest side at most ``image_max_edge`` px
        (``_IMAGE_MAX_EDGE`` when None)."""
        return await self._resident_request(
            lambda: self._generate_tags_impl(
                image_path, timeout=timeout, image_max_edge=image_max_edge
            )
        )

    @property
    def parallel_slots(self) -> Optional[int]:
        """The slots the running (or last spawned) server serves, or None
        before the first spawn."""
        return self._spec.parallel_slots if self._spec is not None else None

    async def generate_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        image_path: Optional[Path] = None,
        image_paths: Optional[Sequence[Path]] = None,
        temperature: float = 0.6,
        max_tokens: int = 250,
        timeout: float = 120.0,
        grammar: Optional[str] = None,
        lora_id: Optional[int] = None,
        lora_path: Optional[Path] = None,
    ) -> str:
        """Free-form text generation (see ``_generate_text_impl``).

        ``lora_id`` applies the adapter at that position of the running
        server's ``--lora`` list; ``lora_path`` names the adapter by file and
        is resolved to its position when the request runs (the server is
        brought back with it first when it was added after the spawn).
        Neither: the base model, with the request shape unchanged."""
        if lora_id is not None and lora_path is not None:
            raise ValueError("pass lora_id or lora_path, not both")
        if lora_path is not None:
            await self._ensure_lora(lora_path)

        return await self._resident_request(
            lambda: self._generate_text_impl(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                image_path=image_path,
                image_paths=image_paths,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=timeout,
                grammar=grammar,
                lora_id=lora_id,
                lora_path=lora_path,
            )
        )

    async def chat_stream(
        self,
        *,
        messages: Sequence[Dict[str, str]],
        image_path: Optional[Path] = None,
        temperature: float = 0.7,
        max_tokens: int = 1024,
        timeout: float = 300.0,
    ) -> AsyncIterator[Tuple[str, str]]:
        """Stream a chat completion (see ``_chat_stream_impl``). Brings a
        swapped-out model back first; a stream is not retried once begun."""
        if self.swapped_out and self.preferred_model_id and not self._is_resident():
            await self._ensure_resident()
        self._begin_request()
        try:
            async for item in self._chat_stream_impl(
                messages=messages,
                image_path=image_path,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=timeout,
            ):
                yield item
        finally:
            self._end_request()

    @property
    def explicit_stops(self) -> int:
        """Counts explicit unloads: pass a value read earlier as
        ``ensure_started(unless_stopped_since=...)``."""
        return self._explicit_stops

    @contextlib.asynccontextmanager
    async def forward_chat(self, body: Dict[str, Any]) -> AsyncIterator[httpx.Response]:
        """Send an external tool's chat completion body and yield the open
        response, unread (``backend/api/llm_proxy.py``). The request counts
        as in flight until the block ends, so a role swap or an adapter
        restart waits for it. An error status is yielded, not raised;
        transport failures raise ``VlmError``. Never retried.

        ``lora`` is always this client's own (every adapter at 0): the
        caller must not see whichever adapters the writer has loaded."""
        if self.swapped_out and self.preferred_model_id and not self._is_resident():
            await self._ensure_resident()
        self._begin_request()
        try:
            http = self._http
            if http is None or self._state != STATE_READY:
                raise VlmNotReady(f"VlmClient not ready (state={self._state})")
            payload = {k: v for k, v in body.items() if k != "lora"}
            lora = self._lora_field(None)
            if lora is not None:
                payload["lora"] = lora
            try:
                async with http.stream(
                    "POST",
                    "/v1/chat/completions",
                    json=payload,
                    timeout=httpx.Timeout(FORWARD_READ_TIMEOUT_S, connect=10.0),
                ) as response:
                    yield response
            except httpx.HTTPError as e:
                raise VlmError(
                    f"llama-server request failed: {type(e).__name__}"
                ) from e
        finally:
            self._end_request()

    # ---- Implementations -----------------------------------------------

    async def _generate_tags_impl(
        self,
        image_path: Path,
        *,
        timeout: float = 60.0,
        image_max_edge: Optional[int] = None,
    ) -> list[str]:
        """Tag a single image. Returns a normalized, deduped tag list.

        On parse / HTTP error returns an empty list rather than raising —
        the scan loop calls this for every image and we don't want a single
        bad response to crash the batch.
        """
        from metascan.core.vlm_prompts import (
            TAGGING_GRAMMAR,
            TAGGING_SYSTEM_PROMPT,
            TAGGING_USER_PROMPT,
            parse_tags_response,
        )

        if self._http is None or self._state != STATE_READY:
            raise VlmNotReady(
                f"VlmClient not ready (state={self._state}); "
                "call ensure_started() first"
            )

        if not self.is_image_path(image_path):
            # Videos, text files, archives etc. — Qwen3-VL is image-only.
            # Returning empty here keeps the caller's success/fail accounting
            # honest: this isn't a model failure, it's an unsupported input.
            logger.debug("skipping non-image %s", image_path)
            return []

        image_b64 = await asyncio.to_thread(
            self._encode_image_b64, image_path, image_max_edge
        )
        body = {
            "messages": [
                {"role": "system", "content": TAGGING_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": TAGGING_USER_PROMPT},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"},
                        },
                    ],
                },
            ],
            "grammar": TAGGING_GRAMMAR,
            "max_tokens": 512,
            "temperature": 0.2,
        }
        # Tagging is never an adapter request: on a client that carries
        # adapters (general and writer on one model) name them all at 0.
        lora = self._lora_field(None)
        if lora is not None:
            body["lora"] = lora
        try:
            r = await self._http.post(
                "/v1/chat/completions", json=body, timeout=timeout
            )
            r.raise_for_status()
            data = r.json()
            content = data["choices"][0]["message"]["content"]
        except httpx.HTTPStatusError as e:
            # llama-server returns the real reason in the JSON body — surface
            # it so callers don't have to grep stderr for the matching
            # ``srv send_error`` line.
            detail = ""
            try:
                payload = e.response.json()
                detail = payload.get("error", {}).get("message") or str(payload)
            except Exception:
                detail = (e.response.text or "")[:300]
            logger.warning(
                "VLM tag request failed for %s: HTTP %d %s",
                image_path,
                e.response.status_code,
                detail,
            )
            return []
        except (httpx.HTTPError, KeyError, ValueError) as e:
            logger.warning("VLM tag request failed for %s: %s", image_path, e)
            return []

        tags = parse_tags_response(content)
        logger.debug("VLM tagged %s -> %d tags", image_path, len(tags))
        return tags

    async def _generate_text_impl(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        image_path: Optional[Path] = None,
        image_paths: Optional[Sequence[Path]] = None,
        temperature: float = 0.6,
        max_tokens: int = 250,
        timeout: float = 120.0,
        grammar: Optional[str] = None,
        lora_id: Optional[int] = None,
        lora_path: Optional[Path] = None,
    ) -> str:
        """Free-form text generation (image-grounded or text-only).

        Sends a single chat completion to llama-server. Unlike
        :meth:`generate_tags`, this raises :class:`VlmError` on failure rather
        than swallowing it — playground / API callers want to surface errors
        to the user instead of silently returning empty.

        Pass at most one of ``image_path`` (a single image) or
        ``image_paths`` (zero or more images) — passing both raises
        ``ValueError``. Each path is base64-encoded as JPEG and attached as
        its own ``image_url`` part, in the order given, after a single text
        part — so the prompt can refer to "the first image", "the second
        image", and so on. ``image_path=X`` is exactly equivalent to
        ``image_paths=[X]``. When neither is given (or ``image_paths`` is
        empty), the request is text-only — Qwen3-VL handles text-only
        inference fine, no model swap is needed.

        ``grammar``, when given, is transported exactly like
        :meth:`generate_tags` does — a top-level ``"grammar"`` key in the
        request body — to GBNF-constrain the response.
        """
        if self._http is None or self._state != STATE_READY:
            raise VlmNotReady(
                f"VlmClient not ready (state={self._state}); "
                "call ensure_started() first"
            )

        if image_path is not None and image_paths is not None:
            raise ValueError("pass image_path or image_paths, not both")
        paths: List[Path] = (
            [image_path] if image_path is not None else list(image_paths or [])
        )
        user_content: Any
        if paths:
            for p in paths:
                if not self.is_image_path(p):
                    raise VlmError(f"unsupported image type: {p.suffix}")
            parts: List[Dict[str, Any]] = [{"type": "text", "text": user_prompt}]
            for p in paths:
                image_b64 = await asyncio.to_thread(self._encode_image_b64, p)
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{image_b64}",
                        },
                    }
                )
            user_content = parts
        else:
            user_content = user_prompt

        body = {
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if grammar is not None:
            body["grammar"] = grammar
        # The server that answers and the adapter's position in ITS --lora
        # list are read together, right before the POST: the image encoding
        # above awaited, and a restart may have happened meanwhile.
        http = self._http
        if http is None or self._state != STATE_READY:
            raise VlmNotReady(f"VlmClient not ready (state={self._state})")
        if lora_path is not None:
            lora_id = self.lora_position(lora_path)
            if lora_id is None:
                raise AdapterNotLoadedError(
                    f"adapter {Path(lora_path).parent.name} is not loaded"
                )
        lora = self._lora_field(lora_id)
        if lora is not None:
            body["lora"] = lora
        try:
            r = await http.post("/v1/chat/completions", json=body, timeout=timeout)
            r.raise_for_status()
            data = r.json()
            content = data["choices"][0]["message"]["content"]
        except httpx.HTTPStatusError as e:
            detail = ""
            try:
                payload = e.response.json()
                detail = payload.get("error", {}).get("message") or str(payload)
            except Exception:
                detail = (e.response.text or "")[:300]
            raise VlmError(
                f"llama-server returned HTTP {e.response.status_code}: {detail}"
            ) from e
        except (httpx.HTTPError, KeyError, ValueError) as e:
            raise VlmError(_request_failed(e, timeout)) from e
        return str(content).strip()

    async def _chat_stream_impl(
        self,
        *,
        messages: Sequence[Dict[str, str]],
        image_path: Optional[Path] = None,
        temperature: float = 0.7,
        max_tokens: int = 1024,
        timeout: float = 300.0,
    ) -> AsyncIterator[Tuple[str, str]]:
        """Stream a multi-turn chat completion from llama-server.

        ``messages`` is an OpenAI-style list of ``{"role", "content"}``
        dicts (roles ``system`` / ``user`` / ``assistant``), already in
        order. When ``image_path`` is given, the image is attached to the
        FIRST user message only — llama-server is stateless, so the whole
        history (image included) is resent on every turn, and attaching
        it once keeps the vision-token cost to a single image no matter
        how long the conversation runs.

        Yields ``(kind, text)`` tuples where ``kind`` is ``"content"``
        for answer tokens or ``"reasoning"`` for thinking tokens (only
        emitted by reasoning-enabled models). Raises :class:`VlmError`
        on transport / HTTP failures, like :meth:`generate_text`.

        Used by the chat window (``backend/api/chat.py``). Separate from
        :meth:`generate_text` so the single-shot prompt pipelines keep
        their exact request shape.
        """
        if self._http is None or self._state != STATE_READY:
            raise VlmNotReady(
                f"VlmClient not ready (state={self._state}); "
                "call ensure_started() first"
            )
        if image_path is not None and not self.is_image_path(image_path):
            raise VlmError(f"unsupported image type: {image_path.suffix}")

        out_messages: List[Dict[str, Any]] = []
        image_attached = False
        for m in messages:
            role = m["role"]
            content: Any = m["content"]
            if image_path is not None and role == "user" and not image_attached:
                image_b64 = await asyncio.to_thread(self._encode_image_b64, image_path)
                content = [
                    {"type": "text", "text": m["content"]},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"},
                    },
                ]
                image_attached = True
            out_messages.append({"role": role, "content": content})

        body: Dict[str, Any] = {
            "messages": out_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
        }
        lora = self._lora_field(None)
        if lora is not None:
            body["lora"] = lora
        http = self._http
        try:
            async with http.stream(
                "POST", "/v1/chat/completions", json=body, timeout=timeout
            ) as r:
                if r.status_code >= 400:
                    raw = (await r.aread()).decode("utf-8", "replace")
                    detail = raw[:300]
                    try:
                        payload = json.loads(raw)
                        detail = payload.get("error", {}).get("message") or detail
                    except (ValueError, AttributeError):
                        pass
                    raise VlmError(
                        f"llama-server returned HTTP {r.status_code}: {detail}"
                    )
                async for line in r.aiter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:") :].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    if isinstance(chunk, dict) and chunk.get("error"):
                        err = chunk["error"]
                        msg = err.get("message") if isinstance(err, dict) else err
                        raise VlmError(f"llama-server error: {msg}")
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    reasoning = delta.get("reasoning_content")
                    if reasoning:
                        yield ("reasoning", str(reasoning))
                    text = delta.get("content")
                    if text:
                        yield ("content", str(text))
        except httpx.HTTPError as e:
            raise VlmError(_request_failed(e, timeout)) from e

    # Cap the longest edge sent to the VLM. Qwen3-VL's vision encoder emits
    # roughly (W*H)/(28*28) tokens per image plane × n_deepstack_layers; a
    # 2K SDXL render at full res can exceed 8K context. 1024px keeps tagging
    # accuracy high (the model isn't reading fine print) while comfortably
    # fitting the per-slot context budget set in ``_build_command``
    # (``--ctx-size`` is divided across ``--parallel`` slots — see that
    # method for the math).
    _IMAGE_MAX_EDGE = 1024
    _IMAGE_JPEG_QUALITY = 85

    # Extensions the VLM will accept. Anything else (videos, text, archives)
    # short-circuits ``generate_tags`` with an empty result rather than
    # forwarding raw bytes to the model where they'd either 400 or worse.
    _SUPPORTED_IMAGE_EXTS = frozenset(
        {
            ".jpg",
            ".jpeg",
            ".png",
            ".webp",
            ".gif",
            ".bmp",
            ".tif",
            ".tiff",
            ".heic",
            ".heif",
            ".avif",
        }
    )

    @classmethod
    def is_image_path(cls, path: Path) -> bool:
        return path.suffix.lower() in cls._SUPPORTED_IMAGE_EXTS

    @classmethod
    def _encode_image_b64(cls, path: Path, max_edge: Optional[int] = None) -> str:
        """Resize + base64-encode an image for inline submission to llama-server.

        Reads with Pillow (so HEIC/AVIF/WebP all work via the project's
        existing decoders), downscales to ``max_edge`` (``_IMAGE_MAX_EDGE``
        when None), and re-encodes
        as JPEG. Animated/multi-frame inputs collapse to the first frame.
        """
        import base64
        import io

        from PIL import Image

        with Image.open(path) as im:
            im.load()
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            w, h = im.size
            limit = max_edge or cls._IMAGE_MAX_EDGE
            longest = max(w, h)
            if longest > limit:
                scale = limit / longest
                im = im.resize(
                    (int(w * scale), int(h * scale)), Image.Resampling.LANCZOS
                )
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=cls._IMAGE_JPEG_QUALITY)
        return base64.b64encode(buf.getvalue()).decode("ascii")


__all__ = [
    "AdapterLoadingError",
    "AdapterNotLoadedError",
    "VlmClient",
    "VlmError",
    "STATE_IDLE",
    "STATE_SPAWNING",
    "STATE_LOADING",
    "STATE_READY",
    "STATE_ERROR",
    "STATE_STOPPED",
]
