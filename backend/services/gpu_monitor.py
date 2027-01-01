"""The header's GPU meter: what the language model and ComfyUI do with the GPU.

One loop samples every ``INTERVAL_S`` while somebody looks (an open tab) or a
language model is answering, and publishes each sample (WS channel ``gpu``,
event ``sample``). Numbers only: no prompt, answer, file name or path.

**Squeezed.** Windows does not refuse a model that does not fit: it moves part
of it to system memory, and the model then runs some fifteen times slower.
Spilled memory alone does not mean that -- with GPU memory free, only parts
the model is not using stay out (measured: 1.5 GB out, 5 GB free, full speed;
3.7 GB out, 1 GB free, 10 tokens/s). So squeezed is *spilled and the GPU full*.
GPU load says nothing: it reads 94 % either way.

A squeezed model with a request waiting on it gets its memory back: an idle
ComfyUI is asked to unload what it kept. ``VlmRoles`` asks before a model
loads; this covers ComfyUI taking memory afterwards.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence
from urllib.parse import urlparse

from metascan.core.gpu_guard import gpu_reserved
from metascan.core.gpu_stats import (
    GpuReading,
    ProcessVram,
    ProcessVramReader,
    listening_pid,
    read_gpu,
)
from metascan.core.vlm_client import LlmCounters
from metascan.core.vlm_models import REGISTRY

logger = logging.getLogger(__name__)

INTERVAL_S = 2.0
# Five minutes for the panel's graph.
HISTORY_LEN = 150

SQUEEZED_SPILL_GB = 1.0
SQUEEZED_FREE_GB = 1.5
# One sample can catch memory on the move.
SQUEEZED_SAMPLES = 2

# ComfyUI is asked again at most this often, and only for this much.
UNLOAD_COOLDOWN_S = 60.0
UNLOAD_WORTH_GB = 1.0
# A ComfyUI that does not answer is tried again after this.
COMFY_RETRY_S = 15.0

_LOADING = ("spawning", "loading")


class UnloadRefused(RuntimeError):
    """ComfyUI was not asked to unload. ``code``: comfy_busy /
    comfy_unreachable."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Probe:
    """One blocking look at the GPU."""

    gpu: Optional[GpuReading]
    processes: Dict[int, ProcessVram]


@dataclass
class _Meter:
    """The last counters of one llama-server, to measure its speed from."""

    pid: Optional[int]
    at: float
    counters: LlmCounters


def _speed(before: _Meter, now: float, counters: LlmCounters) -> Optional[float]:
    """Tokens per second since ``before``: everything written over the time
    passed while requests ran throughout, else the speed of the requests that
    came and went in between. None when nothing was written."""
    elapsed = now - before.at
    old = before.counters
    wrote = counters.tokens - old.tokens
    if old.busy and counters.busy and wrote > 0 and elapsed > 0:
        return wrote / elapsed
    done = counters.done_tokens - old.done_tokens
    seconds = counters.done_seconds - old.done_seconds
    return done / seconds if done > 0 and seconds > 0 else None


def _sum(values: Sequence[Optional[float]]) -> Optional[float]:
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _rounded(value: Optional[float], digits: int = 2) -> Optional[float]:
    return None if value is None else round(value, digits)


