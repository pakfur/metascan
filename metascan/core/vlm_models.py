"""Registry of VLM GGUF variants supported by metascan: Qwen4 35B-A3B
Abliterated for 22 GB of VRAM and up, Qwen3-VL Abliterated 2B / 4B / 8B
below that, and two retired large models (Qwen3-VL 30B-A3B, Qwen3.8 27B).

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
from pathlib import Path
from typing import Callable, Optional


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
        role (T2I / I2V prompt writing). Writer adapters are trained on
        ``ADAPTER_BASE_MODEL`` (``writer_adapters``) only: a writer on any
        other model writes Base prompts and serves no adapter.
      - ``hf_train_repo``: the HF safetensors repo the GGUF was quantized
        from -- the weights writer LoRA training runs on (the GGUF repo's
        ``base_model``). None for models adapters are never trained on.
      - ``large_vram_slots`` / ``large_vram_extra_gb``: on a CUDA GPU with
        at least ``LARGE_VRAM_GB``, serve this many slots (each keeping its
        per-slot context), which costs this much more VRAM; see
        ``serving_spec``. None keeps ``parallel_slots`` everywhere.
      - ``extra_files``: more files from ``hf_repo``, stored under the same
        name (a split GGUF's later shards: llama.cpp finds them beside the
        first one by name). Downloaded, counted and deleted with the model,
        and the model is installed only when every one is present.
      - ``min_ram_gb``: system RAM the model needs (Qwen4 keeps its 11.5 GB
        per-layer embedding table in RAM); None = no RAM floor. Compared
        with ``RAM_REPORT_SLACK_GB`` of slack, since a 32 GB machine
        reports a little less.
      - ``retired`` / ``replaced_by``: a retired model is never recommended
        or offered in the role pickers; a role configured with it moves to
        the first ``replaced_by`` model that is installed and available on
        this host, and keeps the retired one until then (tagging never
        stops). Its Models row is delete-only.
      - ``kv_kb_per_token``: VRAM (KiB) each token of context costs, what a
        larger context (``serving_spec``) is charged. The Qwen3-VL values are
        layers x KV heads x head size x 2 x bytes per value; Qwen4's is
        measured.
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
    extra_files: tuple[str, ...] = ()
    min_ram_gb: Optional[float] = None
    retired: bool = False
    replaced_by: tuple[str, ...] = ()
    kv_kb_per_token: float = 144.0

    def repo_files(self) -> tuple[tuple[str, str], ...]:
        """(filename in the repo, local filename) for every weight file."""
        return (
            (self.gguf_filename, self.gguf_filename),
            *((f, f) for f in self.extra_files),
            (self.mmproj_repo_filename, self.mmproj_filename),
        )

    def local_files(self) -> tuple[str, ...]:
        """Every weight file's local name (GGUF shards, then the mmproj)."""
        return tuple(local for _, local in self.repo_files())

    def weights_present(self, vlm_dir: Path) -> bool:
        """True when every weight file is in ``vlm_dir``."""
        return all((vlm_dir / name).exists() for name in self.local_files())


# The prompt-writer role's default model (taste learning: adapters are
# trained on it, so the base writer baseline must be measured with it).
WRITER_DEFAULT_MODEL = "qwen3vl-8b"


