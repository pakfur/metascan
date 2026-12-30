"""Safe ffmpeg utilities with timeout protection.

All ffmpeg/ffprobe calls in the application should use these wrappers
to prevent hangs on corrupted or incomplete media files.
"""

import logging
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from metascan.cache.thumbnail import get_ffmpeg_path

logger = logging.getLogger(__name__)

# Default timeout for ffprobe calls (seconds)
FFPROBE_TIMEOUT = 30

# Default timeout for ffmpeg frame extraction (seconds)
FFMPEG_FRAME_TIMEOUT = 60

# Decoder threads for a frame grab. ffmpeg's default is one per core (49 on
# a 48-thread CPU), and H.264 frame threading then decodes that many frames
# ahead of the one wanted: on a many-core machine, with frame grabs running
# side by side (the embedding worker's decode pool), that is mostly thread
# start-up and wasted decoding. Decoded pixels are identical either way.
FRAME_DECODE_THREADS = 1


def probe_with_timeout(
    file_path: str, timeout: int = FFPROBE_TIMEOUT
) -> Optional[Dict[str, Any]]:
    """Run ffprobe on a file with a timeout.

    Returns the probe result dict, or None if the probe fails or times out.
    """
    try:
        import ffmpeg  # noqa: F401

        # ffmpeg.probe() internally uses subprocess. We can't pass timeout
        # to it directly, so we call ffprobe ourselves with a timeout.
        cmd = [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(file_path),
        ]
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if result.returncode != 0:
            logger.debug(f"ffprobe returned {result.returncode} for {file_path}")
            return None

        import json

        return dict(json.loads(result.stdout))

    except subprocess.TimeoutExpired:
        logger.warning(f"ffprobe timed out after {timeout}s for {file_path}")
        return None
    except Exception as e:
        logger.debug(f"ffprobe failed for {file_path}: {e}")
        return None


def extract_frame_with_timeout(
    file_path: str,
    ss: float,
    width: int,
    height: int,
    timeout: int = FFMPEG_FRAME_TIMEOUT,
) -> Optional[bytes]:
    """Extract a single raw video frame using ffmpeg with a timeout.

    Args:
        file_path: Path to the video file.
        ss: Timestamp in seconds to seek to.
        width: Expected frame width.
        height: Expected frame height.
        timeout: Maximum seconds to wait.

    Returns:
        Raw RGB24 frame bytes, or None on failure/timeout.
    """
    try:
        import ffmpeg

        process = (
            ffmpeg.input(file_path, ss=ss, threads=FRAME_DECODE_THREADS)
            .output("pipe:", format="rawvideo", pix_fmt="rgb24", vframes=1)
            .run_async(pipe_stdout=True, pipe_stderr=True, quiet=True)
        )
        try:
            out, err = process.communicate(timeout=timeout)
            if process.returncode != 0:
                err_text = err[:500] if err else "unknown error"
                logger.debug(
                    f"ffmpeg exited with code {process.returncode} "
                    f"for {file_path} at {ss}s: {err_text}"
                )
                return None
            return bytes(out)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()  # Clean up
            logger.warning(
                f"ffmpeg frame extraction timed out after {timeout}s "
                f"for {file_path} at {ss}s"
            )
            return None

    except Exception as e:
        logger.debug(f"Failed to extract frame from {file_path} at {ss}s: {e}")
        return None


def _select_expression(timestamps: Sequence[float]) -> str:
    """An ffmpeg ``select`` expression keeping, for each timestamp, the first
    frame at or after it -- what ``-ss <ts>`` (an accurate input seek) gives.
    ``timestamps`` ascending and distinct."""
    terms = [
        f"gte(t,{ts:.6f})*(isnan(prev_selected_t)+lt(prev_selected_t,{ts:.6f}))"
        for ts in timestamps
    ]
    return "+".join(terms)


def extract_frames_with_timeout(
    file_path: str,
    timestamps: Sequence[float],
    width: int,
    height: int,
    timeout: int = FFMPEG_FRAME_TIMEOUT,
) -> Optional[List[bytes]]:
    """Several raw RGB24 frames from ONE ffmpeg run: the video is decoded
    once, front to back, and the first frame at or after each of
    ``timestamps`` (ascending, distinct) is kept -- the frames
    ``extract_frame_with_timeout`` gives one process each.

    For short videos: a long one is decoded whole, where a seek per frame
    decodes only from the keyframe before it. None on any failure, and when
    the frames that came back are not one per timestamp (two timestamps on
    one frame, or past the end): the caller then grabs them one by one.
    """
    stamps = list(timestamps)
    if not stamps or any(b <= a for a, b in zip(stamps, stamps[1:])):
        return None
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-threads",
        str(FRAME_DECODE_THREADS),
        "-i",
        str(file_path),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-vf",
        f"select='{_select_expression(stamps)}'",
        # Only the selected frames: never fill the gaps between them with
        # copies. (-vsync: older ffmpeg builds lack -fps_mode; a build that
        # refuses it fails the run, and the caller seeks per frame.)
        "-vsync",
        "passthrough",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        logger.warning(
            f"ffmpeg frame extraction timed out after {timeout}s for {file_path}"
        )
        return None
    except Exception as e:
        logger.debug(f"Failed to extract frames from {file_path}: {e}")
        return None
    if result.returncode != 0:
        err = result.stderr[:500] if result.stderr else b"unknown error"
        logger.debug(
            f"ffmpeg exited with code {result.returncode} for {file_path}: {err!r}"
        )
        return None
    size = width * height * 3
    out = result.stdout
    if size <= 0 or len(out) != size * len(stamps):
        logger.debug(
            f"ffmpeg returned {len(out)} bytes for {len(stamps)} frames of "
            f"{width}x{height} from {file_path}"
        )
        return None
    return [bytes(out[i * size : (i + 1) * size]) for i in range(len(stamps))]


def extract_last_frame(video_path: Path, out_png: Path) -> None:
    """Extract the last frame from a video file as PNG.

    Creates parent directories of out_png if they don't exist.

    Args:
        video_path: Path to the video file.
        out_png: Path where the PNG frame will be written.

    Raises:
        RuntimeError: If ffmpeg is not found or the extraction fails.
    """
    # Create parent directories if they don't exist
    out_png.parent.mkdir(parents=True, exist_ok=True)

    # Find ffmpeg
    ffmpeg_path = get_ffmpeg_path()
    if not ffmpeg_path:
        raise RuntimeError("ffmpeg not found in PATH or common locations")

    # Run ffmpeg to extract the last frame
    cmd = [
        ffmpeg_path,
        "-y",
        "-sseof",
        "-0.5",
        "-i",
        str(video_path),
        # Every frame of the last half second overwrites the one before, so the
        # clip's real last frame is what stays.
        "-update",
        "1",
        str(out_png),
    ]

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=False, timeout=FFMPEG_FRAME_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"ffmpeg timed out after {FFMPEG_FRAME_TIMEOUT}s extracting last "
            f"frame from {video_path}"
        )

    if result.returncode != 0:
        stderr_tail = result.stderr.decode(errors="replace")[-300:]
        raise RuntimeError(
            f"ffmpeg failed to extract last frame from {video_path}: {stderr_tail}"
        )
