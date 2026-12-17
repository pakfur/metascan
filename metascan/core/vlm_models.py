"""Registry of VLM GGUF variants supported by metascan (Qwen3-VL Abliterated
+ Qwen3.8 Abliterated).

Each entry pins a HuggingFace repo + GGUF filename that ships an Abliterated
remix at the chosen quantization. The repos can be overridden at runtime via
``config.models.vlm_repos.<model_id>`` for users who want a different
remix — but the GGUF/mmproj filenames must match. The legacy key
``config.models.qwen3vl_repos.<model_id>`` is still honored by the loader
in ``setup_models.py``.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class VlmModelSpec:
    """Static metadata for one VLM GGUF variant.

    Field units:
      - ``approx_vram_gb`` / ``min_vram_gb``: gigabytes (GB).
      - ``parallel_slots``: integer count passed to llama-server's
        ``--parallel`` flag.
      - ``hf_repo``: HuggingFace repo id; can be overridden at runtime
        via ``config.models.vlm_repos.<model_id>`` (legacy
        ``qwen3vl_repos`` also honored).

    Filename fields:
      - ``gguf_filename``: identical upstream + local (each repo's GGUF
        is uniquely named, so no collision on disk).
      - ``mmproj_filename``: the LOCAL filename. Model-specific (e.g.
        ``mmproj-qwen3vl-4b-F16.gguf``) so multiple VLM weights can
        coexist under ``data/models/vlm/`` without clobbering.
      - ``mmproj_repo_filename``: the filename inside the HF repo. All
        noctrex requantizations name it ``mmproj-F16.gguf``; the
        downloader renames on write to the local form.
      - ``ctx_size``: TOTAL --ctx-size budget, split across
        ``parallel_slots`` (each slot sees ctx_size / parallel_slots).
      - ``extra_args``: extra llama-server argv appended verbatim
        (KV-cache quant, reasoning control, …).
      - ``cuda_gate_vram_gb``: CUDA availability floor for feature_gates;
        None means "use min_vram_gb".
      - ``writer_allowed``: False keeps the model out of the prompt-writer
        role (T2I / I2V prompt writing). Fine-tune adapters build on the
        writer model, so it must be one they can target.
      - ``hf_train_repo``: the HF safetensors repo the GGUF was quantized
        from -- the weights writer LoRA training runs on (the GGUF repo's
        ``base_model``). None for models adapters are never trained on.
      - ``large_vram_slots`` / ``large_vram_extra_gb``: on a CUDA GPU with
        at least ``LARGE_VRAM_GB``, serve this many slots (each keeping its
        per-slot context), which costs this much more VRAM; see
        ``serving_spec``. None keeps ``parallel_slots`` everywhere.
    """

    model_id: str
    display_name: str
    hf_repo: str
    gguf_filename: str
    mmproj_filename: str
    quant: str
    approx_vram_gb: float
    min_vram_gb: float
    parallel_slots: int
    ctx_size: int = 32768
    extra_args: tuple[str, ...] = ()
    cuda_gate_vram_gb: Optional[float] = None
    mmproj_repo_filename: str = "mmproj-F16.gguf"
    writer_allowed: bool = True
    hf_train_repo: Optional[str] = None
    large_vram_slots: Optional[int] = None
    large_vram_extra_gb: float = 0.0


# The prompt-writer role's default model (taste learning: adapters are
# trained on it, so the base writer baseline must be measured with it).
WRITER_DEFAULT_MODEL = "qwen3vl-8b"


# Source weights for the qwen3vl-* entries live under the ``huihui-ai``
# namespace as safetensors; noctrex publishes consistent GGUF
# requantizations of the four sizes we target. Verified May 2026. A user
# override via ``config.models.vlm_repos.<model_id>`` (legacy
# ``qwen3vl_repos`` also honored) can replace the repo for any id (drop-in
# remix expected to keep matching filenames). The 27B entry (qwen38-27b)
# ships from chimingw's OrcaRouter GGUF repo instead, with its mmproj
# nested under an ``AUX/`` subdir upstream.
REGISTRY: dict[str, VlmModelSpec] = {
    "qwen3vl-2b": VlmModelSpec(
        model_id="qwen3vl-2b",
        display_name="Qwen3-VL 2B (Abliterated)",
        hf_repo="noctrex/Huihui-Qwen3-VL-2B-Instruct-abliterated-GGUF",
        gguf_filename="Huihui-Qwen3-VL-2B-Instruct-abliterated-Q4_K_M.gguf",
        mmproj_filename="mmproj-qwen3vl-2b-F16.gguf",
        quant="Q4_K_M",
        approx_vram_gb=3.5,
        min_vram_gb=3.0,
        parallel_slots=2,
    ),
    "qwen3vl-4b": VlmModelSpec(
        model_id="qwen3vl-4b",
        display_name="Qwen3-VL 4B (Abliterated)",
        hf_repo="noctrex/Huihui-Qwen3-VL-4B-Instruct-abliterated-GGUF",
        gguf_filename="Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf",
        mmproj_filename="mmproj-qwen3vl-4b-F16.gguf",
        quant="Q4_K_M",
        approx_vram_gb=6.0,
        min_vram_gb=5.0,
        parallel_slots=2,
    ),
    "qwen3vl-8b": VlmModelSpec(
        model_id="qwen3vl-8b",
        display_name="Qwen3-VL 8B (Abliterated)",
        hf_repo="noctrex/Huihui-Qwen3-VL-8B-Instruct-abliterated-GGUF",
        gguf_filename="Huihui-Qwen3-VL-8B-Instruct-abliterated-Q5_K_M.gguf",
        mmproj_filename="mmproj-qwen3vl-8b-F16.gguf",
        quant="Q5_K_M",
        approx_vram_gb=9.5,
        min_vram_gb=9.0,
        parallel_slots=4,
        cuda_gate_vram_gb=10.0,
        # The noctrex GGUF's model card base_model (confirmed Oct 2026).
        hf_train_repo="huihui-ai/Huihui-Qwen3-VL-8B-Instruct-abliterated",
    ),
    "qwen3vl-30b-a3b": VlmModelSpec(
        model_id="qwen3vl-30b-a3b",
        display_name="Qwen3-VL 30B-A3B (Abliterated, MoE)",
        hf_repo="noctrex/Huihui-Qwen3-VL-30B-A3B-Instruct-abliterated-GGUF",
        gguf_filename="Huihui-Qwen3-VL-30B-A3B-Instruct-abliterated-Q4_K_M.gguf",
        mmproj_filename="mmproj-qwen3vl-30b-a3b-F16.gguf",
        quant="Q4_K_M",
        approx_vram_gb=22.0,
        min_vram_gb=20.0,
        parallel_slots=4,
        extra_args=("--cache-type-k", "q8_0", "--cache-type-v", "q8_0"),
        cuda_gate_vram_gb=24.0,
        # Measured on an RTX 5090 (tagging, generated images): 4 -> 8 slots
        # 1.57 -> 2.10 img/s, VRAM 20.9 -> 22.5 GB.
        large_vram_slots=8,
        large_vram_extra_gb=1.6,
    ),
    "qwen38-27b": VlmModelSpec(
        model_id="qwen38-27b",
        display_name="Qwen3.8 27B (Abliterated)",
        hf_repo="chimingw/Qwen3.8-27B-Uncensored-OrcaRouter-GGUF",
        gguf_filename="Qwen3.8-27B-Uncensored-OrcaRouter-Q4_K_M.gguf",
        mmproj_filename="mmproj-qwen38-27b-F16.gguf",
        quant="Q4_K_M",
        approx_vram_gb=22.0,
        min_vram_gb=20.0,
        parallel_slots=4,
        ctx_size=65536,
        # Measured on an RTX 5090 (tagging, generated images): 4 -> 8 slots
        # 0.74 -> 0.95 img/s, VRAM 21.2 -> 25.8 GB.
        large_vram_slots=8,
        large_vram_extra_gb=4.6,
        # Hybrid Gated DeltaNet model: KV cache is ~64 KB/token (only 16 of
        # 64 layers are full attention), so 65536 ctx costs ~4 GB. Reasoning
        # MUST stay disabled: llama.cpp grammar enforcement is inactive
        # while thinking is enabled (ggml-org/llama.cpp#20345) and every
        # metascan call is grammar-constrained. Jinja chat templating is
        # default-enabled (b10456 and later), so no explicit --jinja flag is
        # needed. Requires llama.cpp >= b10450 (DeltaNet CUDA fix) — see
        # utils/llama_server.LLAMA_CPP_RELEASE.
        extra_args=("--reasoning", "off"),
        cuda_gate_vram_gb=22.0,
        mmproj_repo_filename="AUX/mmproj-Qwen3.8-27B-Uncensored-OrcaRouter-F16.gguf",
        # Tagging / chat only: never the prompt writer.
        writer_allowed=False,
    ),
}


def get_spec(model_id: str) -> VlmModelSpec:
    """Return the registry entry for ``model_id``. Raises ``KeyError``."""
    return REGISTRY[model_id]


def writer_allowed(model_id: str) -> bool:
    """True when ``model_id`` is registered and may serve the writer role."""
    spec = REGISTRY.get(model_id)
    return spec is not None and spec.writer_allowed


def writer_missing_hint(model_id: str) -> str:
    """What to tell the user when the prompt-writer model is not installed."""
    return f"prompt writer {model_id} not installed — download it in Models"


def resolve_repo(model_id: str, override: dict[str, str] | None = None) -> str:
    """Apply optional config override on top of the registry's default repo."""
    if override and model_id in override:
        return override[model_id]
    return REGISTRY[model_id].hf_repo


