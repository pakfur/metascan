"""Tagging throughput settings: more llama-server slots for the big VLMs on
a large GPU (``serving_spec``) and the configurable tag image size."""

import asyncio
import base64
import io
from pathlib import Path
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.config import get_tag_image_max_edge
from backend.services.vlm_roles import VlmRoles
from backend.services.vlm_tag_pump import VlmTagPump
from metascan.core.vlm_client import VlmClient
from metascan.core.vlm_models import (
    LARGE_VRAM_GB,
    REGISTRY,
    TAG_IMAGE_MAX_EDGE_DEFAULT,
    TAG_IMAGE_MAX_EDGES,
    serving_spec,
)
from tests._fake_llama_server import FakeLlamaServer

BIG = ("qwen3vl-30b-a3b", "qwen38-27b")


# --------------------------------------------------------------- serving_spec


@pytest.mark.parametrize("model_id", BIG)
def test_a_big_model_gets_more_slots_on_a_large_gpu(model_id: str) -> None:
    base = REGISTRY[model_id]
    served = serving_spec(base, 32.0)
    assert base.large_vram_slots is not None
    assert served.parallel_slots == base.large_vram_slots > base.parallel_slots
    # Each slot keeps the context it had.
    assert (
        served.ctx_size // served.parallel_slots == base.ctx_size // base.parallel_slots
    )
    assert served.approx_vram_gb == base.approx_vram_gb + base.large_vram_extra_gb
    assert base.large_vram_extra_gb > 0


@pytest.mark.parametrize("vram", [None, 24.0, LARGE_VRAM_GB - 0.1])
@pytest.mark.parametrize("model_id", BIG)
def test_a_small_or_unknown_gpu_keeps_the_spec(model_id: str, vram: Any) -> None:
    assert serving_spec(REGISTRY[model_id], vram) is REGISTRY[model_id]


def test_models_without_large_slots_are_unchanged() -> None:
    for model_id, spec in REGISTRY.items():
        if spec.large_vram_slots is None:
            assert serving_spec(spec, 96.0) is spec, model_id


def test_co_residency_counts_the_extra_slots_on_cuda_only() -> None:
    # 9.5 + 22 GB fits 40 GB minus headroom as registered; with the 27B's
    # extra slots (+4.6 GB) on a CUDA card it is counted as served. The 27B
    # is retired: it serves only while Qwen4 is not installed.
    def roles(**kw: Any) -> VlmRoles:
        return VlmRoles(
            writer="qwen3vl-8b",
            general="qwen38-27b",
            client_factory=MagicMock,
            installed=lambda mid: not mid.startswith("qwen4-"),
            **kw,
        )

    need_base = (
        REGISTRY["qwen3vl-8b"].approx_vram_gb + REGISTRY["qwen38-27b"].approx_vram_gb
    )
    need_served = need_base + REGISTRY["qwen38-27b"].large_vram_extra_gb
    from backend.services.vlm_roles import VRAM_HEADROOM_GB

    vram = need_base + VRAM_HEADROOM_GB + 0.1
    assert vram < need_served + VRAM_HEADROOM_GB
    # Apple unified memory: served with the base slots, so it fits.
    assert roles(vram_gb=vram).co_resident is True
    # The same budget on CUDA: served with 8 slots, so it does not.
    assert roles(vram_gb=vram, cuda_vram_gb=vram).co_resident is False


# ----------------------------------------------------------- tag image size


def test_get_tag_image_max_edge_validates() -> None:
    assert get_tag_image_max_edge({}) == TAG_IMAGE_MAX_EDGE_DEFAULT
    assert TAG_IMAGE_MAX_EDGE_DEFAULT == 1024
    for edge in TAG_IMAGE_MAX_EDGES:
        assert get_tag_image_max_edge({"models": {"tag_image_max_edge": edge}}) == edge
    for bad in (100, 4096, "768", None, True, [512], 512.5):
        cfg: Dict[str, Any] = {"models": {"tag_image_max_edge": bad}}
        assert get_tag_image_max_edge(cfg) == TAG_IMAGE_MAX_EDGE_DEFAULT, bad
    assert get_tag_image_max_edge({"models": None}) == TAG_IMAGE_MAX_EDGE_DEFAULT


def _decoded_size(b64: str) -> tuple:
    with Image.open(io.BytesIO(base64.b64decode(b64))) as im:
        return im.size


