"""The context-per-request setting: what is served, what it costs, when a
running server picks it up, and its route. Uses the fake llama-server."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import llm_proxy
from backend.api import models as models_api
from backend.api import vlm as vlm_api
from backend.config import get_context_per_request
from backend.services.vlm_roles import VlmRoles
from metascan.core import vlm_client, vlm_models
from metascan.core.vlm_client import STATE_READY, STATE_STOPPED, VlmClient
from metascan.core.vlm_models import (
    CONTEXT_CHOICES,
    CONTEXT_HEADROOM_GB,
    REGISTRY,
    serving_spec,
    slot_context,
)
from tests._fake_llama_server import fake_llama_command

QWEN4 = "qwen4-35b-a3b-q4"
VRAM = 31.8  # an RTX 5090


@pytest.mark.parametrize("model_id", sorted(REGISTRY))
@pytest.mark.parametrize("vram", [8.0, 12.0, 24.0, VRAM, 96.0])
@pytest.mark.parametrize("wanted", CONTEXT_CHOICES)
def test_a_larger_context_fits_and_keeps_the_slots(
    model_id: str, vram: float, wanted: int
) -> None:
    own = serving_spec(REGISTRY[model_id], vram)
    served = serving_spec(REGISTRY[model_id], vram, wanted)
    assert served.parallel_slots == own.parallel_slots
    assert slot_context(own) <= slot_context(served) <= max(wanted, slot_context(own))
    if served != own:
        assert served.approx_vram_gb <= vram - CONTEXT_HEADROOM_GB
        assert served.approx_vram_gb > own.approx_vram_gb


def test_qwen4_on_a_32_gb_card() -> None:
    served = serving_spec(REGISTRY[QWEN4], VRAM, 32768)
    assert (served.ctx_size, slot_context(served)) == (131072, 32768)
    # Measured: 2474 MiB more than the default.
    extra = served.approx_vram_gb - REGISTRY[QWEN4].approx_vram_gb
    assert extra == pytest.approx(2.4, abs=0.1)
    # 65536 does not fit: the largest that does.
    assert serving_spec(REGISTRY[QWEN4], VRAM, 65536) == served
    assert serving_spec(REGISTRY[QWEN4], None, 32768) is REGISTRY[QWEN4]


def test_config_value_is_validated() -> None:
    assert get_context_per_request({"models": {"context_per_request": 32768}}) == 32768
    for bad in (None, 0, 9000, "32768", True, 1e9):
        assert get_context_per_request({"models": {"context_per_request": bad}}) is None
    assert get_context_per_request({}) is None
    assert get_context_per_request({"models": None}) is None


def test_a_larger_context_counts_in_co_residency() -> None:
    def roles(context: Any) -> VlmRoles:
        return VlmRoles(
            writer="qwen3vl-4b",
            general="qwen3vl-8b",
            client_factory=VlmClient,
            vram_gb=24.0,
            cuda_vram_gb=24.0,
            context_per_request=context,
        )

    assert roles(None).co_resident is True
    assert roles(32768).co_resident is False


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch):
    commands: List[List[str]] = []

    def make() -> VlmClient:
        c = VlmClient()
        real = c._build_command

        def build(spec: Any, port: int) -> List[str]:
            commands.append(real(spec, port))
            return fake_llama_command(port)

        c._build_command = build  # type: ignore[method-assign]
        return c

    monkeypatch.setattr(vlm_client, "detected_cuda_vram_gb", lambda: VRAM)
    monkeypatch.setattr(vlm_models, "detected_cuda_vram_gb", lambda: VRAM)
    monkeypatch.setattr(llm_proxy, "detected_cuda_vram_gb", lambda: VRAM)
    roles = VlmRoles(
        writer=QWEN4,
        general=QWEN4,
        client_factory=make,
        vram_gb=VRAM,
        cuda_vram_gb=VRAM,
        swap_grace_s=0.0,
    )
    vlm_api.set_vlm_roles(roles)
    yield roles, commands
    vlm_api.set_vlm_roles(None)


def _ctx(cmd: List[str]) -> int:
    return int(cmd[cmd.index("--ctx-size") + 1])


async def test_an_idle_server_restarts_with_the_new_size(rig) -> None:
    roles, commands = rig
    client = roles.client("general")
    try:
        await client.ensure_started(QWEN4)
        await roles.set_context(None)
        assert client.state == STATE_READY  # nothing changed, no restart
        await roles.set_context(32768)
        assert (client.state, client.swapped_out) == (STATE_STOPPED, True)
        await client.generate_text(system_prompt="s", user_prompt="u")
        assert [_ctx(c) for c in commands] == [32768, 131072]
        assert client.context_stale is False
    finally:
        await roles.shutdown_all()


async def test_a_busy_server_is_left_until_idle(rig) -> None:
    roles, commands = rig
    client = roles.client("general")
    try:
        await client.ensure_started(QWEN4)
        with client.hold():
            await roles.set_context(32768)
            assert client.state == STATE_READY
            assert client.context_stale and roles.restart_pending
        assert roles._restart_task is not None
        await roles._restart_task
        assert client.state == STATE_STOPPED
    finally:
        await roles.shutdown_all()


def test_the_route(rig, monkeypatch: pytest.MonkeyPatch) -> None:
    roles, _ = rig
    store: Dict[str, Any] = {"models": {"huggingface_token": "t"}}
    monkeypatch.setattr(models_api, "load_app_config", lambda: store)
    monkeypatch.setattr(models_api, "save_app_config", lambda config: None)
    app = FastAPI()
    app.include_router(models_api.router)
    http = TestClient(app)
    url = "/api/models/context-size"
    body = http.get(url).json()
    assert (body["tokens"], body["default"]) == (8192, 8192)
    assert [c["tokens"] for c in body["choices"]] == [8192, 16384, 32768]
    assert body["choices"][-1]["extra_gb"] == 2.4

    assert http.post(url, json={"tokens": 32768}).json()["tokens"] == 32768
    assert store["models"] == {"huggingface_token": "t", "context_per_request": 32768}
    assert roles.client("general").context_per_request == 32768
    proxy = http.get("/api/models/llm-proxy").json()
    assert {m["context_length"] for m in proxy["models"]} == {32768}

    r = http.post(url, json={"tokens": 65536})
    assert (r.status_code, r.json()["detail"]["code"]) == (422, "invalid_context_size")
    assert http.post(url, json={"tokens": 8192}).json()["tokens"] == 8192
    assert store["models"]["context_per_request"] is None

    vlm_api.set_vlm_client(None)
    assert http.get(url).json()["choices"] == []