__all__ = [
    "VlmModelSpec",
    "REGISTRY",
    "WRITER_DEFAULT_MODEL",
    "get_spec",
    "resolve_repo",
    "writer_allowed",
    "writer_missing_hint",
]


# A CUDA GPU with at least this much VRAM serves ``large_vram_slots``.
LARGE_VRAM_GB = 30.0

# The longest side (px) of an image sent to the VLM for tagging: the owner's
# choice (``models.tag_image_max_edge``). Measured on an RTX 5090, 8 slots:
# 1024 -> 512 px is 1.7x (27B) to 2.5x (30B-A3B) the images per second; a
# smaller image may tag fine detail worse.
TAG_IMAGE_MAX_EDGES = (512, 640, 768, 896, 1024)
TAG_IMAGE_MAX_EDGE_DEFAULT = 1024


def serving_spec(spec: VlmModelSpec, vram_gb: Optional[float]) -> VlmModelSpec:
    """``spec`` as llama-server serves it on a GPU with ``vram_gb`` of CUDA
    VRAM (None: unknown, or not CUDA): with ``large_vram_slots`` slots on a
    large GPU -- ``ctx_size`` grown to keep each slot's context, and
    ``approx_vram_gb`` by what they cost -- else unchanged."""
    slots = spec.large_vram_slots
    if slots is None or vram_gb is None or vram_gb < LARGE_VRAM_GB:
        return spec
    if slots <= spec.parallel_slots:
        return spec
    return dataclasses.replace(
        spec,
        parallel_slots=slots,
        ctx_size=spec.ctx_size // spec.parallel_slots * slots,
        approx_vram_gb=spec.approx_vram_gb + spec.large_vram_extra_gb,
    )


def detected_cuda_vram_gb() -> Optional[float]:
    """This machine's CUDA VRAM in GB, or None (no CUDA, or detection
    failed). ``detect_hardware`` is cached."""
    try:
        from metascan.core.hardware import detect_hardware

        cuda = getattr(detect_hardware(), "cuda", None)
        return float(cuda.vram_gb) if cuda is not None else None
    except Exception:
        return None