# The Qwen4 entries, best first: a retired model's role moves to the first
# one that is installed and available on this host.
QWEN4_IDS = ("qwen4-35b-a3b-q4", "qwen4-35b-a3b-q3")
QWEN4_REPO = "Qwara/Qwen4-35B-A3B-Unsloth-abliterated-GGUF"
QWEN4_ARGS = ("--reasoning", "off", "--lazy-mode", "off")
# A machine with N GB of RAM reports a little less (32 GB -> ~31.8 GiB).
RAM_REPORT_SLACK_GB = 2.0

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
        kv_kb_per_token=112.0,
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
        kv_kb_per_token=51.0,
        retired=True,
        replaced_by=QWEN4_IDS,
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
        kv_kb_per_token=64.0,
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
        retired=True,
        replaced_by=QWEN4_IDS,
    ),
    # Qwen4 35B-A3B (MoE, 3B active) Abliterated, Unsloth UD quants split in
    # two: shard 1 is the model, shard 2 the 11.5 GB per-layer embedding
    # table (``per_layer_token_embd``, the same in every quant's shard 2).
    # Measured on an RTX 5090 with llama.cpp b13418
    # (docs/superpowers/specs/2026-12-qwen4-spike-results.md): 4 slots tag as
    # fast as 8 (per-token CPU work caps the total), so no large_vram_slots.
    # ``--lazy-mode off`` keeps the table in RAM: read on demand from a hard
    # disk it made tagging 3.6x slower. Reasoning MUST stay off: grammar
    # enforcement is inactive while thinking (ggml-org/llama.cpp#20345).
    # Offloading experts to the CPU (12 / 16 GB cards) ran 3-4x slower than
    # qwen3vl-8b, so Qwen4 is offered from 22 GB up only. Needs llama.cpp
    # >= b12969 (qwen4exp).
    "qwen4-35b-a3b-q4": VlmModelSpec(
        model_id="qwen4-35b-a3b-q4",
        display_name="Qwen4 35B-A3B (Abliterated, MoE, Q4)",
        hf_repo=QWEN4_REPO,
        gguf_filename="Qwen4-35B-A3B-UD-Q4_K_M-abliterated-00001-of-00002.gguf",
        extra_files=("Qwen4-35B-A3B-UD-Q4_K_M-abliterated-00002-of-00002.gguf",),
        mmproj_filename="mmproj-qwen4-35b-a3b-q4-F16.gguf",
        quant="UD-Q4_K_M",
        # Measured peak 24.7 GB at 4 slots, 32k context.
        approx_vram_gb=25.0,
        min_vram_gb=25.0,
        cuda_gate_vram_gb=30.0,
        min_ram_gb=32.0,
        parallel_slots=4,
        extra_args=QWEN4_ARGS,
        # 32k -> 128k total context: 26.6 -> 29.1 GB (RTX 5090, b13418).
        kv_kb_per_token=26.0,
        # A base-only prompt writer: adapters are trained on qwen3vl-8b.
    ),
    "qwen4-35b-a3b-q3": VlmModelSpec(
        model_id="qwen4-35b-a3b-q3",
        display_name="Qwen4 35B-A3B (Abliterated, MoE, Q3)",
        hf_repo=QWEN4_REPO,
        gguf_filename="Qwen4-35B-A3B-UD-Q3_K_XL-abliterated-00001-of-00002.gguf",
        extra_files=("Qwen4-35B-A3B-UD-Q3_K_XL-abliterated-00002-of-00002.gguf",),
        mmproj_filename="mmproj-qwen4-35b-a3b-q3-F16.gguf",
        quant="UD-Q3_K_XL",
        # Measured peak 20.8 GB at 4 slots, 32k context.
        approx_vram_gb=21.0,
        min_vram_gb=21.0,
        cuda_gate_vram_gb=22.0,
        min_ram_gb=32.0,
        parallel_slots=4,
        extra_args=QWEN4_ARGS,
        # 32k -> 128k total context: 26.6 -> 29.1 GB (RTX 5090, b13418).
        kv_kb_per_token=26.0,
        # A base-only prompt writer: adapters are trained on qwen3vl-8b.
    ),
}


def get_spec(model_id: str) -> VlmModelSpec:
    """Return the registry entry for ``model_id``. Raises ``KeyError``."""
    return REGISTRY[model_id]


def writer_allowed(model_id: str) -> bool:
    """True when ``model_id`` is registered and may serve the writer role."""
    spec = REGISTRY.get(model_id)
    return spec is not None and spec.writer_allowed


def replacement_for(
    model_id: Optional[str], usable: Callable[[str], bool]
) -> Optional[str]:
    """``model_id``, or the first of a retired model's ``replaced_by`` that
    ``usable`` (installed and available here) accepts. A retired model
    with no usable replacement is kept, so tagging never stops."""
    spec = REGISTRY.get(model_id) if model_id is not None else None
    if spec is None or not spec.retired:
        return model_id
    for candidate in spec.replaced_by:
        if candidate in REGISTRY and usable(candidate):
            return candidate
    return model_id


def is_retired(model_id: str) -> bool:
    spec = REGISTRY.get(model_id)
    return spec is not None and spec.retired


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
    "QWEN4_IDS",
    "RAM_REPORT_SLACK_GB",
    "get_spec",
    "is_retired",
    "replacement_for",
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


# The context sizes (tokens per request) the owner may raise a model to
# (``models.context_per_request``), and the VRAM kept free when one is applied.
CONTEXT_CHOICES = (16384, 32768, 65536)
CONTEXT_HEADROOM_GB = 2.0


def slot_context(spec: VlmModelSpec) -> int:
    """The context (tokens) one request gets: the total is split by slot."""
    return spec.ctx_size // spec.parallel_slots


def serving_spec(
    spec: VlmModelSpec, vram_gb: Optional[float], context: Optional[int] = None
) -> VlmModelSpec:
    """``spec`` as llama-server serves it on a GPU with ``vram_gb`` of CUDA
    VRAM (None: unknown, or not CUDA): with ``large_vram_slots`` slots on a
    large GPU -- ``ctx_size`` grown to keep each slot's context, and
    ``approx_vram_gb`` by what they cost -- else unchanged.

    ``context`` asks for that many tokens per request. The largest of
    ``CONTEXT_CHOICES`` up to it that fits the GPU is served, never less than
    the model's own; unknown VRAM keeps the model's own."""
    served = _with_slots(spec, vram_gb)
    if context is None or vram_gb is None:
        return served
    for tokens in sorted(CONTEXT_CHOICES, reverse=True):
        if slot_context(served) < tokens <= context:
            total = tokens * served.parallel_slots
            extra = (total - served.ctx_size) * served.kv_kb_per_token / 1024**2
            if served.approx_vram_gb + extra <= vram_gb - CONTEXT_HEADROOM_GB:
                return dataclasses.replace(
                    served,
                    ctx_size=total,
                    approx_vram_gb=served.approx_vram_gb + extra,
                )
    return served


def _with_slots(spec: VlmModelSpec, vram_gb: Optional[float]) -> VlmModelSpec:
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
