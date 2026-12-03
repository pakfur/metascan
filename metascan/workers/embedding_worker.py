#!/usr/bin/env python3
"""
Embedding Worker Process

Runs as a separate process to compute pHash and CLIP embeddings for media files.
Communicates with the main GUI process via JSON files.

Usage:
    python embedding_worker.py <queue_dir>
"""

import json
import logging
import os
import platform
import signal
import sqlite3
import sys
import time
import traceback
import threading
from collections import deque
import multiprocessing
from concurrent.futures import Executor, Future, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

# Pre-load PyTorch c10.dll on Windows to prevent DLL loading errors
if platform.system() == "Windows":
    import ctypes
    from importlib.util import find_spec

    try:
        if (
            (spec := find_spec("torch"))
            and spec.origin
            and os.path.exists(
                dll_path := os.path.join(os.path.dirname(spec.origin), "lib", "c10.dll")
            )
        ):
            ctypes.CDLL(os.path.normpath(dll_path))
    except Exception:
        pass

# Add the parent directory to sys.path so we can import metascan modules
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import random  # noqa: E402

from metascan.core.embedding_manager import (  # noqa: E402
    EmbeddingManager,
    FaissIndexManager,
    MediaPreparer,
    PreparedMedia,
    log_notes,
)
from metascan.core.database_sqlite import DatabaseManager  # noqa: E402
from metascan.core.faiss_renames import apply_pending_renames  # noqa: E402
from metascan.core.vocabulary import (  # noqa: E402
    Vocabulary,
    build_vocabulary,
    select_tags,
)
from metascan.utils.app_paths import get_global_data_dir, get_logs_dir  # noqa: E402
from metascan.utils.log_files import rotating_file_handler  # noqa: E402
from metascan.utils.path_utils import to_posix_path  # noqa: E402


# Maximum time to spend on a single file (seconds).
# If exceeded, the entire worker process exits and the queue will detect the
# crash and report the last file. The queue can then be restarted and will
# skip already-embedded files.
PER_FILE_TIMEOUT = 120

# Threshold for logging a slow-file warning
SLOW_FILE_THRESHOLD = 10.0

# Files per CLIP batch (a video brings its keyframes), and how many batches
# are decoded ahead of the GPU.
FILES_PER_BATCH = 32
PREFETCH_BATCHES = 2

# Files are decoded in separate processes (spawned, so each imports torch
# once for the preprocessing transform): threads stop scaling past about 8
# because the many short Python steps between Pillow's C calls take turns on
# the GIL. One core is left to the process that feeds the GPU.
MAX_DECODE_PROCESSES = 16
# A process pool takes 5-10 s to start on Windows (each process imports
# torch); measured on 48 cores, 16 processes then decode ~1.5x faster than 8
# threads (332 vs 219 img/s with ViT-H). They pay off only on long runs: an
# Import kick of a few files decodes on threads.
PROCESS_POOL_MIN_FILES = 5000
# The fallback when a process pool cannot start or breaks.
MAX_DECODE_WORKERS = 8

VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov"}

# A CLIP batch gets PER_FILE_TIMEOUT plus this much per frame before the
# watchdog ends the worker.
BATCH_TIMEOUT_PER_FRAME_S = 5.0

# The index is saved (a checkpoint) after at least CHECKPOINT_FILES files and
# no sooner than SAVE_COST_FACTOR times the last save's duration after it:
# a save rewrites the whole index, so its share of the run stays bounded.
CHECKPOINT_FILES = 100
SAVE_COST_FACTOR = 10.0

# The progress file is written at most this often while files are processed.
PROGRESS_INTERVAL_S = 0.25

# CLIP-tagging parameters — user-chosen during design.
TAG_TOP_K = 20
TAG_THRESHOLD = 0.22
# Number of randomly-sampled images whose top-K tags are dumped to
# clip_tag_samples.json for visual validation. Deterministic across a run
# because we seed the RNG from the file list.
TAG_SAMPLE_COUNT = 3

# Pauses before the stamp of a batch's tombstones is tried again after a
# database error (a lock held past SQLite's 5 s busy timeout): a brief lock
# must not fail the run and lose everything since the last save.
STAMP_RETRY_DELAYS_S = (0.5, 1.0, 2.0)


def _write_progress_fatal(queue_dir: Path, error: str) -> None:
    """Last-resort progress write for critical/unrecoverable errors.

    Writes directly to the progress file without temp-file atomicity or
    retries.  Used when the normal _write_progress path may not be
    available (e.g. before EmbeddingWorker is constructed, or from the
    watchdog timer thread).
    """
    progress_file = Path(queue_dir) / "progress_embedding.json"
    try:
        with open(progress_file, "w") as f:
            json.dump(
                {
                    "current": 0,
                    "total": 0,
                    "status": "error",
                    "current_file": "",
                    "error": error,
                    "errors_count": 1,
                    "last_error": error,
                    "timestamp": time.time(),
                },
                f,
            )
    except Exception:
        pass  # Nothing more we can do


