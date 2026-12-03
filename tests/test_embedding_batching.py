"""The embedding worker's batched pipeline: files decoded on a thread pool
(one decode for the pHash and the CLIP frames), encoded in batches, and the
database written once per batch. Synthetic files only."""

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, List

import numpy as np
import pytest
from PIL import Image

import metascan.core.embedding_manager as em
from metascan.core.database_sqlite import DatabaseManager
from metascan.core.embedding_manager import (
    EmbeddingManager,
    FaissIndexManager,
    PreparedMedia,
)
from metascan.utils.path_utils import to_posix_path
from metascan.workers import embedding_worker as ew
from tests.test_faiss_vector_replacement import (  # noqa: F401
    FakeClip,
    _bytes_vector,
    _index_vector,
    _media,
    _run_worker,
    _write,
    env,
)

# ---------------------------------------------------------------------------
# EmbeddingManager: prepare (CPU) / encode_prepared (GPU) split
# ---------------------------------------------------------------------------

DIM_IN = 3 * 8 * 8


def tiny_preprocess(image: Image.Image) -> Any:
    """A CLIP preprocessing stand-in (module level: it pickles into a decode
    process)."""
    import torch

    small = np.asarray(image.convert("RGB").resize((8, 8)), dtype=np.float32)
    return torch.from_numpy(small / 255.0).permute(2, 0, 1).contiguous()


def _stub_manager() -> EmbeddingManager:
    """An EmbeddingManager with a tiny linear "model" on the CPU: no CLIP
    weights, the real decode, pHash, batching and combining code."""
    import torch

    em._ensure_heavy_imports()
    mgr = EmbeddingManager(model_key="small", device="cpu")
    weights = torch.from_numpy(
        np.random.default_rng(7).standard_normal((DIM_IN, 32)).astype(np.float32)
    )

    class Linear:
        def encode_image(self, batch: "torch.Tensor") -> "torch.Tensor":
            return batch.reshape(batch.shape[0], -1) @ weights

    mgr._model = Linear()  # type: ignore[assignment]
    mgr._preprocess = tiny_preprocess  # type: ignore[assignment]
    mgr._device = "cpu"
    return mgr


def _rotated_jpeg(path: Path, seed: int) -> str:
    """A non-square JPEG whose EXIF orientation (6) rotates it."""
    pixels = np.random.default_rng(seed).integers(0, 255, (120, 80, 3), np.uint8)
    exif = Image.Exif()
    exif[0x0112] = 6
    Image.fromarray(pixels).save(path, "JPEG", exif=exif)
    return str(path)


def test_prepare_image_gives_compute_phash_exactly(tmp_path):
    """Move detection compares pHashes for equality: the one taken from the
    shared decode must be the one ``compute_phash`` gives."""
    mgr = _stub_manager()
    path = _rotated_jpeg(tmp_path / "r.jpg", 1)
    prepared = mgr.prepare_image(path, want_phash=True)
    assert prepared.phash == EmbeddingManager.compute_phash(path)
    assert len(prepared.frames) == 1
    assert mgr.prepare_image(path).phash is None  # not asked for


def test_a_batch_encodes_like_one_file_at_a_time(tmp_path, monkeypatch):
    """Batches (split across several forward passes) give each file the
    vector it gets alone, an unreadable file gives None, and a video's is
    the normalized mean of its keyframes."""
    mgr = _stub_manager()
    monkeypatch.setitem(em.ENCODE_BATCH_FRAMES, "cpu", 3)  # several passes
    paths = [_rotated_jpeg(tmp_path / f"i{k}.jpg", k) for k in range(5)]
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not an image")
    items = [mgr.prepare_image(p) for p in paths] + [mgr.prepare_image(str(bad))]
    frames = [mgr.prepare_image(p).frames[0] for p in paths[:2]]
    items.append(PreparedMedia(path="v.mp4", frames=frames))

    batched = mgr.encode_prepared(items)

    for p, vec in zip(paths, batched):
        np.testing.assert_allclose(vec, mgr.compute_image_embedding(p), atol=1e-6)
        assert np.isclose(np.linalg.norm(vec), 1.0)
    assert batched[5] is None
    import torch

    raw = [
        mgr._model.encode_image(torch.from_numpy(f[None])).numpy()[0] for f in frames
    ]
    expected = np.mean(raw, axis=0)
    expected /= np.linalg.norm(expected)
    np.testing.assert_allclose(batched[6], expected, atol=1e-6)


# ---------------------------------------------------------------------------
# The worker
# ---------------------------------------------------------------------------


def _on_disk(env) -> FaissIndexManager:
    fm = FaissIndexManager(env["index"])
    assert fm.load()
    return fm


def _files(env, n: int, prefix: str = "f") -> List[str]:
    paths = [
        _write(env, f"{prefix}{i:03d}.png", f"{prefix} {i}".encode()) for i in range(n)
    ]
    for p in paths:
        env["db"].save_media(_media(p))
    return paths


