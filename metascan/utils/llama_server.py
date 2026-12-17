"""Path resolver + release-asset picker for the bundled llama-server binary.

The binary is downloaded once at install time (or on first VLM use) by
``setup_models.py`` from the ``ggml-org/llama.cpp`` GitHub releases (the repo
was transferred from ``ggerganov/llama.cpp`` in 2025; the old URL still
redirects but the new path is canonical). This module is the single source of
truth for "where the binary lives" and "which upstream asset matches the
current host."

Note on Linux+CUDA: upstream does not ship a Linux CUDA prebuilt — only
Vulkan and CPU. A Linux host with an NVIDIA card therefore falls back to the
Vulkan build when a real Vulkan device is detected, else CPU. Users who want
CUDA acceleration on Linux must build llama.cpp from source.
"""

from __future__ import annotations

import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from metascan.core.hardware import HardwareReport, detect_hardware
from metascan.utils.app_paths import get_global_data_dir

# Pinned upstream release. Bump only deliberately — model compatibility and
# command-line flags evolve between releases. b13418 (2026-12-17) is pinned
# for Qwen4 (``qwen4exp``, first supported in b12969; v1.2.0's Qwen4 fixes
# are in it). Floors it keeps: Qwen3.8's Gated DeltaNet CUDA kernels were
# broken before ≈b10450 (models load and silently emit corrupted tokens,
# ggml-org/llama.cpp discussion #27164). Measured on b13418: Qwen3-VL 8B /
# 30B-A3B and Qwen3.8 27B tag correctly, the flags metascan passes are
# unchanged, and ``--lora-init-without-apply`` still leaves adapters at 1.0
# (``VlmClient._zero_lora_scales``). Linux/macOS assets are ``.tar.gz`` and
# Windows stays ``.zip`` — ``setup_models._ensure_target`` handles both.
# A bump re-downloads the bundled binary: its ``RELEASE_MARKER`` no longer
# matches (``bundled_binary_stale``).
LLAMA_CPP_RELEASE = "b13418"

# Written beside the bundled binary after a download: the release it came
# from. No marker (a binary from before markers existed) counts as stale.
RELEASE_MARKER = ".metascan-release"

# One of the DLLs in the Windows CUDA runtime archive, so a downloader can tell
# whether the archive is already unpacked next to llama-server.exe.
CUDA_RUNTIME_DLL = "cudart64_12.dll"


def binary_filename() -> str:
    """Platform-correct filename of the llama-server executable."""
    rpt = detect_hardware()
    if rpt.os == "Windows":
        return "llama-server.exe"
    return "llama-server"


def binary_path() -> Path:
    """Absolute path to the installed llama-server binary.

    A user-built binary at ``data/bin/local/<name>`` takes precedence over
    the bundled binary downloaded from the upstream release. This is the
    escape hatch for hosts where the upstream prebuilt either doesn't
    exist (Linux + CUDA) or doesn't include the accelerator the user
    wants. ``scripts/build_llama_server.sh`` populates that directory.

    Because ``_vlm_status_rows`` and the bundle downloader both check
    ``binary_path().exists()``, the override naturally suppresses the
    bundled-asset download — see ``docs/build-llama-server.md``.
    """
    local = local_binary_path()
    if local.exists():
        return local
    return bundled_binary_path()


def bundled_binary_path() -> Path:
    """Where the downloaded upstream binary lives (``data/bin/<name>``)."""
    return get_global_data_dir() / "bin" / binary_filename()


def local_binary_path() -> Path:
    """Where a user-built override lives (``data/bin/local/<name>``)."""
    return get_global_data_dir() / "bin" / "local" / binary_filename()


def installed_release() -> Optional[str]:
    """The release the bundled binary was downloaded from, per its marker;
    None when there is no marker (or no binary)."""
    marker = bundled_binary_path().parent / RELEASE_MARKER
    try:
        text = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def write_release_marker(release: str = LLAMA_CPP_RELEASE) -> None:
    """Record that the bundled binary now comes from ``release``."""
    marker = bundled_binary_path().parent / RELEASE_MARKER
    marker.write_text(release + "\n", encoding="utf-8")


def bundled_binary_stale() -> bool:
    """True when the bundled binary is the one in use and it is not from the
    pinned release (an older marker, or none: downloaded before markers).
    A user-built override is never "stale" here: see
    :func:`local_override_outdated`."""
    if local_binary_path().exists():
        return False
    if not bundled_binary_path().exists():
        return False
    return installed_release() != LLAMA_CPP_RELEASE


def release_number(release: str) -> Optional[int]:
    """``"b13418"`` -> 13418; None for anything else."""
    m = re.fullmatch(r"b(\d+)", release.strip())
    return int(m.group(1)) if m else None


_VERSION_BUILD = re.compile(r"\(build (\d+)")


