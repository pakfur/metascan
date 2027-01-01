"""Live GPU readings for the header's GPU meter: the card as a whole, and how
much of it single processes hold.

Everything here blocks for some milliseconds: call it off the event loop.
Nothing raises; what cannot be read is None (no NVIDIA GPU, macOS).
"""

from __future__ import annotations

import ctypes
import logging
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_MIB_PER_GB = 1024.0
_GB = 1024.0**3


@dataclass(frozen=True)
class GpuReading:
    """The first NVIDIA GPU right now. ``used_gb`` counts every program."""

    name: str
    total_gb: float
    used_gb: float
    free_gb: float
    load_pct: Optional[float]
    temp_c: Optional[float]
    power_w: Optional[float]
    power_limit_w: Optional[float]


@dataclass(frozen=True)
class ProcessVram:
    """One process's GPU memory. ``spilled_gb`` is what Windows keeps for it in
    system memory (None: this OS does not say)."""

    vram_gb: float
    spilled_gb: Optional[float]


def _nvidia_smi(query: str) -> Optional[List[List[str]]]:
    try:
        proc = subprocess.run(
            ["nvidia-smi", query, "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if proc.returncode != 0:
        return None
    return [
        [cell.strip() for cell in line.split(",")]
        for line in proc.stdout.splitlines()
        if line.strip()
    ]


def _number(text: str) -> Optional[float]:
    try:
        return float(text)
    except ValueError:  # "[N/A]"
        return None


def read_gpu() -> Optional[GpuReading]:
    rows = _nvidia_smi(
        "--query-gpu=name,memory.total,memory.free,utilization.gpu,"
        "temperature.gpu,power.draw,enforced.power.limit"
    )
    if not rows or len(rows[0]) != 7:
        return None
    name, *cells = rows[0]
    total, free, load, temp, power, limit = (_number(c) for c in cells)
    if total is None or free is None:
        return None
    return GpuReading(
        name=name,
        total_gb=total / _MIB_PER_GB,
        used_gb=(total - free) / _MIB_PER_GB,
        free_gb=free / _MIB_PER_GB,
        load_pct=load,
        temp_c=temp,
        power_w=power,
        power_limit_w=limit,
    )


def listening_pid(port: int) -> Optional[int]:
    """The local process that listens on ``port``."""
    try:
        import psutil

        for conn in psutil.net_connections(kind="tcp"):
            if (
                conn.status == psutil.CONN_LISTEN
                and conn.laddr
                and conn.laddr.port == port
                and conn.pid
            ):
                return int(conn.pid)
    except Exception:  # psutil missing, or the OS refuses
        return None
    return None


class ProcessVramReader:
    """GPU memory per process id.

    Windows: the "GPU Process Memory" performance counters, the only source
    there (NVIDIA's own tools report N/A) and the only one that tells what was
    pushed out to system memory. Elsewhere: ``nvidia-smi``.
    """

    def __init__(self) -> None:
        self._pdh: Optional[_PdhQuery] = None
        self._pdh_failed = False

    def read(self) -> Dict[int, ProcessVram]:
        if sys.platform == "win32":
            return self._read_windows()
        out: Dict[int, ProcessVram] = {}
        for row in _nvidia_smi("--query-compute-apps=pid,used_memory") or []:
            used = _number(row[1]) if len(row) == 2 else None
            if used is not None and row[0].isdigit():
                out[int(row[0])] = ProcessVram(used / _MIB_PER_GB, None)
        return out

    def _read_windows(self) -> Dict[int, ProcessVram]:
        if self._pdh_failed:
            return {}
        try:
            if self._pdh is None:
                self._pdh = _PdhQuery(
                    (
                        r"\GPU Process Memory(*)\Dedicated Usage",
                        r"\GPU Process Memory(*)\Shared Usage",
                    )
                )
            dedicated, shared = (_by_pid(v) for v in self._pdh.collect())
        except Exception as exc:
            logger.warning("No per-process GPU memory: %s", type(exc).__name__)
            self.close()
            self._pdh_failed = True
            return {}
        return {
            pid: ProcessVram(used / _GB, shared.get(pid, 0) / _GB)
            for pid, used in dedicated.items()
        }

    def close(self) -> None:
        if self._pdh is not None:
            self._pdh.close()
            self._pdh = None


def _by_pid(instances: List[Any]) -> Dict[int, int]:
    """Sum ``("pid_57752_luid_0x..._phys_0", bytes)`` pairs by process."""
    out: Dict[int, int] = {}
    for name, value in instances:
        parts = str(name).split("_")
        if len(parts) > 1 and parts[0] == "pid" and parts[1].isdigit():
            pid = int(parts[1])
            out[pid] = out.get(pid, 0) + int(value)
    return out


class _CounterValue(ctypes.Structure):
    _fields_ = [("status", ctypes.c_uint32), ("large", ctypes.c_int64)]


class _CounterItem(ctypes.Structure):
    _fields_ = [("name", ctypes.c_wchar_p), ("value", _CounterValue)]


_PDH_FMT_LARGE = 0x400
_PDH_MORE_DATA = 0x800007D2
# No process uses the GPU, or the collected sample has no value yet.
_PDH_EMPTY = (0x800007D5, 0xC0000BC6)


class _PdhQuery:
    """A few wildcard performance counters, read together."""

    def __init__(self, paths: Any) -> None:
        self._dll: Any = getattr(ctypes, "WinDLL")("pdh")
        self._query = ctypes.c_void_p()
        self._check(self._dll.PdhOpenQueryW(None, None, ctypes.byref(self._query)))
        self._counters: List[ctypes.c_void_p] = []
        try:
            for path in paths:
                counter = ctypes.c_void_p()
                self._check(
                    self._dll.PdhAddEnglishCounterW(
                        self._query, ctypes.c_wchar_p(path), None, ctypes.byref(counter)
                    )
                )
                self._counters.append(counter)
        except OSError:
            self.close()
            raise

    @staticmethod
    def _check(code: int) -> int:
        code &= 0xFFFFFFFF
        if code:
            raise OSError(f"PDH error 0x{code:08X}")
        return code

    def collect(self) -> List[List[Any]]:
        code = self._dll.PdhCollectQueryData(self._query) & 0xFFFFFFFF
        if code in _PDH_EMPTY:
            return [[] for _ in self._counters]
        self._check(code)
        return [self._values(c) for c in self._counters]

    def _values(self, counter: ctypes.c_void_p) -> List[Any]:
        size, count = ctypes.c_uint32(0), ctypes.c_uint32(0)
        buf: Any = None
        # The list can grow between the two calls: ask again then.
        for _ in range(4):
            code = (
                self._dll.PdhGetFormattedCounterArrayW(
                    counter,
                    _PDH_FMT_LARGE,
                    ctypes.byref(size),
                    ctypes.byref(count),
                    buf,
                )
                & 0xFFFFFFFF
            )
            if code == _PDH_MORE_DATA:
                buf = ctypes.create_string_buffer(size.value)
                continue
            if code in _PDH_EMPTY or buf is None:
                return []
            self._check(code)
            items = ctypes.cast(buf, ctypes.POINTER(_CounterItem))
            return [
                (items[i].name, items[i].value.large)
                for i in range(count.value)
                if items[i].value.status in (0, 1)
            ]
        return []

    def close(self) -> None:
        if self._query:
            self._dll.PdhCloseQuery(self._query)
            self._query = ctypes.c_void_p()