def test_files_across_several_batches_are_all_embedded(env, monkeypatch):
    monkeypatch.setattr(ew, "FILES_PER_BATCH", 4)
    paths = _files(env, 11)
    _run_worker(env, paths)
    assert env["db"].get_unembedded_file_paths() == []
    for p in paths:
        np.testing.assert_allclose(_index_vector(env, p), _bytes_vector(p))


def test_a_file_that_fails_in_its_batch_does_not_fail_the_others(env, monkeypatch):
    """The batch is encoded again one file at a time: only the bad file
    counts as an error."""
    monkeypatch.setattr(ew, "FILES_PER_BATCH", 4)
    paths = _files(env, 6)
    bad = paths[2]
    real = FakeClip.compute_image_embedding

    def sometimes(self, path):
        if path == bad:
            raise RuntimeError("bad frame")
        return real(self, path)

    monkeypatch.setattr(FakeClip, "compute_image_embedding", sometimes)
    progress = _run_worker(env, paths)

    assert progress["errors_count"] == 1
    assert not _on_disk(env).has_file(bad)
    for p in paths:
        if p != bad:
            np.testing.assert_allclose(_index_vector(env, p), _bytes_vector(p))


def test_a_decode_that_raises_is_an_error_for_that_file_only(env, monkeypatch):
    paths = _files(env, 3)

    def prepare(self, path, want_phash=False):
        if path == paths[1]:
            raise OSError("truncated")
        return PreparedMedia(path=path, frames=[path])

    monkeypatch.setattr(FakeClip, "prepare_image", prepare)
    progress = _run_worker(env, paths)
    assert progress["errors_count"] == 1
    on_disk = _on_disk(env)
    assert [on_disk.has_file(p) for p in paths] == [True, False, True]


def test_the_phash_from_the_shared_decode_is_stored(env, monkeypatch):
    paths = _files(env, 2)
    asked = []

    def prepare(self, path, want_phash=False):
        asked.append(want_phash)
        return PreparedMedia(path=path, frames=[path], phash=f"h-{Path(path).stem}")

    monkeypatch.setattr(FakeClip, "prepare_image", prepare)
    _run_with_phash(env, paths)
    assert asked == [True, True]
    stored = env["db"].get_all_phashes()
    assert {Path(k).name: v for k, v in stored.items()} == {
        "f000.png": "h-f000",
        "f001.png": "h-f001",
    }
    # The hash save came before the marks: the files are still embedded.
    assert env["db"].get_unembedded_file_paths() == []


def _run_with_phash(env, paths, **extra):
    task = {
        "model_key": "small",
        "device": "cpu",
        "file_paths": paths,
        "db_path": str(env["data"]),
        "index_dir": str(env["index"]),
        "compute_phash": True,
        "video_keyframes": 4,
        "tag_with_vlm": False,
        "decode_workers": 2,
        **extra,
    }
    (env["queue"] / "embedding_task.json").write_text(json.dumps(task))
    ew.EmbeddingWorker(env["queue"]).run()


def test_a_slow_save_spaces_out_the_checkpoints(env, monkeypatch):
    """After a save, the next waits SAVE_COST_FACTOR times its duration: on
    a large index the run does not spend its time rewriting it."""
    real_save = FaissIndexManager.save
    saves = []

    def slow_save(self):
        saves.append(len(self._id_to_path))
        time.sleep(0.02)
        return real_save(self)

    monkeypatch.setattr(FaissIndexManager, "save", slow_save)
    monkeypatch.setattr(ew, "SAVE_COST_FACTOR", 1e6)
    paths = _files(env, 250)
    _run_worker(env, paths)
    assert saves == [100, 250]  # the first checkpoint, then only the final

    monkeypatch.setattr(ew, "SAVE_COST_FACTOR", 0.0)
    saves.clear()
    more = _files(env, 250, prefix="g")
    _run_worker(env, more)
    assert saves == [350, 450, 500]


# ---------------------------------------------------------------------------
# Database batch writes
# ---------------------------------------------------------------------------


def test_drop_pending_renames_from_a_batch(env):
    db: DatabaseManager = env["db"]
    a, b, c = (to_posix_path(str(env["lib"] / n)) for n in ("a.png", "b.png", "c.png"))
    db.save_media(_media(b))
    db.mark_embedded([b], "small")
    with sqlite3.connect(str(db.db_file)) as conn:
        conn.execute(
            "INSERT INTO faiss_pending_renames (old_path, new_path) VALUES (?, ?)",
            (a, b),
        )
    assert db.drop_pending_renames_from([a, c, a]) == 1
    assert db.list_faiss_pending_renames() == []
    # The file that had moved from ``a`` is embedded again.
    assert [to_posix_path(p) for p in db.get_unembedded_file_paths()] == [b]
    assert db.drop_pending_renames_from([]) == 0