def test_encode_image_b64_honours_max_edge(tmp_path: Path) -> None:
    img = tmp_path / "x.png"
    Image.new("RGB", (1200, 1800), (10, 20, 30)).save(img)
    assert _decoded_size(VlmClient._encode_image_b64(img)) == (682, 1024)
    assert _decoded_size(VlmClient._encode_image_b64(img, 512)) == (341, 512)
    small = tmp_path / "s.png"
    Image.new("RGB", (300, 200)).save(small)
    assert _decoded_size(VlmClient._encode_image_b64(small, 512)) == (300, 200)


async def test_generate_tags_sends_the_image_at_the_given_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    img = tmp_path / "x.png"
    Image.new("RGB", (1200, 1800)).save(img)
    seen = []
    real = VlmClient._encode_image_b64.__func__  # type: ignore[attr-defined]

    def spy(cls: Any, path: Path, max_edge: Any = None) -> str:
        seen.append(max_edge)
        return str(real(cls, path, max_edge))

    monkeypatch.setattr(VlmClient, "_encode_image_b64", classmethod(spy))
    async with FakeLlamaServer(canned_response='["red"]') as fake:
        client = VlmClient(spawn_override=lambda mid: fake.base_url)
        try:
            await client.start("qwen3vl-2b")
            await client.generate_tags(img)
            await client.generate_tags(img, image_max_edge=640)
        finally:
            await client.shutdown()
    assert seen == [None, 640]


async def test_pump_passes_the_image_size(tmp_path: Path) -> None:
    from tests.test_vlm_tag_pump import make_client, make_db

    db, _ = make_db(tmp_path, names=("a.jpg", "b.jpg"))
    client = make_client(return_value=["t"])
    pump = VlmTagPump(client, db, model_id="m", concurrency=2, image_max_edge=768)
    assert await asyncio.wait_for(pump.drain_once(), timeout=10) == 2
    for call in client.generate_tags.await_args_list:
        assert call.kwargs == {"image_max_edge": 768}

    db2, _ = make_db(tmp_path / "two", names=("c.jpg",))
    client2 = make_client(return_value=["t"])
    pump2 = VlmTagPump(client2, db2, model_id="m", concurrency=1)
    await asyncio.wait_for(pump2.drain_once(), timeout=10)
    assert client2.generate_tags.await_args.kwargs == {}


# ---------------------------------------------------------------- the route


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch):
    from backend.api import models as models_api
    from backend.main import create_app

    store: Dict[str, Any] = {"models": {}}
    monkeypatch.setattr(models_api, "load_app_config", lambda: store)
    monkeypatch.setattr(models_api, "save_app_config", lambda cfg: None)
    import backend.config as backend_config

    monkeypatch.setattr(backend_config, "load_app_config", lambda: store)
    return TestClient(create_app()), store


def test_tag_image_size_route(api) -> None:
    client, store = api
    r = client.get("/api/models/tag-image-size")
    assert r.status_code == 200
    assert r.json() == {
        "max_edge": TAG_IMAGE_MAX_EDGE_DEFAULT,
        "choices": list(TAG_IMAGE_MAX_EDGES),
        "default": TAG_IMAGE_MAX_EDGE_DEFAULT,
    }
    r = client.post("/api/models/tag-image-size", json={"max_edge": 640})
    assert r.status_code == 200
    assert r.json()["max_edge"] == 640
    assert store["models"]["tag_image_max_edge"] == 640

    r = client.post("/api/models/tag-image-size", json={"max_edge": 333})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "invalid_tag_image_size"
    assert store["models"]["tag_image_max_edge"] == 640


def test_on_demand_tag_uses_the_configured_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import backend.config as backend_config
    from backend.api import vlm as vlm_api
    from backend.main import create_app

    stub = MagicMock()
    stub.model_id = "qwen3vl-2b"
    stub.ensure_started = AsyncMock()
    stub.generate_tags = AsyncMock(return_value=["red"])
    img = tmp_path / "x.jpg"
    Image.new("RGB", (4, 4)).save(img, "JPEG")
    with TestClient(create_app()) as c:
        # After the lifespan, which installs the real client.
        vlm_api.set_vlm_client(stub)
        monkeypatch.setattr(
            backend_config,
            "load_app_config",
            lambda: {"models": {"tag_image_max_edge": 512}},
        )
        try:
            r = c.post("/api/vlm/tag", json={"path": str(img)})
        finally:
            vlm_api.set_vlm_client(None)
    assert r.status_code == 200
    assert stub.generate_tags.await_args.kwargs == {"image_max_edge": 512}
