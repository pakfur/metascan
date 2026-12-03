"""A short video's pHash frame and keyframes come from ONE ffmpeg run, and
match what a seek per frame gives."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, List

import numpy as np
import pytest

from metascan.core import embedding_manager as em
from metascan.core.phash_utils import compute_phash_for_file
from metascan.utils import ffmpeg_utils

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="needs ffmpeg and ffprobe",
)

# (file name, encoder arguments): B-frames (x264 default), no B-frames,
# a .mov container, VP9 in WebM.
ENCODINGS = [
    ("bframes.mp4", ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-bf", "3"]),
    (
        "baseline.mov",
        ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-profile:v", "baseline"],
    ),
    (
        "vp9.webm",
        ["-c:v", "libvpx-vp9", "-pix_fmt", "yuv420p", "-deadline", "realtime"],
    ),
]


def _video(folder: Path, name: str, args: List[str], seconds: float = 3.0) -> str:
    path = folder / name
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=96x64:rate=16:duration={seconds}",
        *args,
        str(path),
    ]
    if subprocess.run(cmd, capture_output=True).returncode != 0:
        pytest.skip(f"this ffmpeg cannot encode {name}")
    return str(path)


def tiny_preprocess(image: Any) -> Any:
    import torch

    arr = np.asarray(image.convert("RGB").resize((8, 8)), np.float32) / 255.0
    return torch.from_numpy(arr.transpose(2, 0, 1).copy())


@pytest.mark.parametrize("name,args", ENCODINGS)
def test_one_pass_frames_equal_a_seek_per_frame(tmp_path: Path, name, args) -> None:
    path = _video(tmp_path, name, args)
    width, height, duration = em.probe_video(path)
    wanted = [0.0] + em.keyframe_times(4, duration)

    one_pass = em.extract_frames(path, wanted, width, height)
    seeks = [em.extract_frame(path, ts, width, height) for ts in wanted]

    assert one_pass is not None and len(one_pass) == len(wanted)
    for got, want in zip(one_pass, seeks):
        assert want is not None
        assert np.array_equal(got, want)
    # Distinct frames: the clip moves.
    assert not np.array_equal(one_pass[1], one_pass[2])


@pytest.mark.parametrize("name,args", ENCODINGS)
def test_the_phash_equals_ingest_and_the_old_path(tmp_path: Path, name, args) -> None:
    path = _video(tmp_path, name, args)
    prepared = em.MediaPreparer(tiny_preprocess).prepare_video(path, want_phash=True)
    assert prepared.phash is not None
    assert prepared.phash == em.EmbeddingManager.compute_video_phash(path)
    assert prepared.phash == compute_phash_for_file(Path(path))
    assert len(prepared.frames) == 4


def test_a_short_video_starts_two_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _video(tmp_path, *ENCODINGS[0])
    launched: List[str] = []
    real = subprocess.Popen

    class Spy(real):  # type: ignore[misc, valid-type]
        def __init__(self, cmd: Any, *a: Any, **kw: Any) -> None:
            launched.append(Path(str(cmd[0])).stem)
            super().__init__(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", Spy)
    prepared = em.MediaPreparer(tiny_preprocess).prepare_video(path, want_phash=True)
    assert len(prepared.frames) == 4 and prepared.phash
    assert launched == ["ffprobe", "ffmpeg"]


def test_a_long_video_seeks_per_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _video(tmp_path, *ENCODINGS[0])
    monkeypatch.setattr(em, "ONE_PASS_MAX_S", 1.0)

    def no_one_pass(*a: Any, **kw: Any) -> None:
        raise AssertionError("a long video must not be decoded whole")

    monkeypatch.setattr(em, "extract_frames", no_one_pass)
    prepared = em.MediaPreparer(tiny_preprocess).prepare_video(path, want_phash=True)
    assert len(prepared.frames) == 4
    assert prepared.phash == em.EmbeddingManager.compute_video_phash(path)


def test_a_failed_one_pass_falls_back_to_seeks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _video(tmp_path, *ENCODINGS[0])
    reference = em.MediaPreparer(tiny_preprocess).prepare_video(path, want_phash=True)
    monkeypatch.setattr(
        ffmpeg_utils, "extract_frames_with_timeout", lambda *a, **kw: None
    )
    prepared = em.MediaPreparer(tiny_preprocess).prepare_video(path, want_phash=True)
    assert prepared.phash == reference.phash
    assert len(prepared.frames) == len(reference.frames) == 4
    for a, b in zip(prepared.frames, reference.frames):
        assert np.array_equal(a, b)


def test_extract_frames_refuses_what_it_cannot_give_one_per_timestamp(
    tmp_path: Path,
) -> None:
    path = _video(tmp_path, *ENCODINGS[0], seconds=1.0)
    width, height, _ = em.probe_video(path)
    get = ffmpeg_utils.extract_frames_with_timeout
    assert get(path, [], width, height) is None
    assert get(path, [0.5, 0.5], width, height) is None  # not distinct
    assert get(path, [0.6, 0.2], width, height) is None  # not ascending
    assert get(path, [0.5, 5.0], width, height) is None  # past the end
    # Two timestamps inside one frame (16 fps: 62.5 ms a frame).
    assert get(path, [0.501, 0.502], width, height) is None
    assert get(path, [0.0, 0.5], width, height) is not None
    assert get(str(tmp_path / "missing.mp4"), [0.0], width, height) is None


def test_frame_grabs_use_one_decoder_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ffmpeg_utils.FRAME_DECODE_THREADS == 1
    seen: List[List[str]] = []

    def fake_run(cmd: List[str], **kw: Any) -> Any:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, b"", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ffmpeg_utils.extract_frames_with_timeout("x.mp4", [0.0], 4, 4)
    cmd = seen[0]
    assert cmd[cmd.index("-threads") + 1] == "1"
    assert cmd.index("-threads") < cmd.index("-i")
