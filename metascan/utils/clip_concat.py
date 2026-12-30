"""Join clips into one video, cutting picture and sound at the exact frame.

The picture goes through one ffmpeg concat. The sound is assembled here,
sample by sample: every clip gets exactly as many samples as its frames need,
so an audio stream a few milliseconds long or short never pushes the clips
after it out of step.
"""

from __future__ import annotations

import subprocess
import tempfile
import wave
from pathlib import Path
from typing import List, NamedTuple, Optional, Sequence, Tuple

import numpy as np

from metascan.cache.thumbnail import get_ffmpeg_path
from metascan.utils.ffmpeg_utils import probe_with_timeout

SAMPLE_RATE = 48000
CHANNELS = 2
# Where a clip was made from frames before the previous clip's end, both carry
# the same sound past the join: fade between them. It hides the up to 8.3 ms
# that H3's 40 Hz sound grid can put between them.
CROSSFADE_S = 0.03
# A plain cut: just long enough that the waveform does not click.
CUT_FADE_S = 0.004
ENCODE_TIMEOUT_S = 1800


class Clip(NamedTuple):
    path: Path
    drop_end: int = 0  # frames cut from the end
    continues: bool = False  # carries on from the clip before it


class _Info(NamedTuple):
    frames: int
    fps: float
    width: int
    height: int
    has_audio: bool


def _probe(path: Path) -> _Info:
    data = probe_with_timeout(str(path))
    streams = (data or {}).get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise RuntimeError(f"{path.name} is not a readable video")
    num, _, den = str(video.get("r_frame_rate") or "0/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 0.0
    frames = int(video.get("nb_frames") or 0)
    if frames <= 0 and fps > 0:
        seconds = video.get("duration") or (data or {}).get("format", {}).get(
            "duration"
        )
        frames = round(float(seconds or 0) * fps)
    if fps <= 0 or frames <= 0:
        raise RuntimeError(f"Could not read the length of {path.name}")
    return _Info(
        frames,
        fps,
        int(video["width"]),
        int(video["height"]),
        any(s.get("codec_type") == "audio" for s in streams),
    )


def save_last_moments(
    path: Path, out_dir: Path, drop_end: int, count: int, span_s: float
) -> List[Tuple[Path, float]]:
    """PNGs of ``count`` frames spread over a clip's last ``span_s`` seconds,
    oldest first, each with its distance in seconds from the last one. The last
    is the last frame left once ``drop_end`` frames are cut from the end."""
    ffmpeg = get_ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH or common locations")
    info = _probe(path)
    last = info.frames - drop_end - 1
    if last < 0:
        raise RuntimeError(f"{path.name} is too short")
    span = min(last, round(span_s * info.fps))
    steps = max(1, count - 1)
    numbers = sorted({last - round(span * i / steps) for i in range(count)})
    chosen = "+".join(f"eq(n,{n})" for n in numbers)
    _run(
        [ffmpeg, "-v", "error", "-i", str(path), "-map", "0:v:0"]
        + ["-vf", f"select='{chosen}'", "-vsync", "passthrough"]
        + [str(out_dir / "%02d.png")],
        f"reading the end of {path.name}",
    )
    files = sorted(out_dir.glob("*.png"))
    if len(files) != len(numbers):
        raise RuntimeError(f"Could not read the end of {path.name}")
    return [(f, (last - n) / info.fps) for f, n in zip(files, numbers)]


def _run(cmd: List[str], what: str) -> bytes:
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=ENCODE_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"ffmpeg timed out while {what}") from exc
    if result.returncode != 0:
        tail = result.stderr.decode(errors="replace")[-400:]
        raise RuntimeError(f"ffmpeg failed while {what}: {tail}")
    return result.stdout


def _decode_audio(ffmpeg: str, path: Path) -> np.ndarray:
    raw = _run(
        [ffmpeg, "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac"]
        + [str(CHANNELS), "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"],
        f"reading the sound of {path.name}",
    )
    return np.frombuffer(raw, np.float32).reshape(-1, CHANNELS).copy()


def _fit(sound: np.ndarray, samples: int) -> np.ndarray:
    """Exactly ``samples`` long: cut, or padded with silence."""
    out = np.zeros((samples, CHANNELS), np.float32)
    n = min(samples, len(sound))
    out[:n] = sound[:n]
    return out


