"""The GPU meter: live samples and ComfyUI's unload button
(``backend/services/gpu_monitor.py``)."""

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException

from backend.services.gpu_monitor import GpuMonitor, UnloadRefused

router = APIRouter(prefix="/api/gpu", tags=["gpu"])

_monitor: Optional[GpuMonitor] = None


def set_gpu_monitor(monitor: Optional[GpuMonitor]) -> None:
    """Install the monitor (FastAPI lifespan). None clears it."""
    global _monitor
    _monitor = monitor


def _require_monitor() -> GpuMonitor:
    if _monitor is None:
        raise HTTPException(status_code=503, detail="GPU monitor is not running")
    return _monitor


@router.get("")
async def gpu_state() -> Dict[str, Any]:
    return _require_monitor().state()


@router.post("/unload-comfy")
async def unload_comfy() -> Dict[str, str]:
    """Ask ComfyUI to let go of its models; 409 while it renders."""
    try:
        await _require_monitor().unload_comfy()
    except UnloadRefused as exc:
        raise HTTPException(status_code=409, detail={"code": exc.code})
    return {"status": "unloaded"}
