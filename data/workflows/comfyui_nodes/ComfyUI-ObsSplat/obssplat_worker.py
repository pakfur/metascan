"""ObsSplat inference in its own process, with the Triton build ObsSplat needs.

ComfyUI's own Triton (3.6 here, tied to its torch) cannot compile ObsSplat's
kernels, which target Triton 3.8. This script puts the Triton bundled in
``_triton38`` ahead of the site-packages one, so only this process uses it and
the rest of ComfyUI keeps its own.

Usage: python obssplat_worker.py <in.npy> <out.npy> <params.json>

``in.npy`` holds ``[T, H, W, 3]`` uint8 RGB frames. ``out.npy`` receives the
upscaled frames, written chunk by chunk as they arrive. Progress goes to
stdout as ``PROGRESS <done> <total>`` lines; errors go to stderr.
"""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TRITON_DIR = os.path.join(HERE, "_triton38")


def _use_bundled_triton() -> None:
    sys.path.insert(0, TRITON_DIR)
    # Triton finds its C compiler through site-packages unless told otherwise,
    # and the older bundled tcc cannot read the long-path form 3.8 passes it.
    os.environ["CC"] = os.path.join(TRITON_DIR, "triton", "runtime", "tcc", "tcc.exe")
    os.environ.setdefault("TRITON_CACHE_DIR", os.path.join(HERE, "_triton_cache"))


def main(in_path: str, out_path: str, params_path: str) -> int:
    _use_bundled_triton()

    import numpy as np
    import obssplat
    import triton

    with open(params_path, encoding="utf-8") as fh:
        params = json.load(fh)

    frames = np.load(in_path, mmap_mode="r")
    t = int(frames.shape[0])
    time_scale = int(params.get("time_scale", 1))
    total = (t - 1) * time_scale + 1
    print(f"INFO triton {triton.__version__}, {t} frames in, {total} out", flush=True)

    model = obssplat.load_model(params["weights"], device="cuda")
    exposure = float(params.get("exposure") or 0.0)
    scene_cut = params.get("scene_cut", "auto")
    cut_arg = "auto" if scene_cut == "auto" else (scene_cut == "on")

    out = None
    done = 0
    for chunk in obssplat.upscale_stream(
        model,
        (np.asarray(f) for f in frames),
        scale=int(params["scale"]),
        time_scale=time_scale,
        exposure=exposure if exposure > 0.0 else None,
        tile=int(params.get("tile", 448)),
        overlap=int(params.get("overlap", 32)),
        halo=int(params.get("halo", 16)),
        scene_cut=cut_arg,
    ):
        chunk = np.asarray(chunk)
        if out is None:
            out = np.lib.format.open_memmap(
                out_path, mode="w+", dtype=np.uint8, shape=(total, *chunk.shape[1:])
            )
        n = min(len(chunk), total - done)
        out[done : done + n] = chunk[:n]
        done += n
        print(f"PROGRESS {done} {total}", flush=True)
    if out is None:
        print("ObsSplat produced no frames", file=sys.stderr)
        return 1
    out.flush()
    del out
    if done != total:
        print(f"ObsSplat produced {done} frames, expected {total}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 4:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    sys.exit(main(*sys.argv[1:]))
