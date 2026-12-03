"""Embedding manager for image/video similarity features.

Manages CLIP model loading, perceptual hashing, and FAISS vector indexing
for duplicate detection, content search, and similarity search.
"""

import json
import logging
import os
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np
from PIL import Image, ImageOps

from metascan.utils.heic import register_heif_opener
from metascan.utils.replace_file import replace_file

register_heif_opener()

logger = logging.getLogger(__name__)

# CLIP model registry - users select based on VRAM availability
CLIP_MODELS: Dict[str, Dict[str, Any]] = {
    "small": {
        "name": "ViT-B-16",
        "pretrained": "openai",
        "embedding_dim": 512,
        "vram_mb": 600,
        "description": "ViT-B/16 (fastest, ~600MB VRAM)",
    },
    "medium": {
        "name": "ViT-L-14",
        "pretrained": "openai",
        "embedding_dim": 768,
        "vram_mb": 1800,
        "description": "ViT-L/14 (balanced, ~1.8GB VRAM)",
    },
    "large": {
        "name": "ViT-H-14",
        "pretrained": "laion2b_s32b_b79k",
        "embedding_dim": 1024,
        "vram_mb": 4000,
        "description": "ViT-H/14 (best quality, ~4GB VRAM)",
    },
}

# Frames per CLIP forward pass, by device: batching keeps the GPU busy
# instead of paying a kernel launch round trip per image.
ENCODE_BATCH_FRAMES: Dict[str, int] = {"cuda": 64, "mps": 32, "cpu": 16}

# Pillow's resize shrinks by a whole factor (box reduction) until within this
# factor of the target, then resamples with Lanczos.
DOWNSIZE_REDUCING_GAP = 3.0

# Videos up to this long (seconds) have their pHash frame and keyframes
# read in one ffmpeg run that decodes the whole clip (generated clips are a
# few seconds); a longer one gets a seek per frame, which decodes only from
# the keyframe before each.
ONE_PASS_MAX_S = 30.0


@dataclass
class PreparedMedia:
    """A file decoded for CLIP on a CPU thread (``prepare_image`` /
    ``prepare_video``): its preprocessed frames (one for an image, the
    keyframes of a video, none when it could not be read) and its pHash
    when one was asked for."""

    path: str
    frames: List[Any] = field(default_factory=list)
    phash: Optional[str] = None
    # (logging level, message) for the caller to log: a decode process has
    # no log file of its own.
    notes: List[Tuple[int, str]] = field(default_factory=list)


# Heavy imports loaded lazily
_heavy_imports_done = False
_open_clip = None
_torch = None
_imagehash = None
_faiss = None


def _ensure_heavy_imports() -> None:
    """Lazily import heavy dependencies (open_clip, torch, faiss, imagehash)."""
    global _heavy_imports_done, _open_clip, _torch, _imagehash, _faiss
    if _heavy_imports_done:
        return

    import open_clip
    import torch
    import imagehash
    import faiss

    _open_clip = open_clip
    _torch = torch
    _imagehash = imagehash
    _faiss = faiss
    _heavy_imports_done = True


def _ensure_imagehash() -> None:
    """Import imagehash alone (a decode process needs no CLIP or FAISS)."""
    global _imagehash
    if _imagehash is None:
        import imagehash

        _imagehash = imagehash


def _note(notes: Optional[List[Tuple[int, str]]], level: int, message: str) -> None:
    """A message for the caller to log (``notes`` given: a decode process
    has no log file of its own), or logged here."""
    if notes is None:
        logger.log(level, message)
    else:
        notes.append((level, message))


def downsize(image: Image.Image, max_size: int = 512) -> Image.Image:
    """``image`` with its longest side at most ``max_size``.

    CLIP preprocesses to 224x224 anyway, so there's no quality benefit to
    keeping a 4096x4096 image. ``reducing_gap`` lets Pillow shrink by a
    whole factor first (a cheap box reduction), then resample the rest
    with Lanczos: much faster, and visually the same at CLIP's size.
    """
    w, h = image.size
    if max(w, h) > max_size:
        scale = max_size / max(w, h)
        image = image.resize(
            (int(w * scale), int(h * scale)),
            Image.Resampling.LANCZOS,
            reducing_gap=DOWNSIZE_REDUCING_GAP,
        )
    return image


def probe_video(
    video_path: str, notes: Optional[List[Tuple[int, str]]] = None
) -> Optional[Tuple[int, int, float]]:
    """``(width, height, duration)`` of a video's first video stream
    (duration 0 when unknown), or None when it has none or ffprobe fails."""
    from metascan.utils.ffmpeg_utils import probe_with_timeout

    probe = probe_with_timeout(video_path)
    if not probe:
        _note(notes, logging.WARNING, f"ffprobe failed for {video_path}")
        return None
    video_stream = next(
        (s for s in probe["streams"] if s["codec_type"] == "video"), None
    )
    if not video_stream:
        _note(notes, logging.WARNING, f"No video stream found in {video_path}")
        return None
    duration = float(video_stream.get("duration", 0))
    if duration <= 0:
        # Try container-level duration
        duration = float(probe.get("format", {}).get("duration", 0))
    width = int(video_stream.get("width", 224))
    height = int(video_stream.get("height", 224))
    return width, height, duration


