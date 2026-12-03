from pathlib import Path
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Dict, List, Optional, Callable, Set, Tuple, Any
from queue import Queue
from threading import Thread
import logging
from PIL import Image, ImageOps
from datetime import datetime
import threading
import queue
import time
from metascan.utils.startup_profiler import log_startup
from metascan.core.media import Media, LoRA, PhotoExposure as MediaPhotoExposure
from metascan.core.database_sqlite import DatabaseManager
from metascan.extractors import MetadataExtractorManager
from metascan.core.phash_utils import compute_phash_for_file
from metascan.core.upscale_store import original_for
from metascan.cache.thumbnail import ThumbnailCache
from metascan.utils.heic import register_heif_opener
from metascan.core.photo_exif import (
    PhotoExif,
    PhotoExposure as PhotoExifExposure,
    extract_photo_exif,
)

register_heif_opener()

try:
    import ffmpeg  # noqa: F401

    HAS_FFMPEG_PYTHON = True
except ImportError:
    HAS_FFMPEG_PYTHON = False

logger = logging.getLogger(__name__)

# Files a folder scan ingests at a time (Scanner.scan_directory). A file's
# ingest is mostly waiting on the disk and on the ExifTool / ffprobe /
# ffmpeg processes it starts (measured: ~185 / 50 / 80 ms each to start on
# Windows), so a handful of threads overlap it without loading the CPU.
SCAN_INGEST_WORKERS = 8
# Files handed out ahead per worker.
SCAN_IN_FLIGHT_PER_WORKER = 2


def _photo_exposure_to_media(src: PhotoExifExposure) -> "MediaPhotoExposure":
    """Convert metascan.core.photo_exif.PhotoExposure -> metascan.core.media.PhotoExposure.

    They have identical shape; lives in two modules so photo_exif stays pure
    (no Media/dataclass-json dependency)."""
    return MediaPhotoExposure(
        shutter_speed=src.shutter_speed,
        aperture=src.aperture,
        iso=src.iso,
        flash=src.flash,
        focal_length=src.focal_length,
        focal_length_35mm=src.focal_length_35mm,
    )