class WatchdogTimer:
    """Process-level watchdog that force-exits if a file takes too long.

    Unlike ThreadPoolExecutor.future.result(timeout=N), this actually works
    for CPU-bound PyTorch inference that holds the GIL.
    """

    def __init__(self, timeout: float, logger: logging.Logger, queue_dir: Path):
        self.timeout = timeout
        self.logger = logger
        self.queue_dir = queue_dir
        self._timer: Optional[threading.Timer] = None
        self._current_file: str = ""
        self._running_timeout = timeout

    def start(self, file_path: str, timeout: Optional[float] = None) -> None:
        """Start the watchdog for a new file (or a batch, by its label)."""
        self.cancel()
        self._current_file = file_path
        self._running_timeout = self.timeout if timeout is None else timeout
        self._timer = threading.Timer(self._running_timeout, self._on_timeout)
        self._timer.daemon = True
        self._timer.start()

    def cancel(self) -> None:
        """Cancel the current watchdog (file completed in time)."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _on_timeout(self) -> None:
        """Called when a file exceeds the timeout — force-exit the process."""
        error_msg = (
            f"File exceeded {self._running_timeout:g}s timeout: {self._current_file}. "
            f"Worker process killed. The queue can be restarted to continue "
            f"(already-embedded files will be skipped)."
        )
        self.logger.error(f"WATCHDOG: {error_msg}")
        _write_progress_fatal(self.queue_dir, error_msg)
        # Flush logs before exit
        logging.shutdown()
        os._exit(99)  # Hard exit, bypasses finally blocks


def _decode_worker_count(requested: Any = None, processes: bool = False) -> int:
    """Decode processes (or threads) for this machine, or the task's
    ``decode_workers``."""
    if isinstance(requested, int) and requested > 0:
        return requested
    cap = MAX_DECODE_PROCESSES if processes else MAX_DECODE_WORKERS
    return max(1, min(cap, (os.cpu_count() or 2) - 1))


@dataclass
class _Decoded:
    """One file after its CPU half (on a decode thread)."""

    index: int
    path: str
    is_video: bool
    missing: bool = False
    prepared: Optional[PreparedMedia] = None
    error: Optional[BaseException] = None
    elapsed: float = 0.0
    size_mb: float = -1.0


def _get_file_size_mb(file_path: str) -> float:
    """File size in MB, or -1 if not accessible."""
    try:
        return os.path.getsize(file_path) / (1024 * 1024)
    except OSError:
        return -1.0


def _decode_file(
    preparer: Any,
    index: int,
    file_path: str,
    want_phash: bool,
    num_keyframes: int,
) -> _Decoded:
    """A file's CPU half (one decode for its pHash and its CLIP frames) with
    ``preparer`` (a ``MediaPreparer``, or anything with its two prepare
    methods). Never raises: an error travels in the result."""
    started = time.time()
    is_video = Path(file_path).suffix.lower() in VIDEO_EXTENSIONS
    decoded = _Decoded(index=index, path=file_path, is_video=is_video)
    try:
        if not os.path.exists(file_path):
            decoded.missing = True
            return decoded
        decoded.size_mb = _get_file_size_mb(file_path)
        if is_video:
            decoded.prepared = preparer.prepare_video(
                file_path, num_keyframes=num_keyframes, want_phash=want_phash
            )
        else:
            decoded.prepared = preparer.prepare_image(file_path, want_phash=want_phash)
    except Exception as e:
        decoded.error = e
    decoded.elapsed = time.time() - started
    return decoded


# A decode process's preparer, set by the pool's initializer.
_process_preparer: Optional[MediaPreparer] = None


def _init_decode_process(preparer: MediaPreparer) -> None:
    """Decode-process initializer. Ctrl+C is the worker's to handle: it
    shuts the pool down."""
    global _process_preparer
    _process_preparer = preparer
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    # One thread each: torch would otherwise give every decode process an
    # intra-op pool as wide as the machine, and they would fight over it.
    try:
        import torch

        torch.set_num_threads(1)
    except Exception:
        pass


def _decode_in_process(
    index: int, file_path: str, want_phash: bool, num_keyframes: int
) -> _Decoded:
    """``_decode_file`` in a decode process."""
    assert _process_preparer is not None, "decode process not initialized"
    return _decode_file(_process_preparer, index, file_path, want_phash, num_keyframes)


class EmbeddingWorker:
    """Worker process for computing embeddings."""

    VIDEO_EXTENSIONS = VIDEO_EXTENSIONS

    def __init__(self, queue_dir: Path):
        self.queue_dir = Path(queue_dir)
        self.task_file = self.queue_dir / "embedding_task.json"
        self.progress_file = self.queue_dir / "progress_embedding.json"
        self.cancel_file = self.queue_dir / "cancel_embedding.signal"
        self.lock_file = self.queue_dir / "embedding.lock"

        self.cancelled = False
        self.errors_count = 0
        self.last_error = ""

        self.logger = logging.getLogger("embedding_worker")
        self.logger.setLevel(logging.INFO)

        signal.signal(signal.SIGTERM, self._signal_handler)
        signal.signal(signal.SIGINT, self._signal_handler)

    def _signal_handler(self, signum: int, frame: Any) -> None:
        self.logger.info(f"Received signal {signum}, shutting down gracefully")
        self.cancelled = True

    def _check_cancelled(self) -> bool:
        if self.cancelled:
            return True
        if self.cancel_file.exists():
            self.cancelled = True
            return True
        return False

    def _write_progress(
        self,
        current: int,
        total: int,
        status: str,
        current_file: str = "",
        error: str = "",
        vocab_current: int = 0,
        vocab_total: int = 0,
    ) -> None:
        """Write progress to a JSON file for the main process to read.

        ``vocab_current`` / ``vocab_total`` carry term-level counts during
        ``loading_vocab`` / ``encoding_vocab`` so the UI can render a
        determinate progress bar against the term count rather than the
        file count (which is still ``current`` / ``total``).

        Uses a retry loop to handle Windows file locking race conditions
        where the main process may have the file open for reading.
        """
        progress_data = {
            "current": current,
            "total": total,
            "status": status,
            "current_file": current_file,
            "error": error,
            "errors_count": self.errors_count,
            "last_error": self.last_error,
            "vocab_current": vocab_current,
            "vocab_total": vocab_total,
            "timestamp": time.time(),
        }
        temp_file = self.progress_file.with_suffix(".tmp")
        max_retries = 5
        for attempt in range(max_retries):
            try:
                with open(temp_file, "w") as f:
                    json.dump(progress_data, f)
                os.replace(str(temp_file), str(self.progress_file))
                return
            except PermissionError:
                # Windows: main process likely has the file open for reading
                if attempt < max_retries - 1:
                    time.sleep(0.1 * (attempt + 1))
                else:
                    self.logger.warning(
                        f"Could not update progress file after {max_retries} retries "
                        f"(status={status}, current={current}/{total})"
                    )
            except Exception as e:
                self.logger.error(f"Failed to write progress: {e}")
                return

    def _get_file_size_mb(self, file_path: str) -> float:
        """Get file size in MB, or -1 if not accessible."""
        return _get_file_size_mb(file_path)

    def _enqueue_for_vlm(
        self, db_mgr: DatabaseManager, file_path: str, is_video: bool
    ) -> None:
        """Queue an image for the server's VLM tag drain (durable table, so
        a pause, an unload or a restart keeps it). Videos never enter."""
        if is_video:
            return
        self._enqueue_batch_for_vlm(db_mgr, [file_path])

    def _enqueue_batch_for_vlm(
        self, db_mgr: DatabaseManager, image_paths: List[str]
    ) -> None:
        """``_enqueue_for_vlm`` for a batch of images, in one transaction."""
        if not image_paths:
            return
        try:
            db_mgr.enqueue_tags(image_paths)
        except Exception:
            self.logger.exception(
                "Could not queue %d image(s) for VLM tagging", len(image_paths)
            )

    def _stamp_rewritten_paths(
        self, db_mgr: DatabaseManager, file_paths: List[str]
    ) -> bool:
        """Stamp every tombstone at ``file_paths`` -- the paths whose row
        this run appended or overwrote -- before the index is saved: once a
        rewritten row is on disk (the server may load it at any time), no
        tombstone there may read it by path as its own. A database error is
        tried again after each of ``STAMP_RETRY_DELAYS_S``. False when the
        stamp could not be written: the caller must not save the index
        then."""
        delays = list(STAMP_RETRY_DELAYS_S)
        while True:
            try:
                db_mgr.mark_tombstone_paths_rewritten(file_paths)
                return True
            except sqlite3.OperationalError as e:
                if delays:
                    delay = delays.pop(0)
                    self.logger.warning(
                        f"Could not stamp the tombstones of re-embedded paths "
                        f"({e}); trying again in {delay:g}s"
                    )
                    time.sleep(delay)
                    continue
                failure = f"{type(e).__name__}: {e}"
            except Exception as e:
                failure = f"{type(e).__name__}: {e}"
            self.logger.error(
                f"Could not stamp the tombstones of re-embedded paths "
                f"({failure}); the index is not saved"
            )
            return False

    def _save_index(self, faiss_mgr: FaissIndexManager, pending: int) -> bool:
        """Save the index. Its files are marked embedded only after this
        succeeded: a mark is the evidence that a file's row is on disk. On
        failure the ``pending`` files stay unmarked (a later save in this
        run, or the next run, takes care of them)."""
        if faiss_mgr.save():
            return True
        self.logger.error(
            f"Could not save the FAISS index: {pending} embedded file(s) "
            f"stay unmarked until a later save succeeds"
        )
        return False

    def run(self) -> None:  # noqa: C901
        """Main worker loop."""
        # Write initial progress immediately so the queue knows we're alive
        self._write_progress(0, 0, "starting")
        self.logger.info("=" * 60)
        self.logger.info("Embedding worker starting")

        try:
            # Read task configuration
            if not self.task_file.exists():
                self.logger.error("No task file found")
                self._write_progress(0, 0, "error", error="No task file found")
                return

            with open(self.task_file, "r") as f:
                task = json.load(f)

            model_key = task.get("model_key", "small")
            device = task.get("device", "auto")
            file_paths = task.get("file_paths", [])
            db_path = task.get("db_path", "")
            index_dir = task.get("index_dir", "")
            num_keyframes = task.get("video_keyframes", 4)
            compute_phash = task.get("compute_phash", True)
            tag_with_vlm = bool(task.get("tag_with_vlm", False))

            if not file_paths:
                self.logger.info("No files to process")
                self._write_progress(0, 0, "complete")
                return

            total = len(file_paths)
            self.logger.info(
                f"Task: {total} files, model={model_key}, device={device}, "
                f"phash={compute_phash}, keyframes={num_keyframes}, "
                f"tag_with_vlm={tag_with_vlm}"
            )
            self.logger.info(f"DB path: {db_path}")
            self.logger.info(f"Index dir: {index_dir}")

            # Initialize components — model download may happen here
            self._write_progress(0, total, "loading_model")
            self.logger.info("Initializing EmbeddingManager...")
            embedding_mgr = EmbeddingManager(model_key=model_key, device=device)

            # Check if model weights need downloading before loading
            config = embedding_mgr.model_config
            needs_download = embedding_mgr._check_model_needs_download(
                config["name"], config["pretrained"]
            )
            if needs_download:
                self._write_progress(
                    0,
                    total,
                    "downloading_model",
                    current_file=f"Downloading {config['name']} weights...",
                )
                self.logger.info(
                    f"Downloading CLIP model weights for {config['name']} "
                    f"({config['pretrained']})"
                )

            # Force model load (triggers download if needed)
            self.logger.info("Loading CLIP model (this may take a while)...")
            embedding_mgr._ensure_model_loaded()

            if needs_download:
                self.logger.info("Model download complete")
            self.logger.info("CLIP model ready")
            self._write_progress(0, total, "loading_model")

            # Load + encode the CLIP tagging vocabulary. Cached to
            # data/vocabulary/vocab.<model_key>.npz so subsequent runs
            # skip the ~20-60s encode step. If the vocabulary dir is
            # missing we simply skip tagging for this run.
            vocab_dir = get_global_data_dir() / "vocabulary"
            self.logger.info(f"Loading tagging vocabulary from {vocab_dir}")
            self._write_progress(
                0, total, "loading_vocab", current_file="Reading vocabulary files..."
            )

            def _on_vocab_progress(phase: str, cur: int, tot: int) -> None:
                # Phase → status. ``current`` / ``total`` stay tied to the
                # file count (so the file-progress fields don't briefly go
                # backwards); term counts are reported in vocab_*.
                if phase == "loading":
                    self._write_progress(
                        0,
                        total,
                        "loading_vocab",
                        current_file="Reading vocabulary files...",
                    )
                elif phase == "encoding":
                    label = (
                        f"Encoding tag vocabulary ({cur:,} / {tot:,})"
                        if tot
                        else "Encoding tag vocabulary..."
                    )
                    self._write_progress(
                        0,
                        total,
                        "encoding_vocab",
                        current_file=label,
                        vocab_current=cur,
                        vocab_total=tot,
                    )
                elif phase == "cache_hit":
                    self._write_progress(
                        0,
                        total,
                        "loading_vocab",
                        current_file="Loaded cached vocabulary",
                        vocab_current=cur,
                        vocab_total=tot,
                    )

            vocab: Optional[Vocabulary] = None
            try:
                vocab = build_vocabulary(
                    vocab_dir, embedding_mgr, progress_callback=_on_vocab_progress
                )
                if vocab is not None:
                    self.logger.info(
                        f"Tagging vocabulary ready: {len(vocab.terms)} terms "
                        f"(dim={vocab.embeddings.shape[1]})"
                    )
                else:
                    self.logger.warning(
                        "Tagging vocabulary unavailable; CLIP tagging disabled."
                    )
            except Exception as e:
                self.logger.error(f"Failed to load tagging vocabulary: {e}")
                vocab = None

            self.logger.info("Initializing FAISS index...")
            faiss_mgr = FaissIndexManager(Path(index_dir))
            db_mgr = DatabaseManager(Path(db_path))

            # Load or create FAISS index
            if not faiss_mgr.load() or not faiss_mgr.check_model_match(model_key):
                faiss_mgr.create(
                    embedding_dim=embedding_mgr.embedding_dim,
                    model_key=model_key,
                )

            # Moved files keep their vectors: rename their rows before this
            # run adds anything (the worker is the index's one writer).
            try:
                renames = apply_pending_renames(
                    db_mgr, faiss_mgr, delays=STAMP_RETRY_DELAYS_S
                )
                if renames.failed:
                    self.logger.error(
                        "Pending FAISS renames not applied; they stay pending"
                    )
            except Exception:
                self.logger.exception("Applying pending FAISS renames failed")

            self._write_progress(0, total, "processing")
            # Decode processes for a long run (``decode_processes``: true or
            # false forces it); a manager that offers no picklable preparer
            # (a test's fake) decodes on threads.
            wanted = task.get("decode_processes", "auto")
            use_processes = (
                total >= PROCESS_POOL_MIN_FILES if wanted == "auto" else bool(wanted)
            )
            preparer = embedding_mgr.media_preparer() if use_processes else None

            processed = 0
            embedded_count = 0
            skipped_count = 0
            batch_paths: List[str] = []
            hash_batch: List[Any] = []
            skipped_paths: List[str] = []
            batch_start_time = time.time()

            # Random sample of file indices whose generated tags will be
            # dumped to data/clip_tag_samples.json for visual validation.
            sample_size = min(TAG_SAMPLE_COUNT, total) if vocab is not None else 0
            sample_indices: Set[int] = (
                set(random.sample(range(total), sample_size)) if sample_size else set()
            )
            sample_records: List[Dict[str, Any]] = []
            if sample_indices:
                self.logger.info(
                    f"Will dump tags for {sample_size} sampled files to "
                    f"clip_tag_samples.json (indices={sorted(sample_indices)})"
                )

            # Watchdog kills the process if a single file (or a CLIP batch)
            # takes too long. This is the only reliable way to interrupt
            # CPU-bound PyTorch inference that holds the GIL.
            watchdog = WatchdogTimer(PER_FILE_TIMEOUT, self.logger, self.queue_dir)

            # Checkpoints: the index is saved after CHECKPOINT_FILES files,
            # and no sooner than SAVE_COST_FACTOR times the last save's
            # duration after it (a save rewrites the whole index, so on a
            # large library a fixed count would spend the run saving).
            since_save = 0
            last_save_end = time.time()
            last_save_cost = 0.0
            last_progress = 0.0

            def checkpoint() -> None:
                nonlocal since_save, last_save_end, last_save_cost
                nonlocal batch_paths, hash_batch, skipped_paths
                if since_save < CHECKPOINT_FILES:
                    return
                if time.time() - last_save_end < SAVE_COST_FACTOR * last_save_cost:
                    return
                started = time.time()
                # The batch's tombstones are stamped before the save and its
                # files marked only after it succeeded; a failed stamp or
                # save carries the batch over to the next save.
                if self._stamp_rewritten_paths(
                    db_mgr, batch_paths
                ) and self._save_index(faiss_mgr, len(batch_paths)):
                    if hash_batch:
                        db_mgr.save_media_hash_batch(hash_batch)
                        hash_batch = []
                    if batch_paths:
                        db_mgr.mark_embedded(batch_paths, model_key)
                        batch_paths = []
                    if skipped_paths:
                        db_mgr.mark_embedding_skipped(skipped_paths)
                        skipped_paths = []
                last_save_end = time.time()
                last_save_cost = last_save_end - started
                since_save = 0

            def file_done() -> None:
                nonlocal processed, since_save, batch_start_time
                processed += 1
                since_save += 1
                checkpoint()
                if processed % 100 == 0:
                    elapsed = time.time() - batch_start_time
                    rate = 100 / elapsed if elapsed > 0 else 0
                    eta_seconds = (total - processed) / rate if rate > 0 else 0
                    self.logger.info(
                        f"Progress: {processed}/{total} "
                        f"({embedded_count} embedded, {skipped_count} skipped, "
                        f"{self.errors_count} errors) "
                        f"[{rate:.1f} files/sec, ETA {eta_seconds / 60:.0f}m]"
                    )
                    batch_start_time = time.time()

            def file_failed(file_path: str, error: BaseException) -> None:
                self.errors_count += 1
                self.last_error = f"{Path(file_path).name}: {error}"
                # The first ten with their traceback, into the log file
                # (stderr is a pipe the server drains, not a log).
                self.logger.error(
                    f"Failed to process {file_path}: {error}",
                    exc_info=error if self.errors_count <= 10 else None,
                )
                skipped_paths.append(file_path)
                file_done()

            def encode(batch: List[_Decoded]) -> List[Any]:
                """``(vector or None, error or None)`` per file. A batch the
                model refuses (a bad frame, out of memory) is encoded again
                one file at a time, so one file cannot fail the others."""
                frames = sum(len(d.prepared.frames) for d in batch if d.prepared)
                watchdog.start(
                    f"a batch of {len(batch)} files from {batch[0].path}",
                    timeout=PER_FILE_TIMEOUT + BATCH_TIMEOUT_PER_FRAME_S * frames,
                )
                try:
                    vectors = embedding_mgr.encode_prepared(
                        [d.prepared or PreparedMedia(d.path) for d in batch]
                    )
                    return [(v, None) for v in vectors]
                except Exception as e:
                    self.logger.warning(
                        f"CLIP batch of {len(batch)} files failed "
                        f"({type(e).__name__}); encoding them one at a time"
                    )
                finally:
                    watchdog.cancel()
                results: List[Any] = []
                for d in batch:
                    watchdog.start(d.path)
                    try:
                        [vector] = embedding_mgr.encode_prepared(
                            [d.prepared or PreparedMedia(d.path)]
                        )
                        results.append((vector, None))
                    except Exception as e:
                        results.append((None, e))
                    finally:
                        watchdog.cancel()
                return results

            def flush(batch: List[_Decoded]) -> None:
                nonlocal embedded_count, skipped_count
                if not batch:
                    return
                results = encode(batch)
                # A rename pending from a path written here would hand the
                # moved file the vector of the file embedded here.
                writing = [
                    to_posix_path(d.path)
                    for d, (vector, error) in zip(batch, results)
                    if vector is not None and error is None
                ]
                try:
                    db_mgr.drop_pending_renames_from(writing)
                except Exception as e:
                    results = [
                        (
                            (None, e)
                            if vector is not None and error is None
                            else (vector, error)
                        )
                        for vector, error in results
                    ]
                tag_rows: List[Any] = []
                vlm_paths: List[str] = []
                for d, (vector, error) in zip(batch, results):
                    if error is not None:
                        file_failed(d.path, error)
                        continue
                    try:
                        if d.prepared is not None and d.prepared.phash:
                            hash_batch.append((Path(d.path), d.prepared.phash))
                        if vector is None:
                            skipped_paths.append(d.path)
                            skipped_count += 1
                            file_done()
                            continue
                        # Appends a new path's row or overwrites an existing
                        # one; either way its tombstones are stamped with
                        # this batch, before the next save.
                        faiss_mgr.add(d.path, vector)
                        batch_paths.append(d.path)
                        embedded_count += 1

                        # CLIP tagging -- one matmul against the pre-encoded
                        # vocabulary; the rows are written once per batch.
                        # Skipped when tag_with_vlm=True: the Tagging
                        # process drains the queue instead.
                        if vocab is not None and not tag_with_vlm:
                            tags = select_tags(
                                vector,
                                vocab,
                                top_k=TAG_TOP_K,
                                threshold=TAG_THRESHOLD,
                            )
                            if tags:
                                tag_rows.append(
                                    (d.path, [term for term, _a, _s in tags])
                                )
                            if d.index in sample_indices:
                                sample_records.append(
                                    {
                                        "file_path": d.path,
                                        "tags": [
                                            {
                                                "term": term,
                                                "axis": axis,
                                                "score": round(score, 4),
                                            }
                                            for term, axis, score in tags
                                        ],
                                    }
                                )
                        # Qwen3-VL is image-only: videos never enter.
                        if tag_with_vlm and not d.is_video:
                            vlm_paths.append(d.path)
                    except Exception as e:
                        file_failed(d.path, e)
                        continue
                    file_done()
                if tag_rows:
                    db_mgr.add_clip_tag_indices_batch(tag_rows)
                self._enqueue_batch_for_vlm(db_mgr, vlm_paths)

            # Files are decoded (and pHashed) in decode processes ahead of
            # the GPU (threads as the fallback), then taken in order and
            # encoded FILES_PER_BATCH at a time.
            def thread_pool() -> Tuple[Executor, Callable[[int], "Future[_Decoded]"]]:
                workers = _decode_worker_count(task.get("decode_workers"))
                self.logger.info(f"Decoding on {workers} threads")
                threads = ThreadPoolExecutor(
                    max_workers=workers, thread_name_prefix="embed-decode"
                )
                return threads, lambda i: threads.submit(
                    _decode_file,
                    embedding_mgr,
                    i,
                    file_paths[i],
                    compute_phash,
                    num_keyframes,
                )

            def process_pool(
                preparer: MediaPreparer,
            ) -> Tuple[Executor, Callable[[int], "Future[_Decoded]"]]:
                workers = _decode_worker_count(
                    task.get("decode_workers"), processes=True
                )
                self.logger.info(f"Decoding in {workers} processes")
                processes = ProcessPoolExecutor(
                    max_workers=workers,
                    mp_context=multiprocessing.get_context("spawn"),
                    initializer=_init_decode_process,
                    initargs=(preparer,),
                )
                return processes, lambda i: processes.submit(
                    _decode_in_process, i, file_paths[i], compute_phash, num_keyframes
                )

            if embedding_mgr.pin_cpu_threads_for_gpu():
                self.logger.info("CLIP on the GPU: torch CPU ops pinned to 1 thread")

            pool: Executor
            if preparer is not None:
                try:
                    pool, submit = process_pool(preparer)
                except Exception as e:
                    self.logger.warning(
                        f"Decode processes unavailable ({type(e).__name__}: {e}); "
                        f"decoding on threads"
                    )
                    pool, submit = thread_pool()
            else:
                pool, submit = thread_pool()
            self.logger.info(
                f"Starting file processing loop "
                f"({FILES_PER_BATCH} files per CLIP batch)"
            )

            pending: Deque[Tuple[int, "Future[_Decoded]"]] = deque()
            next_index = 0
            batch: List[_Decoded] = []
            prefetch = FILES_PER_BATCH * PREFETCH_BATCHES
            try:
                while True:
                    if self._check_cancelled():
                        self.logger.info("Cancelled by user")
                        self._write_progress(processed, total, "cancelled")
                        break
                    while next_index < total and len(pending) < prefetch:
                        pending.append((next_index, submit(next_index)))
                        next_index += 1
                    if not pending:
                        break
                    head_index, head = pending[0]
                    # The head was submitted first, so it started first: its
                    # wait is its own decode time.
                    watchdog.start(file_paths[head_index])
                    try:
                        decoded = head.result()
                    except BrokenProcessPool as e:
                        # A decode process died (out of memory, a crash in a
                        # native decoder): finish the run on threads.
                        self.logger.warning(
                            f"Decode processes failed ({e}); decoding the "
                            f"remaining files on threads"
                        )
                        pool.shutdown(wait=False, cancel_futures=True)
                        pool, submit = thread_pool()
                        pending = deque((i, submit(i)) for i, _ in pending)
                        continue
                    finally:
                        watchdog.cancel()
                    pending.popleft()
                    if decoded.prepared is not None:
                        log_notes(decoded.prepared)

                    now = time.time()
                    if now - last_progress >= PROGRESS_INTERVAL_S:
                        self._write_progress(
                            decoded.index,
                            total,
                            "processing",
                            current_file=Path(decoded.path).name,
                        )
                        last_progress = now
                    self.logger.debug(
                        f"[{decoded.index + 1}/{total}] "
                        f"{'VIDEO' if decoded.is_video else 'IMAGE'} "
                        f"{decoded.size_mb:.1f}MB {decoded.path}"
                    )

                    if decoded.missing:
                        self.logger.warning(f"Skipping missing file: {decoded.path}")
                        skipped_paths.append(decoded.path)
                        skipped_count += 1
                        file_done()
                        continue
                    if decoded.error is not None:
                        file_failed(decoded.path, decoded.error)
                        continue
                    if decoded.elapsed > SLOW_FILE_THRESHOLD:
                        self.logger.warning(
                            f"Slow file ({decoded.elapsed:.1f}s): {decoded.path} "
                            f"({decoded.size_mb:.1f}MB, "
                            f"{'video' if decoded.is_video else 'image'})"
                        )
                    batch.append(decoded)
                    if len(batch) >= FILES_PER_BATCH:
                        flush(batch)
                        batch = []
                if not self.cancelled:
                    flush(batch)
            finally:
                watchdog.cancel()
                pool.shutdown(wait=True, cancel_futures=True)

            # Final save, after the stamp of the batch's tombstones. Without
            # the stamp nothing is saved: the run fails and the batch's files
            # are embedded again next time. They are marked only once the
            # save succeeded.
            self.logger.info("Saving final batch...")
            if not self._stamp_rewritten_paths(db_mgr, batch_paths):
                raise RuntimeError(
                    "could not mark the deleted items at re-embedded paths; "
                    "the index was not saved"
                )
            saved = self._save_index(faiss_mgr, len(batch_paths))
            if not saved:
                # The run still ends "complete"; its progress says the save
                # failed (the files are embedded again by the next run).
                self.errors_count += 1
                self.last_error = (
                    f"Could not save the FAISS index: {len(batch_paths)} embedded "
                    f"file(s) are embedded again by the next run"
                )
            if hash_batch:
                db_mgr.save_media_hash_batch(hash_batch)
            if batch_paths and saved:
                db_mgr.mark_embedded(batch_paths, model_key)
            if skipped_paths:
                db_mgr.mark_embedding_skipped(skipped_paths)

            # Dump CLIP-tag samples for visual validation before unloading
            # the model in case we need to re-encode anything. Lives under
            # data/ (not data/vocabulary/) per the user's spec.
            if sample_records:
                samples_path = vocab_dir.parent / "clip_tag_samples.json"
                try:
                    samples_path.write_text(
                        json.dumps(
                            {
                                "model_key": model_key,
                                "top_k": TAG_TOP_K,
                                "threshold": TAG_THRESHOLD,
                                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                                "samples": sample_records,
                            },
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
                    self.logger.info(
                        f"Wrote {len(sample_records)} CLIP-tag samples to "
                        f"{samples_path}"
                    )
                except Exception as e:
                    self.logger.error(f"Failed to write tag samples: {e}")

            # Unload model to free GPU memory
            embedding_mgr.unload_model()

            if not self.cancelled:
                self._write_progress(processed, total, "complete")
                self.logger.info(
                    f"Embedding computation complete: "
                    f"{processed}/{total} processed, "
                    f"{embedded_count} embedded, "
                    f"{skipped_count} skipped, "
                    f"{self.errors_count} errors"
                )

        except Exception as e:
            error_msg = f"{type(e).__name__}: {e}"
            # Write error to progress file FIRST, before any logging (which
            # may itself fail, e.g. on a full disk), so the parent learns of
            # it whatever happens next.
            _write_progress_fatal(self.queue_dir, error_msg)
            self.logger.error(f"Worker failed with unhandled exception: {error_msg}")
            self.logger.error(traceback.format_exc())

        self.logger.info("Embedding worker exiting")
        self.logger.info("=" * 60)
        # Ensure all log handlers are flushed
        logging.shutdown()


def setup_logging(queue_dir: Path) -> None:
    """Set up logging for the worker process."""
    log_dir = get_logs_dir()
    log_dir.mkdir(parents=True, exist_ok=True)

    log_file = log_dir / "embedding_worker.log"

    handler = rotating_file_handler(
        log_file, fmt="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )

    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.INFO)
    # ``warnings.warn`` (torch, open_clip, PIL) into the log file, not onto
    # stderr: the server drains stderr into its own log.
    logging.captureWarnings(True)

    # Log the startup information
    root_logger.info(f"Embedding worker process started (PID={os.getpid()})")
    root_logger.info(f"Log file: {log_file}")
    root_logger.info(f"Queue dir: {queue_dir}")
    root_logger.info(f"Python: {sys.executable}")
    root_logger.info(f"Platform: {platform.platform()}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python embedding_worker.py <queue_dir>", file=sys.stderr)
        sys.exit(1)

    queue_dir = Path(sys.argv[1])
    setup_logging(queue_dir)

    try:
        worker = EmbeddingWorker(queue_dir)
        worker.run()
    except Exception as e:
        # Catch-all for any unhandled exception, including import errors
        # triggered lazily during construction or run().
        error_msg = f"{type(e).__name__}: {e}"
        # Write progress FIRST so the parent process can surface the error,
        # then log (logging to file is safe but must come second).
        _write_progress_fatal(queue_dir, error_msg)
        logging.getLogger("embedding_worker").error(
            f"Fatal worker error: {error_msg}\n{traceback.format_exc()}"
        )
        logging.shutdown()
        sys.exit(1)