def extract_frame(
    video_path: str,
    ts: float,
    width: int,
    height: int,
    notes: Optional[List[Tuple[int, str]]] = None,
) -> Optional[np.ndarray]:
    """The RGB frame at ``ts`` seconds, or None."""
    from metascan.utils.ffmpeg_utils import extract_frame_with_timeout

    out = extract_frame_with_timeout(video_path, ts, width, height)
    if not out:
        _note(
            notes,
            logging.DEBUG,
            f"Frame extraction returned no data at {ts:.1f}s for {video_path}",
        )
        return None
    try:
        return np.frombuffer(out, np.uint8).reshape(height, width, 3)
    except ValueError as e:
        _note(notes, logging.DEBUG, f"Frame reshape failed at {ts}s: {e}")
        return None


def keyframe_times(num_frames: int, duration: float) -> List[float]:
    """Evenly-spaced keyframe timestamps (none for an unknown duration)."""
    if duration <= 0:
        return []
    return [duration * i / (num_frames + 1) for i in range(1, num_frames + 1)]


def extract_frames(
    video_path: str,
    timestamps: List[float],
    width: int,
    height: int,
    notes: Optional[List[Tuple[int, str]]] = None,
) -> Optional[List[np.ndarray]]:
    """The frames ``extract_frame`` gives at ``timestamps`` (ascending,
    distinct), from one ffmpeg run; None when that run cannot give one
    frame per timestamp (the caller then grabs them one by one)."""
    from metascan.utils.ffmpeg_utils import extract_frames_with_timeout

    out = extract_frames_with_timeout(video_path, timestamps, width, height)
    if out is None:
        _note(
            notes,
            logging.DEBUG,
            f"One-pass frame extraction fell back to seeks for {video_path}",
        )
        return None
    return [np.frombuffer(b, np.uint8).reshape(height, width, 3) for b in out]


def keyframes(
    video_path: str,
    num_frames: int,
    width: int,
    height: int,
    duration: float,
    first: Optional[np.ndarray] = None,
    notes: Optional[List[Tuple[int, str]]] = None,
) -> List[np.ndarray]:
    """Evenly-spaced keyframes; just the first frame when the duration is
    unknown (``first``, when the caller already has it)."""
    if duration <= 0:
        if first is not None:
            return [first]
        timestamps = [0.0]
    else:
        timestamps = keyframe_times(num_frames, duration)
    frames: List[np.ndarray] = []
    for ts in timestamps:
        frame = extract_frame(video_path, ts, width, height, notes)
        if frame is not None:
            frames.append(frame)
    return frames


class MediaPreparer:
    """The CPU half of an embedding: decode a file once, take its pHash and
    preprocess its CLIP frames into numpy arrays. Holds only the CLIP
    preprocessing transform (no model), so it pickles: a decode process
    gets one through its pool's initializer. Never logs: what went wrong
    travels in ``PreparedMedia.notes`` for the caller to log.

    ``half``: frames as float16 -- lossless where the model runs under fp16
    autocast (CUDA, MPS) and half the bytes between processes."""

    def __init__(self, preprocess: Any, half: bool = False) -> None:
        self.preprocess = preprocess
        self.half = half

    def _frame(self, image: Image.Image) -> np.ndarray:
        array: np.ndarray = self.preprocess(image).numpy()
        return array.astype(np.float16) if self.half else array

    def prepare_image(self, image_path: str, want_phash: bool = False) -> PreparedMedia:
        """Decode the file once, take its pHash from the full-size image
        (exactly what ``EmbeddingManager.compute_phash`` gives, since move
        detection compares pHashes for equality), then downsize and
        preprocess it. A file that cannot be read gives no frames."""
        prepared = PreparedMedia(path=image_path)
        notes = prepared.notes
        try:
            with Image.open(image_path) as raw:
                image = ImageOps.exif_transpose(raw).convert("RGB")
        except Exception as e:
            _note(
                notes,
                logging.ERROR,
                f"Failed to compute image embedding for {image_path}: {e}",
            )
            return prepared
        if want_phash:
            try:
                _ensure_imagehash()
                assert _imagehash is not None
                prepared.phash = str(_imagehash.phash(image))
            except Exception as e:
                _note(
                    notes,
                    logging.ERROR,
                    f"Failed to compute pHash for {image_path}: {e}",
                )
        try:
            prepared.frames = [self._frame(downsize(image))]
        except Exception as e:
            _note(
                notes,
                logging.ERROR,
                f"Failed to compute image embedding for {image_path}: {e}",
            )
        return prepared

    def prepare_video(
        self, video_path: str, num_keyframes: int = 4, want_phash: bool = False
    ) -> PreparedMedia:
        """One ffprobe for the keyframes and the pHash (the first frame, as
        ``EmbeddingManager.compute_video_phash``), the keyframes
        preprocessed. A video that cannot be read gives no frames."""
        prepared = PreparedMedia(path=video_path)
        notes = prepared.notes
        try:
            probe = probe_video(video_path, notes)
            if probe is None:
                _note(
                    notes, logging.WARNING, f"No keyframes extracted from {video_path}"
                )
                return prepared
            width, height, duration = probe

            # A short video: the pHash frame and the keyframes from one
            # ffmpeg run (one process, not one per frame); else, or when
            # that run fails, a seek per frame as before.
            first: Optional[np.ndarray] = None
            frames: Optional[List[np.ndarray]] = None
            times = keyframe_times(num_keyframes, duration)
            if times and duration <= ONE_PASS_MAX_S:
                wanted = ([0.0] if want_phash else []) + times
                got = extract_frames(video_path, wanted, width, height, notes)
                if got is not None:
                    first = got[0] if want_phash else None
                    frames = got[1:] if want_phash else got
            if want_phash and frames is None:
                first = extract_frame(video_path, 0.0, width, height, notes)
            if want_phash:
                if first is not None:
                    try:
                        _ensure_imagehash()
                        assert _imagehash is not None
                        prepared.phash = str(_imagehash.phash(Image.fromarray(first)))
                    except Exception as e:
                        _note(
                            notes,
                            logging.ERROR,
                            f"Failed to compute video pHash for {video_path}: {e}",
                        )

            if frames is None:
                frames = keyframes(
                    video_path, num_keyframes, width, height, duration, first, notes
                )
            if not frames:
                _note(
                    notes, logging.WARNING, f"No keyframes extracted from {video_path}"
                )
                return prepared
            prepared.frames = [
                self._frame(Image.fromarray(frame).convert("RGB")) for frame in frames
            ]
        except Exception as e:
            _note(
                notes,
                logging.ERROR,
                f"Failed to compute video embedding for {video_path}: {e}",
            )
            prepared.frames = []
        return prepared