class Scanner:
    SUPPORTED_EXTENSIONS = {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".heic",
        ".heif",
        ".mp4",
        ".webm",
        ".mov",
    }

    def __init__(
        self,
        db_manager: DatabaseManager,
        thumbnail_cache: Optional[ThumbnailCache] = None,
    ):
        self.db_manager = db_manager
        self.extractor_manager = MetadataExtractorManager()
        self.thumbnail_cache = thumbnail_cache

    def scan_directory(  # noqa: C901
        self,
        directory: str,
        recursive: bool = True,
        progress_callback: Optional[Callable] = None,
        full_scan: bool = False,
        ingest_workers: Optional[int] = None,
    ) -> int:
        """Ingest the folder's media files (only those not in the database
        unless ``full_scan``) and return how many were saved.

        ``ingest_workers`` files are ingested at a time (default
        ``SCAN_INGEST_WORKERS``; 1 is one after another). Most of a file's
        ingest is waiting -- on the disk, and on the ExifTool / ffprobe /
        ffmpeg processes it starts -- so threads overlap it.
        ``progress_callback(current, total, path)`` is called, on this
        thread, before each file is handed out; False stops handing out
        files, and the ones already started finish."""
        dir_path = Path(directory)
        if not dir_path.exists():
            raise ValueError(f"Directory does not exist: {directory}")

        existing_paths = (
            set() if full_scan else self.db_manager.get_existing_file_paths()
        )

        media_files = self._find_media_files(dir_path, recursive)

        if not full_scan and existing_paths:
            original_count = len(media_files)
            media_files = [f for f in media_files if str(f) not in existing_paths]
            skipped_count = original_count - len(media_files)
            if skipped_count > 0:
                logger.info(
                    f"Skipping {skipped_count} files that already exist in database"
                )

        total_files = len(media_files)

        logger.info(f"Processing {total_files} new/updated media files in {directory}")

        processed_count = self._ingest_files(
            media_files, progress_callback, ingest_workers
        )

        logger.info(f"Successfully processed {processed_count} new/updated media files")
        return processed_count

    def _ingest_files(
        self,
        media_files: List[Path],
        progress_callback: Optional[Callable],
        workers: Optional[int],
    ) -> int:
        """``ingest_file`` over ``media_files``, ``workers`` at a time; the
        number saved. A file that raises is logged and skipped."""
        total = len(media_files)
        n_workers = max(1, min(workers or SCAN_INGEST_WORKERS, total or 1))

        def one(file_path: Path) -> bool:
            try:
                return self.ingest_file(file_path) is not None
            except Exception as e:
                logger.error(f"Failed to process {file_path}: {e}")
                return False

        def go_on(i: int, file_path: Path) -> bool:
            if progress_callback is None:
                return True
            try:
                if progress_callback(i + 1, total, file_path) is False:
                    logger.info("Scanning cancelled by user")
                    return False
            except Exception as e:
                logger.error(f"Failed to process {file_path}: {e}")
            return True

        processed = 0
        if n_workers == 1:
            for i, file_path in enumerate(media_files):
                if not go_on(i, file_path):
                    break
                processed += one(file_path)
            return processed

        # At most a few files per worker handed out ahead: a cancel stops
        # soon, and the progress shown stays close to the work done.
        max_in_flight = n_workers * SCAN_IN_FLIGHT_PER_WORKER
        in_flight: "Set[Future[bool]]" = set()
        with ThreadPoolExecutor(
            max_workers=n_workers, thread_name_prefix="scan-ingest"
        ) as pool:
            try:
                for i, file_path in enumerate(media_files):
                    while len(in_flight) >= max_in_flight:
                        finished, in_flight = wait(
                            in_flight, return_when=FIRST_COMPLETED
                        )
                        processed += sum(f.result() for f in finished)
                    if not go_on(i, file_path):
                        break
                    in_flight.add(pool.submit(one, file_path))
            finally:
                for future in in_flight:
                    processed += future.result()
        return processed

    def ingest_file(self, file_path: Path) -> Optional[Media]:
        """Process, persist, hash, and thumbnail one media file.

        This is the whole single-file ingest sequence, extracted from
        ``scan_directory`` so callers with a single known file — the
        ComfyUI output pipeline, for one — do not have to duplicate it or
        reach into ``_process_media_file``.

        Returns the persisted Media, or None if the file could not be
        read as media.
        """
        media = self._process_media_file(file_path)
        if media is None:
            return None

        self.db_manager.save_media(media)

        try:
            phash = compute_phash_for_file(file_path)
            if phash:
                self.db_manager.save_media_hash(file_path, phash)
        except Exception as e:
            logger.debug(f"pHash computation failed for {file_path}: {e}")

        if self.thumbnail_cache:
            try:
                thumbnail_path = self.thumbnail_cache.get_or_create_thumbnail(file_path)
                if not thumbnail_path:
                    logger.debug(f"Failed to generate thumbnail for {file_path}")
            except Exception as e:
                logger.warning(f"Thumbnail generation failed for {file_path}: {e}")

        return media

    def _find_media_files(self, directory: Path, recursive: bool) -> List[Path]:
        media_files: List[Path] = []

        if recursive:
            for ext in self.SUPPORTED_EXTENSIONS:
                media_files.extend(directory.rglob(f"*{ext}"))
                media_files.extend(directory.rglob(f"*{ext.upper()}"))
        else:
            for ext in self.SUPPORTED_EXTENSIONS:
                media_files.extend(directory.glob(f"*{ext}"))
                media_files.extend(directory.glob(f"*{ext.upper()}"))

        media_files = list(set(media_files))
        media_files.sort()

        return media_files

    def _read_image_info_and_exif(self, file_path: Path) -> Tuple[
        Tuple[Optional[int], Optional[int], Optional[str]],
        Optional[PhotoExif],
        Optional[int],
    ]:
        """Open a still image once. Returns ((width, height, format),
        photo_exif, orientation_tag). A PNG with no eXIf chunk before its
        image data (an AI render) is decoded here, once, on purpose:
        Pillow's PNG getexif() loads the image to look for one after it, and
        that decode is what turns away a PNG whose image data is cut short
        or corrupt, so keep it. The extractors decode only a PNG with text
        or EXIF after its image data (``metascan/utils/png_chunks.py``).
        Other formats are decoded only when an EXIF orientation needs
        exif_transpose.
        """
        if file_path.suffix.lower() in {".mp4", ".webm", ".mov"}:
            return (None, None, None), None, None
        try:
            with Image.open(file_path) as img:
                fmt = img.format
                photo_exif, orientation = extract_photo_exif(img.getexif())
                # Only call exif_transpose when there's actually a rotation
                # to apply. Pillow's exif_transpose forces a full pixel
                # decode on every call, which is wasteful for the common
                # case (AI-gen PNGs with no orientation tag, or
                # Orientation=1 which is the identity transform).
                if orientation is not None and orientation in (2, 3, 4, 5, 6, 7, 8):
                    transposed = ImageOps.exif_transpose(img)
                    width, height = transposed.width, transposed.height
                else:
                    width, height = img.width, img.height
                return (width, height, fmt), photo_exif, orientation
        except Exception as exc:
            logger.error("Failed to read image info/EXIF for %s: %s", file_path, exc)
            return (None, None, None), None, None

    def _process_media_file(self, file_path: Path) -> Optional[Media]:  # noqa: C901
        """Process a single media file and extract metadata"""
        try:
            stat = file_path.stat()

            # Single image open: dimensions, format, photo EXIF, and
            # orientation all come back from one read.
            if file_path.suffix.lower() in {".mp4", ".webm", ".mov"}:
                width, height, format_name = self._get_video_info(file_path)
                photo_exif, orientation_tag = None, None
            else:
                (width, height, format_name), photo_exif, orientation_tag = (
                    self._read_image_info_and_exif(file_path)
                )

            if not width or not height:
                return None

            # An upscaled file's graph is the upscale workflow's: what it is
            # a picture of, and how it was made, comes from the original.
            original = self._kept_original(file_path, stat.st_size)
            metadata_source = original or file_path
            if original is not None and not self._is_video_path(file_path):
                _, photo_exif, _ = self._read_image_info_and_exif(original)

            # Create media object
            media = Media(
                file_path=file_path,
                file_size=stat.st_size,
                width=width,
                height=height,
                format=format_name or "UNKNOWN",
                created_at=datetime.fromtimestamp(stat.st_ctime),
                modified_at=datetime.fromtimestamp(stat.st_mtime),
            )

            media.camera_make = photo_exif.camera_make if photo_exif else None
            media.camera_model = photo_exif.camera_model if photo_exif else None
            media.lens_model = photo_exif.lens_model if photo_exif else None
            media.datetime_original = (
                photo_exif.datetime_original if photo_exif else None
            )
            media.gps_latitude = photo_exif.gps_latitude if photo_exif else None
            media.gps_longitude = photo_exif.gps_longitude if photo_exif else None
            media.gps_altitude = photo_exif.gps_altitude if photo_exif else None
            media.orientation = orientation_tag
            media.photo_exposure = (
                _photo_exposure_to_media(photo_exif.exposure)
                if photo_exif and photo_exif.exposure is not None
                else None
            )

            metadata = self.extractor_manager.extract_metadata(metadata_source)
            if metadata:
                # Update media object with extracted metadata
                media.metadata_source = metadata.get("source")
                media.prompt = metadata.get("prompt")
                media.negative_prompt = metadata.get("negative_prompt")

                # Handle model field - convert to list if needed
                model_value = metadata.get("models") or metadata.get("model")
                if model_value:
                    if isinstance(model_value, list):
                        media.model = model_value
                    elif isinstance(model_value, str):
                        media.model = [model_value]
                    else:
                        media.model = []
                else:
                    media.model = []

                media.sampler = metadata.get("sampler")
                media.scheduler = metadata.get("scheduler")
                media.steps = metadata.get("steps")
                media.cfg_scale = metadata.get("cfg_scale")
                media.seed = metadata.get("seed")

                media.frame_rate = metadata.get("frame_rate")
                media.duration = metadata.get("duration")
                media.video_length = metadata.get("video_length")

                media.generation_data = metadata.get("raw_metadata", {})

                if "loras" in metadata:
                    loras_data = metadata["loras"]
                    for lora_data in loras_data:
                        if isinstance(lora_data, dict) and "lora_name" in lora_data:
                            lora = LoRA(
                                lora_name=lora_data["lora_name"],
                                lora_weight=lora_data.get("lora_weight", 1.0),
                            )
                            media.loras.append(lora)

            if original is not None and self._is_video_path(file_path):
                # A workflow may change the frame rate: timing is this file's.
                timing = self._video_timing(file_path)
                media.frame_rate = timing["frame_rate"] or media.frame_rate
                media.duration = timing["duration"] or media.duration
                media.video_length = timing["video_length"] or media.video_length

            # Populate tag set from the prompt so it shows up in the Tags
            # filter. Previously PromptTokenizer ran only during index
            # generation and wrote to indices(index_type='prompt', ...),
            # never to indices(index_type='tag', ...), which is why the
            # Tags facet was empty in the UI.
            if media.prompt:
                try:
                    media.tags = sorted(
                        self.db_manager.prompt_tokenizer.tokenize(media.prompt)
                    )
                except Exception as e:
                    logger.debug(f"Prompt tokenization failed for {file_path}: {e}")

            return media

        except Exception as e:
            logger.error(f"Failed to process media file {file_path}: {e}")
            return None

    @staticmethod
    def _is_video_path(file_path: Path) -> bool:
        return file_path.suffix.lower() in {".mp4", ".webm", ".mov"}

    def _kept_original(self, file_path: Path, size: int) -> Optional[Path]:
        """The original of an upscaled file (``upscale_store.original_for``).
        A failure here must not cost the file: it reads as not upscaled."""
        try:
            return original_for(self.db_manager, file_path, size)
        except Exception as exc:
            logger.warning("upscale record lookup failed: %s", type(exc).__name__)
            return None

    @staticmethod
    def _video_timing(file_path: Path) -> Dict[str, Any]:
        """``frame_rate``, ``duration`` and ``video_length`` as ffprobe sees
        them, each None when it cannot say."""
        from metascan.utils.ffmpeg_utils import probe_with_timeout

        out: Dict[str, Any] = {
            "frame_rate": None,
            "duration": None,
            "video_length": None,
        }
        probe = probe_with_timeout(str(file_path))
        if not probe:
            return out
        stream: Dict[str, Any] = next(
            (s for s in probe.get("streams", []) if s.get("codec_type") == "video"),
            {},
        )
        try:
            top, _, bottom = str(stream.get("avg_frame_rate") or "").partition("/")
            if top and bottom and float(bottom):
                out["frame_rate"] = float(top) / float(bottom) or None
        except ValueError:
            pass
        try:
            raw = (probe.get("format") or {}).get("duration") or stream.get("duration")
            out["duration"] = float(raw) if raw else None
        except (TypeError, ValueError):
            pass
        try:
            raw = stream.get("nb_frames")
            out["video_length"] = int(raw) if raw else None
        except (TypeError, ValueError):
            pass
        return out

    def read_technical(self, file_path: Path) -> Dict[str, Any]:
        """The facts of one file a media row holds, for a swap: size, time,
        dimensions, format and (a video) timing. Raises ValueError when the
        file cannot be read as media."""
        stat = file_path.stat()
        if self._is_video_path(file_path):
            width, height, format_name = self._get_video_info(file_path)
            timing = self._video_timing(file_path)
        else:
            (width, height, format_name), _, _ = self._read_image_info_and_exif(
                file_path
            )
            timing = {"frame_rate": None, "duration": None, "video_length": None}
        if not width or not height:
            raise ValueError("not a readable image or video")
        return {
            "width": width,
            "height": height,
            "file_size": stat.st_size,
            "format": format_name or "UNKNOWN",
            "modified_at": datetime.fromtimestamp(stat.st_mtime).isoformat(),
            **timing,
        }

    def _get_media_info(
        self, file_path: Path
    ) -> Tuple[Optional[int], Optional[int], Optional[str]]:
        """Video-only path. For images use ``_read_image_info_and_exif``."""
        if file_path.suffix.lower() in {".mp4", ".webm", ".mov"}:
            return self._get_video_info(file_path)
        # Fallback for callers that expect the legacy 3-tuple. Image callers
        # in this module should prefer _read_image_info_and_exif which avoids
        # a second image open.
        info, _photo, _orient = self._read_image_info_and_exif(file_path)
        return info

    def _get_video_info(
        self, file_path: Path
    ) -> Tuple[Optional[int], Optional[int], Optional[str]]:
        try:
            if HAS_FFMPEG_PYTHON:
                result = self._get_video_info_python(file_path)
                if result and result[0] and result[1]:  # Valid width and height
                    return result

            return self._get_video_info_subprocess(file_path)

        except Exception as e:
            logger.error(f"Failed to get video info for {file_path}: {e}")
            return self._get_video_info_fallback(file_path)

    def _get_video_info_python(
        self, file_path: Path
    ) -> Tuple[Optional[int], Optional[int], Optional[str]]:
        try:
            from metascan.utils.ffmpeg_utils import probe_with_timeout

            probe = probe_with_timeout(str(file_path))
            if not probe:
                return None, None, None

            video_stream = None
            for stream in probe["streams"]:
                if stream["codec_type"] == "video":
                    video_stream = stream
                    break

            if video_stream:
                width = video_stream.get("width")
                height = video_stream.get("height")
                if width and height:
                    return width, height, "MP4"

            return None, None, None

        except Exception as e:
            logger.debug(f"python-ffmpeg unexpected error for {file_path}: {e}")
            return None, None, None

    def _get_video_info_subprocess(
        self, file_path: Path
    ) -> Tuple[Optional[int], Optional[int], Optional[str]]:
        try:
            import subprocess
            import json

            # Use ffprobe to get video dimensions
            cmd = [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_streams",
                "-select_streams",
                "v:0",
                str(file_path),
            ]

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            if result.returncode != 0:
                return self._get_video_info_fallback(file_path)

            data = json.loads(result.stdout)
            if "streams" in data and len(data["streams"]) > 0:
                stream = data["streams"][0]
                width = stream.get("width")
                height = stream.get("height")
                return width, height, "MP4"

            return None, None, None

        except Exception as e:
            logger.error(f"Subprocess video info failed for {file_path}: {e}")
            return self._get_video_info_fallback(file_path)

    def _get_video_info_fallback(
        self, file_path: Path
    ) -> Tuple[Optional[int], Optional[int], Optional[str]]:
        try:
            # Try using exiftool if available
            import subprocess

            result = subprocess.run(
                ["exiftool", "-ImageWidth", "-ImageHeight", "-json", str(file_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            if result.returncode == 0:
                import json

                data = json.loads(result.stdout)
                if data and len(data) > 0:
                    item = data[0]
                    width = item.get("ImageWidth")
                    height = item.get("ImageHeight")
                    if width and height:
                        return width, height, "MP4"

            logger.warning(
                f"Could not determine video dimensions for {file_path}, using defaults"
            )
            return 1920, 1080, "MP4"

        except Exception as e:
            logger.error(f"Fallback video info extraction failed for {file_path}: {e}")
            return 1920, 1080, "MP4"


class ThreadedScanner:
    def __init__(
        self,
        db_manager: DatabaseManager,
        num_workers: int = 4,
        batch_size: int = 10,
        thumbnail_cache: Optional[ThumbnailCache] = None,
    ):
        log_startup("    ThreadedScanner.__init__: Starting")
        self.db_manager = db_manager
        log_startup("    ThreadedScanner: Creating MetadataExtractorManager...")
        self.extractor_manager = MetadataExtractorManager()
        self.num_workers = num_workers
        self.batch_size = batch_size
        self.thumbnail_cache = thumbnail_cache
        log_startup("    ThreadedScanner.__init__: Complete")

        self.file_queue: Queue[Optional[Path]] = queue.Queue(maxsize=500)
        self.result_queue: Queue[Tuple[Path, Optional[Media]]] = queue.Queue(
            maxsize=500
        )

        self.workers: List[Thread] = []
        self.producer_thread: Optional[Thread] = None
        self.writer_thread: Optional[Thread] = None
        self.stop_event = threading.Event()
        self.stats_lock = threading.Lock()

        self.total_files = 0
        self.files_processed = 0
        self.files_saved = 0
        self.progress_callback: Optional[Callable] = None

    def scan_directory(
        self,
        directory: str,
        recursive: bool = True,
        progress_callback: Optional[Callable] = None,
        full_scan: bool = False,
    ) -> int:
        dir_path = Path(directory)
        if not dir_path.exists():
            raise ValueError(f"Directory does not exist: {directory}")

        self._reset_scanner_state()
        self.progress_callback = progress_callback

        try:
            existing_paths = (
                set() if full_scan else self.db_manager.get_existing_file_paths()
            )

            media_files = self._find_media_files(dir_path, recursive)

            if not full_scan and existing_paths:
                original_count = len(media_files)
                media_files = [f for f in media_files if str(f) not in existing_paths]
                skipped_count = original_count - len(media_files)
                if skipped_count > 0:
                    logger.info(
                        f"Skipping {skipped_count} files that already exist in database"
                    )

            self.total_files = len(media_files)
            self.files_processed = 0
            self.files_saved = 0

            if self.total_files == 0:
                logger.info(f"No new media files found in {directory}")
                return 0

            logger.info(
                f"Processing {self.total_files} new/updated media files in {directory}"
            )

            # Start threads
            self._start_threads(media_files)

            # Wait for completion
            self._wait_for_completion()

            logger.info(f"Successfully processed {self.files_saved} media files")
            return self.files_saved

        except Exception as e:
            logger.error(f"Error during threaded scanning: {e}")
            self.stop_scanning()
            raise
        finally:
            self._cleanup_threads()

    def stop_scanning(self) -> None:
        logger.info("Stopping threaded scanner...")
        self.stop_event.set()

    def _find_media_files(self, directory: Path, recursive: bool) -> List[Path]:
        media_files: List[Path] = []
        supported_extensions = Scanner.SUPPORTED_EXTENSIONS

        if recursive:
            for ext in supported_extensions:
                media_files.extend(directory.rglob(f"*{ext}"))
                media_files.extend(directory.rglob(f"*{ext.upper()}"))
        else:
            for ext in supported_extensions:
                media_files.extend(directory.glob(f"*{ext}"))
                media_files.extend(directory.glob(f"*{ext.upper()}"))

        media_files = list(set(media_files))
        media_files.sort()
        return media_files

    def _start_threads(self, media_files: List[Path]) -> None:
        self.producer_thread = threading.Thread(
            target=self._producer_worker, args=(media_files,), name="FileProducer"
        )
        self.producer_thread.start()

        self.workers = []
        for i in range(self.num_workers):
            worker = threading.Thread(
                target=self._file_worker, name=f"FileWorker-{i+1}"
            )
            worker.start()
            self.workers.append(worker)

        self.writer_thread = threading.Thread(
            target=self._database_writer, name="DatabaseWriter"
        )
        self.writer_thread.start()

    def _producer_worker(self, media_files: List[Path]) -> None:  # noqa: C901
        files_added = 0
        try:
            for file_path in media_files:
                if self.stop_event.is_set():
                    break

                retry_count = 0
                while not self.stop_event.is_set() and retry_count < 10:
                    try:
                        self.file_queue.put(file_path, timeout=2.0)
                        files_added += 1
                        break  # Successfully added, move to next file
                    except queue.Full:
                        # Queue is full, wait a bit and retry
                        retry_count += 1
                        if retry_count >= 10:
                            logger.error(
                                f"Failed to add file to queue after 10 retries: {file_path}"
                            )
                            break
                        logger.debug(f"File queue full, retry {retry_count}/10...")
                        time.sleep(0.5)  # Wait longer between retries

            logger.debug(
                f"Producer added {files_added}/{len(media_files)} files to queue"
            )

            sentinels_added = 0
            for i in range(self.num_workers):
                retry_count = 0
                while not self.stop_event.is_set() and retry_count < 20:
                    try:
                        self.file_queue.put(None, timeout=2.0)
                        sentinels_added += 1
                        break  # Successfully added sentinel
                    except queue.Full:
                        # Queue is full, wait a bit and retry
                        retry_count += 1
                        if retry_count >= 20:
                            logger.error(
                                f"Failed to add sentinel {i+1}/{self.num_workers} after 20 retries"
                            )
                            break
                        logger.debug(
                            f"File queue full while adding sentinel {i+1}, retry {retry_count}/20..."
                        )
                        time.sleep(1.0)  # Wait longer for queue to drain

            logger.debug(
                f"Producer added {sentinels_added}/{self.num_workers} sentinels"
            )

        except Exception as e:
            logger.error(f"Producer thread error: {e}")
            import traceback

            logger.error(f"Producer thread traceback: {traceback.format_exc()}")
            self.stop_event.set()
        finally:
            logger.debug("Producer thread exiting")

    def _file_worker(self) -> None:  # noqa: C901
        scanner = Scanner(self.db_manager, thumbnail_cache=self.thumbnail_cache)
        worker_id = threading.current_thread().name
        files_processed_by_worker = 0

        try:
            while not self.stop_event.is_set():
                file_path = None
                try:
                    # Get file from queue with timeout
                    file_path = self.file_queue.get(timeout=2.0)

                    # Check for sentinel value (end of work)
                    if file_path is None:
                        logger.debug(f"{worker_id} received sentinel, exiting")
                        self.file_queue.task_done()
                        break

                    # Process the file - catch all exceptions to ensure we always send a result
                    media = None
                    try:
                        media = scanner._process_media_file(file_path)
                        if media:
                            files_processed_by_worker += 1
                    except Exception as e:
                        # Log the error but continue processing
                        logger.debug(f"{worker_id} failed to process {file_path}: {e}")
                        media = None

                    # Update progress
                    with self.stats_lock:
                        self.files_processed += 1
                        if self.progress_callback:
                            try:
                                should_continue = self.progress_callback(
                                    self.files_processed, self.total_files, file_path
                                )
                                if should_continue is False:
                                    logger.info(
                                        f"{worker_id} cancelled by progress callback"
                                    )
                                    self.stop_event.set()
                                    # Still add result to queue even if cancelled
                                    self._put_result_with_timeout((file_path, media))
                                    self.file_queue.task_done()
                                    break
                            except Exception as e:
                                logger.error(
                                    f"{worker_id} progress callback error: {e}"
                                )

                    # Always add result to result queue (even if None)
                    # This ensures the database writer knows about all files
                    if not self._put_result_with_timeout((file_path, media)):
                        logger.error(
                            f"{worker_id} failed to add result for {file_path}"
                        )

                    # Mark task as done
                    self.file_queue.task_done()

                except queue.Empty:
                    # Timeout is normal, just check stop event and continue
                    continue
                except Exception as e:
                    # Unexpected error - log it but try to continue
                    logger.error(f"{worker_id} unexpected error: {e}")
                    # Try to mark task done and add failed result if we have a file_path
                    if file_path is not None:
                        try:
                            self._put_result_with_timeout((file_path, None))
                            self.file_queue.task_done()
                        except Exception as cleanup_error:
                            logger.error(f"{worker_id} cleanup error: {cleanup_error}")

        except Exception as e:
            logger.error(f"{worker_id} fatal error: {e}")
            import traceback

            logger.error(f"{worker_id} traceback: {traceback.format_exc()}")
            self.stop_event.set()
        finally:
            logger.debug(
                f"{worker_id} exiting, processed {files_processed_by_worker} files successfully"
            )

    def _database_writer(self) -> None:  # noqa: C901
        batch = []
        last_write_time = time.time()
        batch_timeout = 2.0  # Write batch every 2 seconds even if not full
        results_processed = 0
        files_written = 0
        files_failed = 0

        logger.debug(
            f"Database writer starting, expecting up to {self.total_files} files"
        )

        try:
            while not self.stop_event.is_set():
                try:
                    result_tuple = self.result_queue.get(timeout=1.0)
                    file_path, media = result_tuple
                    results_processed += 1

                    # Add valid media to batch
                    if media is not None:
                        batch.append(media)
                        files_written += 1
                    else:
                        files_failed += 1
                        logger.debug(f"Skipped failed file: {file_path}")

                    current_time = time.time()

                    # Write batch if it's full or timeout reached
                    if len(batch) >= self.batch_size or (
                        batch and current_time - last_write_time >= batch_timeout
                    ):
                        if batch:
                            saved_count = self.db_manager.save_media_batch(batch)

                            # Compute pHashes for saved media
                            if saved_count > 0:
                                self._compute_phashes_for_batch(batch[:saved_count])

                            # Generate thumbnails for successfully saved media files
                            if self.thumbnail_cache and saved_count > 0:
                                self._generate_thumbnails_for_batch(batch[:saved_count])

                            with self.stats_lock:
                                self.files_saved += saved_count

                            logger.debug(f"Saved batch of {saved_count} media files")
                            batch.clear()
                            last_write_time = current_time

                    self.result_queue.task_done()

                    if results_processed % 100 == 0:
                        logger.debug(
                            f"Database writer processed {results_processed}/{self.total_files} results"
                        )

                except queue.Empty:
                    current_time = time.time()
                    if batch and current_time - last_write_time >= batch_timeout:
                        saved_count = self.db_manager.save_media_batch(batch)

                        # Compute pHashes for saved media
                        if saved_count > 0:
                            self._compute_phashes_for_batch(batch[:saved_count])

                        # Generate thumbnails for successfully saved media files
                        if self.thumbnail_cache and saved_count > 0:
                            self._generate_thumbnails_for_batch(batch[:saved_count])

                        with self.stats_lock:
                            self.files_saved += saved_count

                        logger.debug(
                            f"Saved timeout batch of {saved_count} media files"
                        )
                        batch.clear()
                        last_write_time = current_time

                    if all(not worker.is_alive() for worker in self.workers):
                        # Workers are done, check if queue has been empty for a while
                        if self.result_queue.empty():
                            # Wait a bit to ensure no race condition
                            time.sleep(2.0)
                            if self.result_queue.empty():
                                logger.debug(
                                    "All workers finished and queue empty, database writer exiting "
                                    f"(processed {results_processed} files)"
                                )
                                break

                except Exception as e:
                    logger.error(f"Database writer error: {e}")
                    # Mark as processed even on error to avoid hanging
                    try:
                        self.result_queue.task_done()
                    except ValueError:
                        pass

            if batch:
                saved_count = self.db_manager.save_media_batch(batch)

                # Compute pHashes for saved media
                if saved_count > 0:
                    self._compute_phashes_for_batch(batch[:saved_count])

                # Generate thumbnails for successfully saved media files
                if self.thumbnail_cache and saved_count > 0:
                    self._generate_thumbnails_for_batch(batch[:saved_count])

                with self.stats_lock:
                    self.files_saved += saved_count
                logger.debug(f"Saved final batch of {saved_count} media files")

        except Exception as e:
            logger.error(f"Database writer fatal error: {e}")
            import traceback

            logger.error(f"Database writer traceback: {traceback.format_exc()}")
            self.stop_event.set()
        finally:
            logger.info(
                "Database writer exiting: "
                f"processed={results_processed}, written={files_written}, "
                f"failed={files_failed}, saved={self.files_saved}"
            )

    def _wait_for_completion(self) -> None:
        """Wait for all threads to complete"""
        timeout = 300.0  # 5 minute timeout per thread for large directories

        # Wait for producer to finish
        if self.producer_thread and self.producer_thread.is_alive():
            self.producer_thread.join(timeout)
            if self.producer_thread.is_alive():
                logger.warning("Producer thread did not finish within timeout")

        # Wait for all workers to finish
        for i, worker in enumerate(self.workers):
            if worker.is_alive():
                worker.join(timeout)
                if worker.is_alive():
                    logger.warning(f"Worker thread {i+1} did not finish within timeout")

        # Wait for writer to finish
        if self.writer_thread and self.writer_thread.is_alive():
            self.writer_thread.join(timeout)
            if self.writer_thread.is_alive():
                logger.warning("Database writer thread did not finish within timeout")

    def _cleanup_threads(self) -> None:
        """Clean up thread resources"""
        self.workers.clear()
        self.producer_thread = None
        self.writer_thread = None

        # Clear any remaining items in queues
        while not self.file_queue.empty():
            try:
                self.file_queue.get_nowait()
            except queue.Empty:
                break

        while not self.result_queue.empty():
            try:
                self.result_queue.get_nowait()
            except queue.Empty:
                break

    def _compute_phashes_for_batch(self, media_batch: List[Media]) -> None:
        """Compute and store perceptual hashes for a batch of media files."""
        if not media_batch:
            return

        hash_items = []
        for media in media_batch:
            try:
                phash = compute_phash_for_file(media.file_path)
                if phash:
                    hash_items.append((media.file_path, phash))
            except Exception as e:
                logger.debug(f"pHash failed for {media.file_path}: {e}")

        if hash_items:
            self.db_manager.save_media_hash_batch(hash_items)
            logger.debug(f"Saved {len(hash_items)} pHashes")

    def _generate_thumbnails_for_batch(self, media_batch: List[Media]) -> None:
        if not self.thumbnail_cache or not media_batch:
            return

        logger.debug(
            f"Generating thumbnails for batch of {len(media_batch)} media files"
        )

        file_paths = [media.file_path for media in media_batch]

        # Generate thumbnails synchronously to avoid overloading the system
        thumbnail_count = 0
        failed_count = 0

        for file_path in file_paths:
            try:
                thumbnail_path = self.thumbnail_cache.get_or_create_thumbnail(file_path)
                if thumbnail_path:
                    thumbnail_count += 1
                    logger.debug(f"Generated thumbnail for {file_path}")
                else:
                    failed_count += 1
                    logger.debug(f"Failed to generate thumbnail for {file_path}")

            except Exception as e:
                failed_count += 1
                logger.debug(f"Thumbnail generation error for {file_path}: {e}")

        if thumbnail_count > 0 or failed_count > 0:
            logger.debug(
                f"Batch thumbnail generation: {thumbnail_count} created, {failed_count} failed"
            )

    def _put_result_with_timeout(self, result: Any) -> bool:
        retry_count = 0
        max_retries = 30  # Limit retries to prevent infinite loops
        while not self.stop_event.is_set() and retry_count < max_retries:
            try:
                self.result_queue.put(result, timeout=2.0)
                return True  # Successfully added
            except queue.Full:
                # Result queue is full, wait a bit and retry
                retry_count += 1
                if retry_count >= max_retries:
                    logger.error(
                        f"Failed to add result to queue after {max_retries} retries: {result[0] if result else 'None'}"
                    )
                    return False
                if retry_count % 10 == 0:  # Only log every 10 retries to reduce spam
                    logger.debug(
                        f"Result queue full, retry {retry_count}/{max_retries}..."
                    )
                time.sleep(0.5)  # Wait for queue to drain
        return False  # Failed to add

    def _reset_scanner_state(self) -> None:
        self.stop_event.clear()

        self.total_files = 0
        self.files_processed = 0
        self.files_saved = 0
        self.progress_callback = None

        self.workers = []
        self.producer_thread = None
        self.writer_thread = None

        self.file_queue = queue.Queue(maxsize=100)
        self.result_queue = queue.Queue(maxsize=50)

        logger.debug("Scanner state reset for new scan")