class GpuMonitor:
    def __init__(
        self,
        *,
        get_vlms: Callable[[], Sequence[Any]],
        comfy: Any,
        publish: Callable[[Dict[str, Any]], None],
        watched: Callable[[], bool],
        auto_unload: bool,
        probe: Optional[Callable[[], Probe]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._get_vlms = get_vlms
        self._comfy = comfy
        self._publish = publish
        self._watched = watched
        self._auto_unload = auto_unload
        self._vram = ProcessVramReader()
        self._probe = probe or self._read
        self._clock = clock

        self._task: Optional[asyncio.Task[None]] = None
        self._unload_task: Optional[asyncio.Task[None]] = None
        self._sample_lock = asyncio.Lock()
        self._unload_lock = asyncio.Lock()
        self._meters: Dict[int, _Meter] = {}
        self._last_speed: Optional[float] = None
        self._squeezed_for = 0
        self._unload_after = float("-inf")
        self._comfy_after = float("-inf")
        self._comfy_pid: Optional[int] = None
        self._latest: Optional[Dict[str, Any]] = None
        self._history: Deque[Dict[str, Any]] = deque(maxlen=HISTORY_LEN)

    # ---- lifecycle -----------------------------------------------------

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="gpu-monitor")

    async def aclose(self) -> None:
        for task in (self._task, self._unload_task):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self._task = self._unload_task = None
        self._vram.close()

    async def _loop(self) -> None:
        failed = False
        while True:
            await asyncio.sleep(INTERVAL_S)
            try:
                if self._watched() or any(c.in_flight for c in self._get_vlms()):
                    await self.sample()
                failed = False
            except Exception:
                if not failed:
                    logger.exception("GPU sample failed")
                failed = True

    # ---- reading -------------------------------------------------------

    def state(self) -> Dict[str, Any]:
        return {
            "interval_s": INTERVAL_S,
            "sample": self._latest,
            "history": list(self._history),
        }

    def _read(self) -> Probe:
        """Blocking: runs in a worker thread."""
        processes = self._vram.read()
        if self._comfy_pid not in processes:
            self._comfy_pid = self._find_comfy()
        return Probe(read_gpu(), processes)

    def _find_comfy(self) -> Optional[int]:
        url = urlparse(self._comfy.base_url)
        if url.hostname not in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
            return None
        return listening_pid(url.port or 80)

    async def sample(self) -> Dict[str, Any]:
        """Take one sample, publish it, and help a squeezed model."""
        async with self._sample_lock:
            clients = list(self._get_vlms())
            probe, comfy_queue, counters = await asyncio.gather(
                asyncio.to_thread(self._probe),
                self._comfy_queue(),
                asyncio.gather(*(c.counters() for c in clients)),
            )
            llm = self._llm(clients, counters, probe.processes)
            comfy = self._comfy_part(comfy_queue, probe.processes)
            squeezed = self._squeezed(llm, probe.gpu)
            sample = {
                "at": time.time(),
                "status": self._status(llm, comfy, squeezed),
                "squeezed": squeezed,
                "gpu": self._gpu_part(probe.gpu),
                "llm": llm,
                "comfy": comfy,
            }
            self._latest = sample
            self._history.append(
                {
                    "at": sample["at"],
                    "tokens_per_s": llm["tokens_per_s"],
                    "squeezed": squeezed,
                }
            )
        self._publish(sample)
        if squeezed and llm["requests"]:
            self._relieve(comfy)
        return sample

    async def _comfy_queue(self) -> Optional[int]:
        if self._clock() < self._comfy_after:
            return None
        remaining: Optional[int] = await self._comfy.queue_remaining()
        if remaining is None:
            self._comfy_after = self._clock() + COMFY_RETRY_S
        return remaining

    def _llm(
        self,
        clients: Sequence[Any],
        counters: Sequence[Optional[LlmCounters]],
        processes: Dict[int, ProcessVram],
    ) -> Dict[str, Any]:
        now = self._clock()
        loading = [c for c in clients if c.state in _LOADING]
        ready = [c for c in clients if c.state == "ready"]
        speeds: List[Optional[float]] = []
        meters: Dict[int, _Meter] = {}
        for client, read in zip(clients, counters):
            before = self._meters.get(id(client))
            if read is None:
                # Too busy to answer: measure across the gap next time.
                if before is not None and before.pid == client.pid:
                    meters[id(client)] = before
                continue
            if before is not None and before.pid == client.pid:
                speeds.append(_speed(before, now, read))
            meters[id(client)] = _Meter(client.pid, now, read)
        self._meters = meters
        speed = _sum(speeds)
        if speed is not None:
            self._last_speed = speed

        known = [c for c in counters if c is not None]
        writing = any(c.busy > c.reading for c in known)
        # ``in_flight`` also counts requests waiting for a free slot.
        requests = sum(
            max(c.in_flight, read.busy if read is not None else 0)
            for c, read in zip(clients, counters)
            if c.state == "ready"
        )
        if loading:
            state = "loading"
        elif not ready:
            state = "off"
        elif writing or speed is not None:
            state = "writing"
        else:
            state = "reading" if requests else "idle"
        held = [processes[c.pid] for c in clients if c.pid in processes]
        return {
            "state": state,
            "models": [_model_name(c.model_id) for c in loading or ready],
            "requests": requests,
            "tokens_per_s": _rounded(speed, 1),
            "last_tokens_per_s": _rounded(self._last_speed, 1),
            "vram_gb": _rounded(_sum([p.vram_gb for p in held])),
            "spilled_gb": _rounded(_sum([p.spilled_gb for p in held])),
        }

    def _comfy_part(
        self, queue: Optional[int], processes: Dict[int, ProcessVram]
    ) -> Dict[str, Any]:
        mine = processes.get(self._comfy_pid) if self._comfy_pid else None
        return {
            "reachable": queue is not None,
            # It can be too busy to answer while it renders for us.
            "busy": queue > 0 if queue is not None else self._comfy.has_active_jobs(),
            "queue": queue,
            "vram_gb": _rounded(mine.vram_gb) if mine is not None else None,
        }

    @staticmethod
    def _gpu_part(gpu: Optional[GpuReading]) -> Optional[Dict[str, Any]]:
        if gpu is None:
            return None
        return {
            "name": gpu.name,
            "total_gb": _rounded(gpu.total_gb),
            "used_gb": _rounded(gpu.used_gb),
            "free_gb": _rounded(gpu.free_gb),
            "load_pct": gpu.load_pct,
            "temp_c": gpu.temp_c,
            "power_w": _rounded(gpu.power_w, 0),
            "power_limit_w": _rounded(gpu.power_limit_w, 0),
        }

    def _squeezed(self, llm: Dict[str, Any], gpu: Optional[GpuReading]) -> bool:
        now = (
            llm["state"] not in ("off", "loading")
            and gpu is not None
            and (llm["spilled_gb"] or 0) >= SQUEEZED_SPILL_GB
            and gpu.free_gb < SQUEEZED_FREE_GB
        )
        self._squeezed_for = self._squeezed_for + 1 if now else 0
        return self._squeezed_for >= SQUEEZED_SAMPLES

    @staticmethod
    def _status(llm: Dict[str, Any], comfy: Dict[str, Any], squeezed: bool) -> str:
        """The one thing the pill says."""
        if gpu_reserved():
            return "training"
        # An idle model pushed out by a running render is as it should be.
        if squeezed and (llm["requests"] or not comfy["busy"]):
            return "squeezed"
        if llm["state"] in ("loading", "writing", "reading"):
            return str(llm["state"])
        return "rendering" if comfy["busy"] else str(llm["state"])

    # ---- giving memory back ----------------------------------------------

    def _relieve(self, comfy: Dict[str, Any]) -> None:
        held = comfy["vram_gb"]
        if (
            not self._auto_unload
            or comfy["busy"]
            or not comfy["reachable"]
            or (held is not None and held < UNLOAD_WORTH_GB)
            or self._clock() < self._unload_after
            or self._unload_lock.locked()
        ):
            return
        self._unload_after = self._clock() + UNLOAD_COOLDOWN_S
        logger.info("The language model is short of VRAM: asking ComfyUI to unload")
        self._unload_task = asyncio.create_task(
            self._unload_quietly(), name="gpu-monitor-unload"
        )

    async def _unload_quietly(self) -> None:
        try:
            await self.unload_comfy()
        except UnloadRefused as exc:
            logger.info("ComfyUI kept its models: %s", exc.code)
        except Exception:
            logger.exception("Could not unload ComfyUI's models")

    async def unload_comfy(self) -> None:
        """Ask an idle ComfyUI to unload its models, and wait until it did.
        Raises ``UnloadRefused``."""
        async with self._unload_lock:
            if await self._comfy.queue_remaining(timeout_s=3.0) is None:
                raise UnloadRefused("comfy_unreachable")
            if not await self._comfy.free_memory_if_idle():
                raise UnloadRefused("comfy_busy")


def _model_name(model_id: Optional[str]) -> str:
    spec = REGISTRY.get(model_id or "")
    # "Qwen4 35B-A3B (Abliterated, MoE, Q4)" -> "Qwen4 35B-A3B"
    return spec.display_name.split(" (")[0] if spec else (model_id or "")