def log_notes(prepared: PreparedMedia, log: Optional[logging.Logger] = None) -> None:
    """Log what a ``MediaPreparer`` noted, in the caller's process."""
    for level, message in prepared.notes:
        (log or logger).log(level, message)


class EmbeddingManager:
    """Manages CLIP model loading and embedding computation."""

    def __init__(
        self,
        model_key: str = "small",
        device: str = "auto",
    ) -> None:
        self.model_key = model_key
        self.device_preference = device
        self._model = None
        self._preprocess = None
        self._tokenizer = None
        self._device: Optional[str] = None

    @property
    def model_config(self) -> Dict[str, Any]:
        """Get the configuration for the current model."""
        return CLIP_MODELS[self.model_key]

    @property
    def embedding_dim(self) -> int:
        """Get the embedding dimension for the current model."""
        return int(self.model_config["embedding_dim"])

    def _resolve_device(self) -> str:
        """Resolve the device to use for computation.

        Delegates to :func:`metascan.core.hardware.select_torch_device` so the
        same precedence (CUDA → MPS → CPU) is shared across CLIP and any
        future PyTorch path.
        """
        from metascan.core.hardware import select_torch_device

        _ensure_heavy_imports()
        assert _torch is not None

        device = select_torch_device(self.device_preference)

        logger.info(
            f"Device selection: preference={self.device_preference}, "
            f"resolved={device}, "
            f"torch={_torch.__version__}, "
            f"cuda_built={_torch.version.cuda or 'none'}"
        )

        if device == "cpu" and self.model_key in ("medium", "large"):
            logger.warning(
                f"Running {self.model_config['name']} on CPU will be very slow. "
                f"Consider using the 'small' model or a CUDA/MPS GPU. "
                f"If you have an NVIDIA GPU, ensure PyTorch is installed with "
                f"CUDA support: pip install torch --index-url "
                f"https://download.pytorch.org/whl/cu124"
            )
        return device

    def _ensure_model_loaded(self) -> None:
        """Load the CLIP model if not already loaded."""
        if self._model is not None:
            return

        _ensure_heavy_imports()
        assert _open_clip is not None and _torch is not None

        self._device = self._resolve_device()
        config = self.model_config

        logger.info(
            f"Loading CLIP model {config['name']} "
            f"(pretrained={config['pretrained']}) on {self._device}"
        )

        # Check if model weights need to be downloaded
        needs_download = self._check_model_needs_download(
            config["name"], config["pretrained"]
        )
        if needs_download:
            logger.info(
                f"Model weights not found locally — downloading "
                f"{config['name']} ({config['pretrained']}). "
                f"This may take several minutes depending on your connection."
            )

        # Enable huggingface_hub download progress logging
        self._enable_download_logging()

        # When weights are already cached, force huggingface_hub offline so it
        # skips the etag HEAD probe to huggingface.co on every load.
        prev_offline = os.environ.get("HF_HUB_OFFLINE")
        if not needs_download:
            os.environ["HF_HUB_OFFLINE"] = "1"
        try:
            self._model, _, self._preprocess = _open_clip.create_model_and_transforms(
                config["name"],
                pretrained=config["pretrained"],
                device=self._device,
            )
        finally:
            if not needs_download:
                if prev_offline is None:
                    os.environ.pop("HF_HUB_OFFLINE", None)
                else:
                    os.environ["HF_HUB_OFFLINE"] = prev_offline
        self._tokenizer = _open_clip.get_tokenizer(config["name"])
        assert self._model is not None
        self._model.eval()

        if needs_download:
            logger.info("Model download complete")
        logger.info(f"CLIP model loaded successfully on {self._device}")

    @staticmethod
    def _check_model_needs_download(
        model_name: str, pretrained: str
    ) -> bool:  # noqa: C901
        """Return True when the weights for (model_name, pretrained) are not
        available in any local cache and would be fetched from the network on
        the next load.

        Used to (a) log a user-facing download notice and (b) decide whether
        it's safe to set HF_HUB_OFFLINE during load to suppress an etag
        revalidation HEAD request.
        """
        try:
            import open_clip
        except ImportError:
            return True

        try:
            pretrained_cfg = open_clip.get_pretrained_cfg(model_name, pretrained)
        except Exception as e:
            logger.debug(f"open_clip.get_pretrained_cfg failed: {e}")
            return True

        if not pretrained_cfg:
            return True

        # HF-hosted model — check the huggingface_hub cache for any plausible
        # weights filename. open_clip has used different filenames historically
        # across model versions.
        if "hf_hub" in pretrained_cfg:
            try:
                from huggingface_hub import try_to_load_from_cache
            except ImportError:
                return True

            hf_hub = pretrained_cfg["hf_hub"]
            repo_id = hf_hub.split("@")[0] if "@" in hf_hub else hf_hub
            repo_id = repo_id.rstrip("/")
            for filename in (
                "open_clip_pytorch_model.safetensors",
                "open_clip_model.safetensors",
                "open_clip_pytorch_model.bin",
            ):
                try:
                    result = try_to_load_from_cache(repo_id, filename)
                except Exception:
                    continue
                # try_to_load_from_cache returns a str path on hit,
                # None on miss, or the sentinel _CACHED_NO_EXIST on known-missing.
                if isinstance(result, str):
                    return False
            return True

        # Legacy URL-based weights (torch.hub checkpoints dir).
        if "url" in pretrained_cfg:
            try:
                import torch

                hub_cache = Path(torch.hub.get_dir()) / "checkpoints"
                url = pretrained_cfg["url"]
                filename = url.split("/")[-1]
                if (hub_cache / filename).exists():
                    return False
            except Exception as e:
                logger.debug(f"Could not check torch hub cache: {e}")
            return True

        # Unknown source — conservatively assume download is needed so we
        # don't wrongly suppress the network check.
        return True

    @staticmethod
    def _enable_download_logging() -> None:
        """Enable verbose logging for model weight downloads."""
        try:
            # Ensure huggingface_hub download progress is visible
            hf_logger = logging.getLogger("huggingface_hub.file_download")
            if not hf_logger.handlers:
                hf_logger.setLevel(logging.INFO)
                hf_logger.addHandler(logging.StreamHandler())

            # Also enable open_clip's own download logging
            oc_logger = logging.getLogger("open_clip")
            if not oc_logger.handlers:
                oc_logger.setLevel(logging.INFO)
                oc_logger.addHandler(logging.StreamHandler())
        except Exception:
            pass

    def unload_model(self) -> None:
        """Free GPU/CPU memory by unloading the model."""
        if self._model is not None:
            _ensure_heavy_imports()
            assert _torch is not None

            del self._model
            del self._preprocess
            del self._tokenizer
            self._model = None
            self._preprocess = None
            self._tokenizer = None

            if self._device == "cuda":
                _torch.cuda.empty_cache()

            self._device = None
            logger.info("CLIP model unloaded")

    @staticmethod
    def _downsize(image: Image.Image, max_size: int = 512) -> Image.Image:
        """``downsize``."""
        return downsize(image, max_size)

    @staticmethod
    def _load_and_downsize(image_path: str, max_size: int = 512) -> Image.Image:
        """Load an image (EXIF orientation applied) and downsize it."""
        with Image.open(image_path) as raw:
            image = ImageOps.exif_transpose(raw).convert("RGB")
        return downsize(image, max_size)

    def _encode_batch_frames(self) -> int:
        """How many frames go to the model in one forward pass."""
        device = self._device or "cpu"
        for prefix, size in ENCODE_BATCH_FRAMES.items():
            if device.startswith(prefix):
                return size
        return ENCODE_BATCH_FRAMES["cpu"]

    def pin_cpu_threads_for_gpu(self) -> bool:
        """With the model on a GPU, give torch's CPU ops one thread: the
        decode threads each run a few small torch ops (preprocessing), and a
        machine-wide intra-op pool behind every one of them made them fight
        (8 decode threads, ViT-H on CUDA: 220 -> 268 img/s). A CPU model
        keeps every thread. True when pinned."""
        self._ensure_model_loaded()
        if self._device in (None, "cpu"):
            return False
        assert _torch is not None
        _torch.set_num_threads(1)
        return True

    def media_preparer(self) -> Optional[MediaPreparer]:
        """The picklable CPU half for this model (loaded first): float16
        frames where the model runs under autocast."""
        self._ensure_model_loaded()
        assert self._preprocess is not None
        return MediaPreparer(self._preprocess, half=self._device != "cpu")

    def prepare_image(self, image_path: str, want_phash: bool = False) -> PreparedMedia:
        """``MediaPreparer.prepare_image`` (notes not logged)."""
        preparer = self.media_preparer()
        assert preparer is not None
        return preparer.prepare_image(image_path, want_phash)

    def prepare_video(
        self, video_path: str, num_keyframes: int = 4, want_phash: bool = False
    ) -> PreparedMedia:
        """``MediaPreparer.prepare_video`` (notes not logged)."""
        preparer = self.media_preparer()
        assert preparer is not None
        return preparer.prepare_video(video_path, num_keyframes, want_phash)

    def encode_prepared(
        self, items: Sequence[PreparedMedia]
    ) -> List[Optional[np.ndarray]]:
        """The GPU half: every frame of ``items`` through CLIP in batches of
        ``ENCODE_BATCH_FRAMES``, then one L2-normalized vector per item (a
        video's is the normalized mean of its keyframes'); None for an item
        with no frames. Raises when the model does: the caller decides what
        a failed batch means."""
        out: List[Optional[np.ndarray]] = [None] * len(items)
        flat = [(k, frame) for k, item in enumerate(items) for frame in item.frames]
        if not flat:
            return out

        self._ensure_model_loaded()
        assert self._model is not None and _torch is not None
        step = self._encode_batch_frames()
        chunks: List[np.ndarray] = []
        for start in range(0, len(flat), step):
            stacked = np.stack([frame for _, frame in flat[start : start + step]])
            batch = _torch.from_numpy(stacked).to(self._device, dtype=_torch.float32)
            with _torch.no_grad(), _torch.amp.autocast(
                device_type=self._device if self._device != "cpu" else "cpu",
                enabled=self._device != "cpu",
            ):
                emb = self._model.encode_image(batch)
            chunks.append(emb.float().cpu().numpy())
        rows = np.concatenate(chunks).astype(np.float32)

        grouped: Dict[int, List[np.ndarray]] = {}
        for (k, _), row in zip(flat, rows):
            grouped.setdefault(k, []).append(row)
        for k, vectors in grouped.items():
            out[k] = self._combine(vectors)
        return out

    @staticmethod
    def _combine(vectors: List[np.ndarray]) -> np.ndarray:
        """The L2-normalized mean of a file's frame embeddings."""
        mean = np.mean(np.stack(vectors), axis=0)
        norm = np.linalg.norm(mean)
        if norm > 0:
            mean = mean / norm
        vector: np.ndarray = mean.astype(np.float32).flatten()
        return vector

    def compute_image_embedding(self, image_path: str) -> Optional[np.ndarray]:
        """Compute a CLIP embedding for an image file.

        Returns an L2-normalized embedding vector, or None on error.
        """
        try:
            prepared = self.prepare_image(image_path)
            log_notes(prepared)
            [embedding] = self.encode_prepared([prepared])
            return embedding
        except Exception as e:
            logger.error(f"Failed to compute image embedding for {image_path}: {e}")
            return None

    def compute_text_embedding(self, text: str) -> Optional[np.ndarray]:
        """Compute a CLIP text embedding for a search query.

        Returns an L2-normalized embedding vector, or None on error.
        """
        try:
            self._ensure_model_loaded()
            assert (
                self._model is not None
                and self._tokenizer is not None
                and _torch is not None
            )

            tokens = self._tokenizer([text]).to(self._device)

            with _torch.no_grad(), _torch.amp.autocast(
                device_type=self._device if self._device != "cpu" else "cpu",
                enabled=self._device != "cpu",
            ):
                embedding = self._model.encode_text(tokens)

            embedding = embedding.cpu().numpy().astype(np.float32)
            norm = np.linalg.norm(embedding)
            if norm > 0:
                embedding = embedding / norm
            return embedding.flatten()

        except Exception as e:
            logger.error(f"Failed to compute text embedding: {e}")
            return None

    def compute_video_embedding(
        self, video_path: str, num_keyframes: int = 4
    ) -> Optional[np.ndarray]:
        """Compute a CLIP embedding for a video by averaging keyframe embeddings.

        Extracts evenly-spaced keyframes using ffmpeg, computes CLIP embeddings
        for each, and returns the L2-normalized average.
        """
        try:
            prepared = self.prepare_video(video_path, num_keyframes)
            log_notes(prepared)
            [embedding] = self.encode_prepared([prepared])
            return embedding
        except Exception as e:
            logger.error(f"Failed to compute video embedding for {video_path}: {e}")
            return None

    @staticmethod
    def _probe_video(video_path: str) -> Optional[Tuple[int, int, float]]:
        """``probe_video``."""
        return probe_video(video_path)

    @staticmethod
    def _extract_frame(
        video_path: str, ts: float, width: int, height: int
    ) -> Optional[np.ndarray]:
        """``extract_frame``."""
        return extract_frame(video_path, ts, width, height)

    def _extract_keyframes(self, video_path: str, num_frames: int) -> List[np.ndarray]:
        """Extract evenly-spaced keyframes from a video using ffmpeg."""
        try:
            probe = probe_video(video_path)
            if probe is None:
                return []
            return keyframes(video_path, num_frames, *probe)
        except Exception as e:
            logger.error(f"Failed to extract keyframes from {video_path}: {e}")
            return []

    @staticmethod
    def compute_phash(image_path: str) -> Optional[str]:
        """Compute a perceptual hash for an image file.

        Returns the hex string representation of the pHash, or None on error.
        """
        try:
            _ensure_heavy_imports()
            assert _imagehash is not None

            with Image.open(image_path) as raw:
                image = ImageOps.exif_transpose(raw).convert("RGB")
            phash = _imagehash.phash(image)
            return str(phash)
        except Exception as e:
            logger.error(f"Failed to compute pHash for {image_path}: {e}")
            return None

    @staticmethod
    def compute_video_phash(video_path: str) -> Optional[str]:
        """Compute a perceptual hash for a video using its first frame."""
        try:
            probe = EmbeddingManager._probe_video(video_path)
            if probe is None:
                return None
            width, height, _ = probe
            frame = EmbeddingManager._extract_frame(video_path, 0.0, width, height)
            if frame is None:
                return None

            _ensure_heavy_imports()
            assert _imagehash is not None
            return str(_imagehash.phash(Image.fromarray(frame)))

        except Exception as e:
            logger.error(f"Failed to compute video pHash for {video_path}: {e}")
            return None

    @staticmethod
    def compute_phash_distance(hash1: str, hash2: str) -> int:
        """Compute the hamming distance between two pHash hex strings."""
        _ensure_heavy_imports()
        assert _imagehash is not None
        h1 = _imagehash.hex_to_hash(hash1)
        h2 = _imagehash.hex_to_hash(hash2)
        return int(h1 - h2)


