"""Multi-file VLM models (Qwen4's split GGUF) and retired models in the
Models rows, delete, download and the downloader's cache placement."""

import asyncio
import os

import pytest
from fastapi import HTTPException

from metascan.core.vlm_models import REGISTRY

Q4 = "qwen4-35b-a3b-q4"
Q3 = "qwen4-35b-a3b-q3"


@pytest.fixture
def vlm_dir(monkeypatch, tmp_path):
    import backend.api.models as models_api

    monkeypatch.setattr(models_api, "get_global_data_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "metascan.utils.app_paths.get_global_data_dir", lambda: tmp_path
    )
    monkeypatch.setattr(
        "metascan.utils.llama_server.get_global_data_dir", lambda: tmp_path
    )
    d = tmp_path / "models" / "vlm"
    d.mkdir(parents=True)
    return d


def _install(vlm_dir, mid, size=3):
    for name in REGISTRY[mid].local_files():
        (vlm_dir / name).write_bytes(b"x" * size)


def _rows():
    from backend.api.models import _vlm_status_rows

    return {r["id"]: r for r in _vlm_status_rows([])}


def _binary(tmp_path):
    from metascan.utils.llama_server import binary_filename

    (tmp_path / "bin").mkdir(exist_ok=True)
    (tmp_path / "bin" / binary_filename()).write_bytes(b"x")


def test_a_row_counts_every_file_and_needs_them_all(vlm_dir, tmp_path):
    _binary(tmp_path)
    _install(vlm_dir, Q4, size=5)
    row = _rows()[Q4]
    assert row["status"] == "available"
    assert row["size_bytes"] == 15  # shard 1, shard 2, mmproj

    (vlm_dir / REGISTRY[Q4].extra_files[0]).unlink()
    row = _rows()[Q4]
    assert row["status"] == "missing"
    assert row["cache_path"] is None
    assert row["size_bytes"] == 10


def test_delete_removes_every_file_and_leaves_the_other_quant(vlm_dir):
    from backend.api.models import delete_model

    _install(vlm_dir, Q4)
    _install(vlm_dir, Q3)
    asyncio.run(delete_model(Q4))
    assert not any((vlm_dir / n).exists() for n in REGISTRY[Q4].local_files())
    assert all((vlm_dir / n).exists() for n in REGISTRY[Q3].local_files())


def test_a_retired_model_is_not_downloaded_again(vlm_dir):
    from backend.api.models import ModelIdBody, download_model

    with pytest.raises(HTTPException) as exc:
        asyncio.run(download_model(ModelIdBody(id="qwen38-27b")))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "model_retired"


def test_an_installed_retired_model_may_still_update_its_runtime(vlm_dir, monkeypatch):
    import backend.api.models as models_api

    started = []

    async def fake_download(mid):
        started.append(mid)

    monkeypatch.setattr(models_api, "_download_vlm", fake_download)
    _install(vlm_dir, "qwen38-27b")

    async def run():
        r = await models_api.download_model(models_api.ModelIdBody(id="qwen38-27b"))
        await asyncio.sleep(0)
        return r

    assert asyncio.run(run())["status"] == "started"
    assert started == ["qwen38-27b"]


def test_targets_cover_every_weight_file(monkeypatch, tmp_path):
    import setup_models

    monkeypatch.setattr(setup_models, "get_global_data_dir", lambda: tmp_path)
    monkeypatch.setattr(setup_models, "_load_vlm_repo_overrides", lambda: {})
    spec = REGISTRY[Q4]
    weights = [t for t in setup_models.resolve_vlm_targets(Q4) if t.repo]
    assert [(t.filename, t.dest.name) for t in weights] == list(spec.repo_files())
    assert {t.repo for t in weights} == {spec.hf_repo}


def test_place_from_cache_links_the_blob(tmp_path):
    from setup_models import _place_from_cache

    blob = tmp_path / "cache" / "blob"
    blob.parent.mkdir()
    blob.write_bytes(b"weights")
    dest = tmp_path / "vlm" / "model.gguf"
    dest.parent.mkdir()
    _place_from_cache(blob, dest)
    assert dest.read_bytes() == b"weights"
    assert not dest.with_name("model.gguf.partial").exists()
    # Same volume: one copy on disk.
    assert os.stat(dest).st_nlink == 2


def test_place_from_cache_copies_when_it_cannot_link(tmp_path, monkeypatch):
    import setup_models

    def no_link(*_a, **_k):
        raise OSError("cross-device link")

    monkeypatch.setattr(setup_models.os, "link", no_link)
    blob = tmp_path / "blob"
    blob.write_bytes(b"weights")
    dest = tmp_path / "model.gguf"
    dest.with_name("model.gguf.partial").write_bytes(b"stale")
    setup_models._place_from_cache(blob, dest)
    assert dest.read_bytes() == b"weights"
    assert os.stat(dest).st_nlink == 1
    assert not dest.with_name("model.gguf.partial").exists()
