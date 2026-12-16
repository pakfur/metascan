"""ObsSplat video upscaling for ComfyUI, run in a worker process.

Wraps https://github.com/latrixlabs/obs-splat (the ``obs-splat`` package must
be installed in ComfyUI's Python). Upstream's own nodes run the model inside
ComfyUI, which needs Triton 3.8; this ComfyUI's torch is paired with an older
Triton, so the model runs in ``obssplat_worker.py`` with the Triton bundled in
``_triton38`` instead, and ComfyUI's own stays untouched.

One node, ``ObsSplatVideoUpscaleIsolated``: frames in, frames out. ``scale`` is
a float (wire a ``PrimitiveFloat`` into it) and is met with ObsSplat's
nearest model scale (2, 4, 6 or 8) at or above it, then resized down to the
exact size; ``max_size`` caps the output's long edge (0 = no limit) without
going below the source size.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import uuid

import numpy as np
import torch
import torch.nn.functional as F

import comfy.model_management as mm
import comfy.utils
import folder_paths

HERE = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.join(HERE, "obssplat_worker.py")
MODEL_SCALES = (2, 4, 6, 8)
STDERR_TAIL = 60


def _default_weights() -> str:
    return os.path.join(folder_paths.models_dir, "obssplat", "obssplat.safetensors")


def plan_size(height: int, width: int, scale: float, max_size: int) -> tuple[int, int, int]:
    """(model scale, output height, output width) for a source and the requested scale.

    The factor is the requested scale, lowered so the long edge fits
    ``max_size`` (when > 0) but never below 1 (the source size). The model runs
    at the smallest of its scales that reaches it, and the result is resized
    down to the exact size. Output edges are even, as H.264 needs.
    """
    factor = max(float(scale), 1.0)
    if max_size and max_size > 0:
        factor = min(factor, max_size / max(height, width))
    factor = max(factor, 1.0)
    model_scale = next((s for s in MODEL_SCALES if s >= factor - 1e-6), MODEL_SCALES[-1])
    factor = min(factor, float(model_scale))
    out_h = max(2, int(height * factor) // 2 * 2)
    out_w = max(2, int(width * factor) // 2 * 2)
    return model_scale, out_h, out_w


class ObsSplatVideoUpscaleIsolated:
    CATEGORY = "video/ObsSplat"
    RETURN_TYPES = ("IMAGE", "INT")
    RETURN_NAMES = ("images", "frame_count")
    FUNCTION = "run"

    @classmethod
    def INPUT_TYPES(cls) -> dict:
        return {
            "required": {
                "images": ("IMAGE",),
                "scale": ("FLOAT", {"default": 2.0, "min": 1.0, "max": 8.0, "step": 0.25}),
                "max_size": ("INT", {"default": 0, "min": 0, "max": 16384, "step": 16}),
            },
            "optional": {
                "weights_path": ("STRING", {"default": ""}),
                "time_scale": ("INT", {"default": 1, "min": 1, "max": 8, "step": 1}),
                "exposure": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 1.0, "step": 0.05}),
                "scene_cut": (["auto", "on", "off"], {"default": "auto"}),
                "tile": ("INT", {"default": 448, "min": 64, "max": 2048, "step": 16}),
                "overlap": ("INT", {"default": 32, "min": 0, "max": 256, "step": 8}),
                "halo": ("INT", {"default": 16, "min": 0, "max": 128, "step": 4}),
            },
        }

    def run(
        self,
        images: torch.Tensor,
        scale: float,
        max_size: int,
        weights_path: str = "",
        time_scale: int = 1,
        exposure: float = 0.0,
        scene_cut: str = "auto",
        tile: int = 448,
        overlap: int = 32,
        halo: int = 16,
    ) -> tuple[torch.Tensor, int]:
        if images.ndim != 4 or images.shape[-1] < 3:
            raise ValueError(f"expected IMAGE [T, H, W, 3], got {tuple(images.shape)}")
        t, h, w = int(images.shape[0]), int(images.shape[1]), int(images.shape[2])
        if t < 2:
            raise ValueError("ObsSplat needs at least 2 frames")
        model_scale, out_h, out_w = plan_size(h, w, scale, max_size)
        weights = weights_path.strip() or _default_weights()
        if not os.path.isfile(weights):
            raise FileNotFoundError(
                f"ObsSplat weights not found at {weights}: run `obssplat download -o {weights}`"
            )

        # The worker needs the GPU to itself.
        mm.unload_all_models()
        mm.soft_empty_cache()

        tmp_dir = os.path.join(folder_paths.get_temp_directory(), "obssplat")
        os.makedirs(tmp_dir, exist_ok=True)
        stem = os.path.join(tmp_dir, uuid.uuid4().hex)
        in_path, out_path, params_path = f"{stem}_in.npy", f"{stem}_out.npy", f"{stem}.json"
        try:
            rgb = images[..., :3].float().clamp(0, 1).mul(255).add(0.5).floor().to(torch.uint8)
            np.save(in_path, rgb.cpu().numpy())
            del rgb
            with open(params_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "weights": weights,
                        "scale": model_scale,
                        "time_scale": int(time_scale),
                        "exposure": float(exposure),
                        "scene_cut": scene_cut,
                        "tile": int(tile),
                        "overlap": int(overlap),
                        "halo": int(halo),
                    },
                    fh,
                )
            print(
                f"[ObsSplat] {t} frames {w}x{h}: model x{model_scale}, output {out_w}x{out_h}",
                flush=True,
            )
            self._run_worker(in_path, out_path, params_path, (t - 1) * int(time_scale) + 1)
            frames = np.load(out_path, mmap_mode="r")
            out = torch.from_numpy(np.array(frames)).float().div_(255.0)
            del frames
        finally:
            for p in (in_path, out_path, params_path):
                try:
                    os.remove(p)
                except OSError:
                    pass

        if (out.shape[1], out.shape[2]) != (out_h, out_w):
            resized = []
            for i in range(0, out.shape[0], 8):
                part = out[i : i + 8].permute(0, 3, 1, 2)
                part = F.interpolate(part, size=(out_h, out_w), mode="bicubic", antialias=True)
                resized.append(part.clamp_(0, 1).permute(0, 2, 3, 1))
            out = torch.cat(resized, 0)
        return (out, int(out.shape[0]))

    @staticmethod
    def _run_worker(in_path: str, out_path: str, params_path: str, total: int) -> None:
        env = dict(os.environ)
        env["PYTHONNOUSERSITE"] = "1"
        # ComfyUI sets the cudaMallocAsync allocator in its environment; under
        # it ObsSplat's CUDA graphs abort the worker (c10 AbortHandler, exit 3).
        for name in ("PYTORCH_CUDA_ALLOC_CONF", "PYTORCH_ALLOC_CONF"):
            env.pop(name, None)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            [sys.executable, "-s", WORKER, in_path, out_path, params_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=HERE,
            creationflags=flags,
        )
        bar = comfy.utils.ProgressBar(total)
        err_tail: list[str] = []
        # Progress is handed to the node's own thread: ComfyUI's progress hook
        # raises (and clears) a pending interrupt, which on a reader thread
        # would kill that thread and leave the worker running.
        progress = {"done": 0, "total": total}

        def read_stdout() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("PROGRESS "):
                    try:
                        done, of = (int(x) for x in line.split()[1:3])
                    except ValueError:
                        continue
                    progress["done"], progress["total"] = done, of
                elif line:
                    print(f"[ObsSplat] {line}", flush=True)

        def read_stderr() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                err_tail.append(line.rstrip())
                del err_tail[:-STDERR_TAIL]

        readers = [threading.Thread(target=f, daemon=True) for f in (read_stdout, read_stderr)]
        for r in readers:
            r.start()
        shown = -1
        try:
            while proc.poll() is None:
                # Raises InterruptProcessingException on Stop; the except
                # below then kills the worker.
                mm.throw_exception_if_processing_interrupted()
                if progress["done"] != shown:
                    shown = progress["done"]
                    bar.update_absolute(shown, progress["total"])
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            raise
        for r in readers:
            r.join(timeout=5)
        if proc.returncode != 0:
            tail = "\n".join(line for line in err_tail if "pynvml" not in line)
            raise RuntimeError(f"ObsSplat worker failed (exit {proc.returncode}):\n{tail}")


NODE_CLASS_MAPPINGS = {"ObsSplatVideoUpscaleIsolated": ObsSplatVideoUpscaleIsolated}
NODE_DISPLAY_NAME_MAPPINGS = {
    "ObsSplatVideoUpscaleIsolated": "ObsSplat Video Upscale (isolated Triton)"
}