@lru_cache(maxsize=8)
def _probe_build(path: str, mtime_ns: int) -> Optional[int]:
    """Run ``<binary> --version`` once per file version and read its build
    number (llama.cpp prints e.g. ``version: 1.2.0-dev (build 13418, ...)``
    on stderr). None when it cannot be run or read."""
    del mtime_ns  # cache key only: a rebuilt binary is probed again
    try:
        proc = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    m = _VERSION_BUILD.search((proc.stdout or "") + (proc.stderr or ""))
    return int(m.group(1)) if m else None


def local_override_build() -> Optional[int]:
    """The build number of the user-built override, or None (no override,
    or its version could not be read)."""
    local = local_binary_path()
    try:
        mtime = local.stat().st_mtime_ns
    except OSError:
        return None
    return _probe_build(str(local), mtime)


def local_override_outdated() -> bool:
    """True when a user-built override is older than the pinned release.
    It still takes precedence (it is the user's), so the Models tab and the
    log say to rebuild it. Unknown versions are not flagged."""
    build = local_override_build()
    pinned = release_number(LLAMA_CPP_RELEASE)
    return build is not None and pinned is not None and build < pinned


def runtime_status() -> Dict[str, Any]:
    """What the Models tab shows about the llama.cpp runtime."""
    local = local_binary_path().exists()
    status: Dict[str, Any] = {
        "release": LLAMA_CPP_RELEASE,
        "local_override": local,
        "installed_release": None,
        "update_available": False,
        "warning": "",
    }
    if local:
        build = local_override_build()
        status["installed_release"] = f"b{build}" if build is not None else None
        if local_override_outdated():
            status["warning"] = (
                f"Your own llama-server build (b{build}) is older than "
                f"{LLAMA_CPP_RELEASE}, the release Metascan is tested with. "
                "Rebuild it with scripts/build_llama_server.sh, or remove "
                "data/bin/local to use the downloaded build."
            )
        return status
    status["installed_release"] = installed_release()
    if bundled_binary_stale():
        status["update_available"] = True
        status["warning"] = (
            f"llama.cpp {LLAMA_CPP_RELEASE} is available "
            f"(installed: {status['installed_release'] or 'an older build'}). "
            "Download updates the runtime; the model files stay."
        )
    return status


def pick_release_asset(report: HardwareReport) -> str:
    """Return the upstream release-asset filename matching ``report``.

    Picks the most-accelerated build that upstream actually publishes:
    CUDA > Vulkan > CPU on Windows; Vulkan > CPU on Linux (no Linux CUDA
    prebuilt exists upstream); Metal-bundled arm64 build on macOS arm64.
    """
    rel = LLAMA_CPP_RELEASE
    if report.os == "Darwin":
        if report.machine != "arm64":
            # Upstream does publish a macOS x64 build (e.g.
            # llama-b13418-bin-macos-x64.tar.gz) — metascan simply doesn't
            # support Intel Mac as a target, so this stays a hard error.
            raise NotImplementedError(
                "macOS Intel (x86_64) is not supported by metascan; only "
                "macOS arm64 is supported."
            )
        return f"llama-{rel}-bin-macos-arm64.tar.gz"
    if report.os == "Windows":
        if report.cuda is not None:
            # b13418 ships both cu12.4 and cu13.5 (x64) Windows CUDA
            # variants; we pin 12.4 for broader driver compatibility.
            return f"llama-{rel}-bin-win-cuda-12.4-x64.zip"
        if report.vulkan and report.vulkan.has_real_device:
            return f"llama-{rel}-bin-win-vulkan-x64.zip"
        return f"llama-{rel}-bin-win-cpu-x64.zip"
    # Linux: no upstream CUDA prebuilt — Vulkan first, then CPU.
    if report.vulkan and report.vulkan.has_real_device:
        return f"llama-{rel}-bin-ubuntu-vulkan-x64.tar.gz"
    return f"llama-{rel}-bin-ubuntu-x64.tar.gz"


def cuda_runtime_asset(report: HardwareReport) -> Optional[str]:
    """The archive of CUDA DLLs a Windows CUDA build needs beside it, or None.

    Upstream ships them apart from the binary, and without them llama-server
    starts but lists no GPU. The name carries no build number, and its CUDA
    version must stay the one ``pick_release_asset`` chose.
    """
    if report.os == "Windows" and report.cuda is not None:
        return "cudart-llama-bin-win-cuda-12.4-x64.zip"
    return None


def release_url(asset: str) -> str:
    """GitHub releases download URL for the given asset filename."""
    return (
        f"https://github.com/ggml-org/llama.cpp/releases/download/"
        f"{LLAMA_CPP_RELEASE}/{asset}"
    )


__all__ = [
    "binary_filename",
    "binary_path",
    "bundled_binary_path",
    "bundled_binary_stale",
    "installed_release",
    "local_binary_path",
    "local_override_build",
    "local_override_outdated",
    "release_number",
    "runtime_status",
    "write_release_marker",
    "RELEASE_MARKER",
    "CUDA_RUNTIME_DLL",
    "cuda_runtime_asset",
    "pick_release_asset",
    "release_url",
    "LLAMA_CPP_RELEASE",
]