class FaissIndexManager:
    """Manages a FAISS index for vector similarity search."""

    def __init__(self, index_dir: Path) -> None:
        self.index_dir = index_dir
        self.index_dir.mkdir(parents=True, exist_ok=True)

        self._index_path = self.index_dir / "faiss_index.bin"
        self._mapping_path = self.index_dir / "id_mapping.json"
        self._meta_path = self.index_dir / "index_meta.json"

        self._index: Optional[Any] = None
        self._id_to_path: List[str] = []
        self._path_to_id: Dict[str, int] = {}
        self._meta: Dict[str, Any] = {}
        self._dirty = False
        self._loaded_at: Optional[float] = None

    @property
    def is_loaded(self) -> bool:
        """Whether the index is currently loaded in memory."""
        return self._index is not None

    @property
    def loaded_at(self) -> Optional[float]:
        """When the last successful ``load()`` began reading the files (UTC
        epoch seconds), None for an index not loaded from disk. Everything
        saved before then is in memory: the embedding worker marks a file
        embedded only after it saved the index, so a file marked before this
        moment has its row here (tombstones are read by path only then)."""
        return self._loaded_at

    @property
    def file_count(self) -> int:
        """Number of vectors in the index."""
        return len(self._id_to_path)

    @property
    def size(self) -> int:
        """Number of vectors currently in the index (0 if not loaded)."""
        return int(self._index.ntotal) if self._index is not None else 0

    @property
    def meta(self) -> Dict[str, Any]:
        """Index metadata (model, dimension, count)."""
        return self._meta

    def load(self) -> bool:
        """Load the FAISS index and ID mapping from disk (``loaded_at`` is
        taken before the files are read)."""
        started = time.time()
        self._loaded_at = None
        try:
            _ensure_heavy_imports()
            assert _faiss is not None

            if self._index_path.exists() and self._mapping_path.exists():
                self._index = _faiss.read_index(str(self._index_path))

                with open(self._mapping_path, "r") as f:
                    self._id_to_path = json.load(f)

                self._path_to_id = {
                    path: idx for idx, path in enumerate(self._id_to_path)
                }

                if self._meta_path.exists():
                    with open(self._meta_path, "r") as f:
                        self._meta = json.load(f)

                assert self._index is not None
                self._loaded_at = started
                logger.info(f"Loaded FAISS index with {self._index.ntotal} vectors")
                return True
            else:
                logger.info("No existing FAISS index found")
                return False

        except Exception as e:
            logger.error(f"Failed to load FAISS index: {e}")
            self._index = None
            self._id_to_path = []
            self._path_to_id = {}
            return False

    def create(self, embedding_dim: int, model_key: str) -> None:
        """Create a new empty FAISS index."""
        _ensure_heavy_imports()
        assert _faiss is not None

        self._index = _faiss.IndexFlatIP(embedding_dim)
        self._id_to_path = []
        self._path_to_id = {}
        self._meta = {
            "model_key": model_key,
            "embedding_dim": embedding_dim,
            "file_count": 0,
        }
        self._dirty = True
        self._loaded_at = None
        logger.info(f"Created new FAISS index (dim={embedding_dim}, model={model_key})")

    def add(self, file_path: str, embedding: np.ndarray) -> None:
        """Store ``embedding`` as ``file_path``'s vector.

        A path already in the index has its row overwritten: whatever
        re-embeds a path (a rebuild, a rescan, a new file on a deleted
        file's path) computed the vector for the file there now, so the
        row must never keep the first vector the path ever had."""
        if self._index is None:
            raise RuntimeError("Index not loaded or created")

        vector = self._checked_vector(embedding)
        idx = self._path_to_id.get(file_path)
        if idx is not None:
            self._replace_rows({idx: vector})
            return

        self._index.add(vector.reshape(1, -1))
        idx = len(self._id_to_path)
        self._id_to_path.append(file_path)
        self._path_to_id[file_path] = idx
        self._dirty = True

    def add_batch(self, file_paths: List[str], embeddings: np.ndarray) -> None:
        """Store a batch of vectors: paths already in the index have their
        rows overwritten (as in ``add``), new paths are appended, and a path
        given twice keeps its last vector."""
        if self._index is None:
            raise RuntimeError("Index not loaded or created")

        vectors = np.asarray(embeddings, dtype=np.float32)
        if (
            vectors.ndim != 2
            or vectors.shape[0] != len(file_paths)
            or vectors.shape[1] != self._index.d
        ):
            raise ValueError(
                f"expected {len(file_paths)} vectors of size {self._index.d}, "
                f"got shape {vectors.shape}"
            )

        replaced: Dict[int, np.ndarray] = {}
        appended: Dict[str, np.ndarray] = {}  # insertion order; last one wins
        for path, vector in zip(file_paths, vectors):
            idx = self._path_to_id.get(path)
            if idx is not None:
                replaced[idx] = vector
            else:
                appended[path] = vector

        if replaced:
            self._replace_rows(replaced)
        if not appended:
            return

        self._index.add(np.ascontiguousarray(np.stack(list(appended.values()))))
        for path in appended:
            idx = len(self._id_to_path)
            self._id_to_path.append(path)
            self._path_to_id[path] = idx

        self._dirty = True

    def _checked_vector(self, embedding: np.ndarray) -> np.ndarray:
        """``embedding`` as a float32 vector of the index's size."""
        assert self._index is not None
        vector = np.asarray(embedding, dtype=np.float32).reshape(-1)
        if vector.size != self._index.d:
            raise ValueError(
                f"expected a vector of size {self._index.d}, got {vector.size}"
            )
        return vector

    def _flat_rows(self) -> Optional[np.ndarray]:
        """A writable ``(ntotal, d)`` view onto a flat index's stored
        vectors, or None when the index keeps them some other way."""
        _ensure_heavy_imports()
        assert _faiss is not None
        index = self._index
        if not isinstance(index, _faiss.IndexFlat) or not hasattr(index, "get_xb"):
            return None
        rows, dim = int(index.ntotal), int(index.d)
        if rows == 0:
            return None
        flat = _faiss.rev_swig_ptr(index.get_xb(), rows * dim)
        return np.asarray(flat).reshape(rows, dim)

    def _replace_rows(self, rows: Dict[int, np.ndarray]) -> None:
        """Overwrite the vectors at row ids ``rows`` (row ids, and so the
        path mapping, are unchanged). A flat index is written in place; any
        other index is rebuilt as a flat index of the same metric."""
        assert self._index is not None
        view = self._flat_rows()
        if view is not None:
            for idx, vector in rows.items():
                view[idx] = vector
        else:
            _ensure_heavy_imports()
            assert _faiss is not None
            total, dim = int(self._index.ntotal), int(self._index.d)
            data = np.array(self._index.reconstruct_n(0, total), dtype=np.float32)
            for idx, vector in rows.items():
                data[idx] = vector
            rebuilt = _faiss.IndexFlat(dim, self._index.metric_type)
            rebuilt.add(np.ascontiguousarray(data))
            self._index = rebuilt
        self._dirty = True

    def rename(self, pairs: List[Tuple[str, str]]) -> int:
        """``rename_applied``'s count."""
        return len(self.rename_applied(pairs))

    def rename_applied(self, pairs: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
        """Re-key rows ``(old, new)`` without touching their vectors; returns
        the pairs renamed. The pairs apply at once (a swap, or a chain
        b -> c with a -> b, works), a pair whose ``old`` is not in the index
        is skipped, and a ``new`` that already holds a row of its own (a
        deleted file's stale one) is overwritten: that row is dropped, which
        rebuilds the index as a flat one of the same metric."""
        if self._index is None:
            return []
        moves: Dict[str, str] = {}
        taken: Set[str] = set()
        for old, new in pairs:
            if old == new or old not in self._path_to_id or old in moves:
                continue
            if new in taken:
                continue
            moves[old] = new
            taken.add(new)
        if not moves:
            return []

        drop = {
            self._path_to_id[new]
            for new in moves.values()
            if new in self._path_to_id and new not in moves
        }
        id_to_path = list(self._id_to_path)
        for old, new in moves.items():
            id_to_path[self._path_to_id[old]] = new

        if drop:
            _ensure_heavy_imports()
            assert _faiss is not None
            total, dim = int(self._index.ntotal), int(self._index.d)
            data = np.array(self._index.reconstruct_n(0, total), dtype=np.float32)
            keep = [i for i in range(total) if i not in drop]
            rebuilt = _faiss.IndexFlat(dim, self._index.metric_type)
            if keep:
                rebuilt.add(np.ascontiguousarray(data[keep]))
            self._index = rebuilt
            id_to_path = [id_to_path[i] for i in keep]

        self._id_to_path = id_to_path
        self._path_to_id = {p: i for i, p in enumerate(id_to_path)}
        self._dirty = True
        return list(moves.items())

    def search(
        self, query_vector: np.ndarray, top_k: int = 50
    ) -> List[Tuple[str, float]]:
        """Search for the top-K most similar vectors.

        Returns list of (file_path, similarity_score) tuples, sorted by score descending.
        """
        if self._index is None or self._index.ntotal == 0:
            return []

        k = min(top_k, self._index.ntotal)
        query = query_vector.reshape(1, -1).astype(np.float32)
        scores, indices = self._index.search(query, k)

        results = []
        for score, idx in zip(scores[0], indices[0]):
            if idx >= 0 and idx < len(self._id_to_path):
                results.append((self._id_to_path[idx], float(score)))

        return results

    def get_embedding(self, file_path: str) -> Optional[np.ndarray]:
        """Retrieve the stored embedding for a file path."""
        if self._index is None or file_path not in self._path_to_id:
            return None

        idx = self._path_to_id[file_path]
        vector = np.zeros(self._index.d, dtype=np.float32)
        self._index.reconstruct(idx, vector)
        return vector

    def has_file(self, file_path: str) -> bool:
        """Check if a file is already in the index."""
        return file_path in self._path_to_id

    def remove_stale_entries(self, valid_paths: set) -> int:
        """Remove entries for files that no longer exist.

        Since FAISS IndexFlatIP doesn't support removal, this rebuilds the index.
        Returns the number of removed entries.
        """
        if self._index is None:
            return 0

        stale = [p for p in self._id_to_path if p not in valid_paths]
        if not stale:
            return 0

        _ensure_heavy_imports()
        assert _faiss is not None

        # Rebuild index without stale entries
        dim = self._index.d
        new_index = _faiss.IndexFlatIP(dim)
        new_id_to_path: List[str] = []
        new_path_to_id: Dict[str, int] = {}

        for i, path in enumerate(self._id_to_path):
            if path in valid_paths:
                vector = np.zeros(dim, dtype=np.float32)
                self._index.reconstruct(i, vector)
                new_index.add(vector.reshape(1, -1))
                new_path_to_id[path] = len(new_id_to_path)
                new_id_to_path.append(path)

        removed = len(stale)
        self._index = new_index
        self._id_to_path = new_id_to_path
        self._path_to_id = new_path_to_id
        self._dirty = True

        logger.info(f"Removed {removed} stale entries from FAISS index")
        return removed

    def save(self) -> bool:
        """Save the FAISS index and ID mapping to disk."""
        if self._index is None:
            return False

        try:
            _ensure_heavy_imports()
            assert _faiss is not None

            # Write to temp files first, then atomically replace
            temp_index = self._index_path.with_suffix(".tmp")
            _faiss.write_index(self._index, str(temp_index))
            replace_file(temp_index, self._index_path)

            temp_mapping = self._mapping_path.with_suffix(".tmp")
            with open(temp_mapping, "w") as f:
                json.dump(self._id_to_path, f)
            replace_file(temp_mapping, self._mapping_path)

            self._meta["file_count"] = len(self._id_to_path)
            temp_meta = self._meta_path.with_suffix(".tmp")
            with open(temp_meta, "w") as f:
                json.dump(self._meta, f, indent=2)
            replace_file(temp_meta, self._meta_path)

            self._dirty = False
            logger.info(f"Saved FAISS index ({len(self._id_to_path)} vectors)")
            return True

        except Exception as e:
            logger.error(f"Failed to save FAISS index: {e}")
            return False

    def clear(self) -> None:
        """Clear the index and all associated files."""
        self._index = None
        self._id_to_path = []
        self._path_to_id = {}
        self._meta = {}
        self._dirty = False
        self._loaded_at = None

        for path in [self._index_path, self._mapping_path, self._meta_path]:
            if path.exists():
                path.unlink()

        logger.info("FAISS index cleared")

    def check_model_match(self, model_key: str) -> bool:
        """Check if the index was built with the specified model."""
        return self._meta.get("model_key") == model_key