def assemble_sound(
    pieces: Sequence[Tuple[np.ndarray, float, bool]],
) -> np.ndarray:
    """``(sound, seconds kept, continues)`` per clip -> one track."""
    out: List[np.ndarray] = []
    tail = np.zeros((0, CHANNELS), np.float32)
    total_s = 0.0
    position = 0
    for sound, kept_s, continues in pieces:
        # From the running total, so rounding never adds up.
        total_s += kept_s
        samples = round(total_s * SAMPLE_RATE) - position
        position += samples
        piece = _fit(sound, samples)
        if continues:
            n = min(len(tail), len(piece), int(CROSSFADE_S * SAMPLE_RATE))
            if n:
                ramp = np.linspace(0.0, 1.0, n, dtype=np.float32)[:, None]
                piece[:n] = tail[:n] * (1 - ramp) + piece[:n] * ramp
        elif out:
            n = min(len(out[-1]), len(piece), int(CUT_FADE_S * SAMPLE_RATE))
            if n:
                ramp = np.linspace(0.0, 1.0, n, dtype=np.float32)[:, None]
                out[-1][-n:] *= ramp[::-1]
                piece[:n] *= ramp
        out.append(piece)
        tail = sound[samples:]
    if not out:
        return np.zeros((0, CHANNELS), np.float32)
    return np.concatenate(out)


def _write_wav(path: Path, sound: np.ndarray) -> None:
    pcm = (np.clip(sound, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as f:
        f.setnchannels(CHANNELS)
        f.setsampwidth(2)
        f.setframerate(SAMPLE_RATE)
        f.writeframes(pcm.tobytes())


def join_clips(clips: Sequence[Clip], out_path: Path) -> float:
    """Write ``clips`` to ``out_path`` as one H.264 / AAC video, at the first
    clip's size and frame rate. Returns its length in seconds. Raises
    RuntimeError; a failed join leaves no file."""
    if not clips:
        raise RuntimeError("There are no clips to join")
    ffmpeg: Optional[str] = get_ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH or common locations")

    infos = [_probe(c.path) for c in clips]
    first = infos[0]
    width, height = first.width // 2 * 2, first.height // 2 * 2
    inputs: List[str] = []
    chains: List[str] = []
    pieces: List[Tuple[np.ndarray, float, bool]] = []
    for i, (clip, info) in enumerate(zip(clips, infos)):
        keep = info.frames - clip.drop_end
        if keep <= 0:
            raise RuntimeError(f"{clip.path.name} is too short to join")
        inputs += ["-i", str(clip.path)]
        # A clip at another rate is resampled to the first one's, so its
        # length in seconds, and so its sound, stays right.
        kept = keep if info.fps == first.fps else round(keep / info.fps * first.fps)
        chains.append(
            f"[{i}:v:0]trim=end_frame={keep},setpts=PTS-STARTPTS,"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
            f"fps={first.fps:.6f},trim=end_frame={kept},format=yuv420p[v{i}]"
        )
        sound = (
            _decode_audio(ffmpeg, clip.path)
            if info.has_audio
            else np.zeros((0, CHANNELS), np.float32)
        )
        pieces.append((sound, kept / first.fps, clip.continues))
    labels = "".join(f"[v{i}]" for i in range(len(clips)))
    chains.append(f"{labels}concat=n={len(clips)}:v=1:a=0[v]")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    # The import poller ignores a ``.part`` name, so it never sees half a file.
    partial = out_path.with_name(out_path.name + ".part")
    try:
        with tempfile.TemporaryDirectory(prefix="ms-join-") as tmp:
            wav = Path(tmp) / "sound.wav"
            _write_wav(wav, assemble_sound(pieces))
            _run(
                [ffmpeg, "-v", "error", "-y", *inputs, "-i", str(wav)]
                + ["-filter_complex", ";".join(chains), "-map", "[v]"]
                + ["-map", f"{len(clips)}:a:0", "-c:v", "libx264", "-crf", "16"]
                + ["-preset", "medium", "-c:a", "aac", "-b:a", "256k"]
                + ["-movflags", "+faststart", "-f", "mp4", str(partial)],
                "joining the clips",
            )
        partial.replace(out_path)
    finally:
        partial.unlink(missing_ok=True)
    return sum(kept_s for _, kept_s, _ in pieces)