def test_clip_tags_for_a_batch_in_one_write(env):
    db: DatabaseManager = env["db"]
    x = _write(env, "x.png", b"x")
    y = _write(env, "y.png", b"y")
    for p in (x, y):
        db.save_media(_media(p))
    db.add_clip_tag_indices_batch([(x, ["dog", "cat"]), (y, []), (y, ["sky"])])
    assert db.get_tags_for_file(Path(x)) == [("cat", "clip"), ("dog", "clip")]
    assert db.get_tags_for_file(Path(y)) == [("sky", "clip")]


@pytest.mark.parametrize("requested,expected", [(3, 3), (None, None), (0, None)])
def test_decode_worker_count(requested, expected):
    count = ew._decode_worker_count(requested)
    if expected is None:
        assert 1 <= count <= ew.MAX_DECODE_WORKERS
    else:
        assert count == expected


# ---------------------------------------------------------------------------
# Decode processes
# ---------------------------------------------------------------------------


def _vector_from_frames(frames) -> np.ndarray:
    v = np.asarray(frames[0], dtype=np.float32).reshape(-1)[:32] + 1e-3
    return v / np.linalg.norm(v)


class ProcessClip(FakeClip):
    """A fake whose CPU half is a real, picklable MediaPreparer: the worker
    decodes in processes, and each vector is a function of the decoded
    pixels (so it proves the frames came back)."""

    preparer_cls = em.MediaPreparer

    def media_preparer(self):
        return self.preparer_cls(tiny_preprocess)

    def prepare_image(self, path, want_phash=False):  # the thread fallback
        return em.MediaPreparer(tiny_preprocess).prepare_image(path, want_phash)

    def encode_prepared(self, items):
        return [_vector_from_frames(i.frames) if i.frames else None for i in items]


class CrashingPreparer(em.MediaPreparer):
    """Ends its decode process on a file named ``crash*``."""

    def prepare_image(self, image_path, want_phash=False):
        if Path(image_path).name.startswith("crash"):
            import os

            os._exit(3)
        return super().prepare_image(image_path, want_phash)


def _images(env, names) -> List[str]:
    paths = []
    for k, name in enumerate(names):
        p = _rotated_jpeg(env["lib"] / name, k)
        env["db"].save_media(_media(p))
        paths.append(p)
    return paths


def test_files_decoded_in_processes_come_back_whole(env, monkeypatch, caplog):
    monkeypatch.setattr(ew, "EmbeddingManager", ProcessClip)
    monkeypatch.setattr(ew, "FILES_PER_BATCH", 4)
    caplog.set_level("INFO", logger="embedding_worker")
    paths = _images(env, [f"p{k}.jpg" for k in range(6)])
    _run_with_phash(env, paths, decode_processes=True)

    assert any("in 2 processes" in r.getMessage() for r in caplog.records)
    expected = em.MediaPreparer(tiny_preprocess)
    for p in paths:
        frames = expected.prepare_image(p).frames
        np.testing.assert_allclose(
            _index_vector(env, p), _vector_from_frames(frames), atol=1e-6
        )
    stored = {Path(k).name: v for k, v in env["db"].get_all_phashes().items()}
    assert stored == {Path(p).name: EmbeddingManager.compute_phash(p) for p in paths}


def test_a_decode_process_that_dies_falls_back_to_threads(env, monkeypatch, caplog):
    monkeypatch.setattr(ProcessClip, "preparer_cls", CrashingPreparer)
    monkeypatch.setattr(ew, "EmbeddingManager", ProcessClip)
    caplog.set_level("INFO", logger="embedding_worker")
    paths = _images(env, ["a.jpg", "crash.jpg", "c.jpg"])
    _run_with_phash(env, paths, decode_processes=True)

    messages = [r.getMessage() for r in caplog.records]
    assert any("decoding the remaining files on threads" in m for m in messages)
    # The thread fallback decodes with the fake's own (non-crashing) path.
    on_disk = _on_disk(env)
    assert all(on_disk.has_file(p) for p in paths)


def test_downsize_keeps_the_shape_and_the_size_cap():
    image = Image.new("RGB", (4000, 1000), "white")
    small = em.downsize(image)
    assert small.size == (512, 128)
    assert em.downsize(Image.new("RGB", (300, 200))).size == (300, 200)


def test_a_short_run_decodes_on_threads(env, monkeypatch, caplog):
    """Process start-up costs seconds: only a long run is worth it."""
    monkeypatch.setattr(ew, "EmbeddingManager", ProcessClip)
    caplog.set_level("INFO", logger="embedding_worker")
    paths = _images(env, ["a.jpg", "b.jpg"])
    _run_with_phash(env, paths)
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("Decoding on 2 threads") for m in messages)
    monkeypatch.setattr(ew, "PROCESS_POOL_MIN_FILES", 2)
    caplog.clear()
    _run_with_phash(env, paths)
    assert any("in 2 processes" in r.getMessage() for r in caplog.records)
