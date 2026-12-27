"""The OpenAI-compatible proxy (``/api/llm/v1``): a real ``VlmClient`` on the
fake llama-server, called through ASGI. Every prompt is invented."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from backend.api import comfy as comfy_api
from backend.api import llm_proxy
from backend.api import models as models_api
from backend.api import vlm as vlm_api
from backend.api.llm_proxy import PREFIX, normalize_thinking
from backend.config import ServerConfig, get_llm_proxy_enabled
from metascan.core.gpu_guard import set_gpu_reservation
from metascan.core.vlm_client import STATE_READY, STATE_STOPPED, VlmClient
from metascan.core.vlm_models import REGISTRY
from tests._fake_llama_server import fake_llama_command

MODEL = "qwen3vl-2b"
CHAT = f"{PREFIX}/chat/completions"
ASK: Dict[str, Any] = {
    "model": "general",
    "messages": [{"role": "user", "content": "invented question"}],
}


class Rig:
    def __init__(self, record: Path) -> None:
        self.record = record
        self.config: Dict[str, Any] = {"models": {"llm_proxy": {"enabled": True}}}
        self.app = FastAPI()
        self.app.include_router(llm_proxy.router)
        self.reply_delay_ms = 0
        self.vlm = VlmClient()
        self.vlm.preferred_model_id = MODEL
        self.vlm._build_command = (  # type: ignore[method-assign]
            lambda spec, port: fake_llama_command(
                port,
                canned_response="hi",
                record=record,
                reply_delay_ms=self.reply_delay_ms,
            )
        )

    def http(self, host: str = "127.0.0.1") -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=self.app, client=(host, 1234))
        return httpx.AsyncClient(
            transport=transport, base_url="http://localhost", timeout=60
        )

    async def post(self, body: Any = None, **kwargs: Any) -> httpx.Response:
        host = kwargs.pop("host", "127.0.0.1")
        async with self.http(host) as http:
            return await http.post(CHAT, json=ASK if body is None else body, **kwargs)

    def sent(self) -> List[Dict[str, Any]]:
        if not self.record.exists():
            return []
        lines = self.record.read_text(encoding="utf-8").splitlines()
        return [e["body"] for e in map(json.loads, lines) if "body" in e]


@pytest_asyncio.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Rig]:
    r = Rig(tmp_path / "record.jsonl")
    monkeypatch.setattr(llm_proxy, "load_app_config", lambda: r.config)
    monkeypatch.setattr(llm_proxy, "get_server_config", lambda: ServerConfig())
    monkeypatch.setattr(llm_proxy, "detected_cuda_vram_gb", lambda: None)
    monkeypatch.setattr(comfy_api, "_comfy_client", None)
    vlm_api.set_vlm_client(r.vlm)
    yield r
    vlm_api.set_vlm_client(None)
    await r.vlm.shutdown()


async def _until(condition: Callable[[], bool], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition never came true"
        await asyncio.sleep(0.02)


def _code(r: httpx.Response) -> Optional[str]:
    return r.json()["error"]["code"]


# ---- answering ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_request_loads_the_model_and_is_answered(rig: Rig) -> None:
    r = await rig.post({**ASK, "temperature": 0.1, "id_slot": 2})
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "hi"
    (body,) = rig.sent()
    assert body == {**ASK, "model": MODEL, "temperature": 0.1}
    assert rig.vlm.state == STATE_READY
    assert rig.vlm.in_flight == 0


@pytest.mark.asyncio
async def test_the_address_survives_a_restart_on_another_port(rig: Rig) -> None:
    assert (await rig.post()).status_code == 200
    await rig.vlm.shutdown()
    assert rig.vlm.state == STATE_STOPPED
    assert (await rig.post()).status_code == 200


@pytest.mark.asyncio
async def test_streaming_passes_the_events_through(rig: Rig) -> None:
    r = await rig.post({**ASK, "stream": True})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = [x[6:] for x in r.text.split("\n\n") if x.startswith("data: ")]
    assert events[-1] == "[DONE]"
    words = [json.loads(e)["choices"][0]["delta"]["content"] for e in events[:-1]]
    assert words == ["one ", "two"]
    assert rig.vlm.in_flight == 0


@pytest.mark.asyncio
async def test_adapters_are_off_whatever_the_tool_asks(rig: Rig) -> None:
    await rig.vlm.ensure_started(MODEL)
    rig.vlm._loaded_lora_paths = (Path("a.gguf"), Path("b.gguf"))
    seen: List[Dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": []})

    assert rig.vlm._http is not None
    await rig.vlm._http.aclose()
    rig.vlm._http = httpx.AsyncClient(
        base_url="http://stub", transport=httpx.MockTransport(handler)
    )
    r = await rig.post({**ASK, "lora": [{"id": 1, "scale": 1.0}]})
    assert r.status_code == 200
    assert seen[0]["lora"] == [{"id": 0, "scale": 0.0}, {"id": 1, "scale": 0.0}]


@pytest.mark.asyncio
async def test_server_errors_pass_through(rig: Rig) -> None:
    await rig.vlm.ensure_started(MODEL)
    error = {"error": {"code": 400, "type": "exceed_context_size_error"}}
    assert rig.vlm._http is not None
    await rig.vlm._http.aclose()
    rig.vlm._http = httpx.AsyncClient(
        base_url="http://stub",
        transport=httpx.MockTransport(lambda req: httpx.Response(400, json=error)),
    )
    for stream in (False, True):
        r = await rig.post({**ASK, "stream": stream})
        assert (r.status_code, r.json()) == (400, error)
    assert rig.vlm.in_flight == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_a_tool_that_hangs_up_frees_its_slot(rig: Rig, stream: bool) -> None:
    rig.reply_delay_ms = 60_000
    await rig.vlm.ensure_started(MODEL)
    hung_up = asyncio.Event()
    messages = [
        {
            "type": "http.request",
            "body": json.dumps({**ASK, "stream": stream}).encode(),
            "more_body": False,
        }
    ]

    async def receive() -> Dict[str, Any]:
        if messages:
            return messages.pop()
        await hung_up.wait()
        return {"type": "http.disconnect"}

    async def send(message: Dict[str, Any]) -> None:
        pass

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": CHAT,
        "raw_path": CHAT.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 8700),
    }
    call = asyncio.ensure_future(
        rig.app(scope, receive, send)  # type: ignore[arg-type]
    )
    await _until(lambda: rig.vlm.in_flight == 1 and len(rig.sent()) == 1)
    hung_up.set()
    await asyncio.wait_for(call, timeout=30)
    assert rig.vlm.in_flight == 0
    assert rig.vlm.state == STATE_READY


@pytest.mark.asyncio
async def test_a_server_stopped_under_a_request_is_an_error(rig: Rig) -> None:
    rig.reply_delay_ms = 60_000
    call = asyncio.ensure_future(rig.post())
    await _until(lambda: len(rig.sent()) == 1)
    await rig.vlm.shutdown()
    r = await asyncio.wait_for(call, timeout=30)
    assert (r.status_code, _code(r)) == (502, "upstream_failed")
    assert rig.vlm.in_flight == 0


@pytest.mark.asyncio
async def test_a_stream_cut_short_says_so() -> None:
    class Broken:
        async def aiter_bytes(self) -> AsyncIterator[bytes]:
            yield b"data: {}\n\n"
            raise httpx.ReadError("gone")

    chunks = [c async for c in llm_proxy._relay(Broken())]
    last = json.loads(chunks[-1].decode().strip()[len("data: ") :])
    assert last["error"]["code"] == "stream_interrupted"


# ---- the GPU --------------------------------------------------------------


@pytest.mark.asyncio
async def test_training_refuses_with_a_retry(rig: Rig) -> None:
    set_gpu_reservation(lambda: True)
    try:
        r = await rig.post()
    finally:
        set_gpu_reservation(None)
    assert (r.status_code, _code(r)) == (503, "gpu_busy_training")
    assert int(r.headers["retry-after"]) > 0
    assert rig.vlm.model_id is None


@pytest.mark.asyncio
async def test_rendering_blocks_a_load_but_not_a_loaded_model(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    comfy = SimpleNamespace(
        has_active_jobs=lambda: True, is_source_paused=lambda source: False
    )
    monkeypatch.setattr(comfy_api, "_comfy_client", comfy)
    r = await rig.post()
    assert (r.status_code, _code(r)) == (503, "gpu_busy_generation")
    assert "retry-after" in r.headers
    assert rig.vlm.model_id is None
    await rig.vlm.ensure_started(MODEL)
    assert (await rig.post()).status_code == 200


@pytest.mark.asyncio
async def test_a_failed_load_is_a_503(rig: Rig) -> None:
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("secret detail")

    rig.vlm.ensure_started = broken  # type: ignore[method-assign]
    r = await rig.post()
    assert (r.status_code, _code(r)) == (503, "model_load_failed")
    assert "secret" not in r.text


# ---- model names and context ----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "", "general", "writer", MODEL])
async def test_accepted_model_names(rig: Rig, name: Optional[str]) -> None:
    r = await rig.post({**ASK, "model": name})
    assert r.status_code == 200
    assert rig.sent()[0]["model"] == MODEL


@pytest.mark.asyncio
async def test_an_unknown_model_is_refused_without_loading(rig: Rig) -> None:
    r = await rig.post({**ASK, "model": "qwen3vl-8b"})
    assert (r.status_code, _code(r)) == (404, "model_not_found")
    assert MODEL in r.json()["error"]["message"]
    assert rig.vlm.model_id is None


@pytest.mark.asyncio
async def test_no_client_is_a_503(rig: Rig) -> None:
    vlm_api.set_vlm_client(None)
    r = await rig.post()
    assert (r.status_code, _code(r)) == (503, "no_model")


@pytest.mark.asyncio
async def test_models_lists_each_name_with_one_requests_context(rig: Rig) -> None:
    async with rig.http() as http:
        r = await http.get(f"{PREFIX}/models")
    rows = r.json()["data"]
    assert [m["id"] for m in rows] == ["general", MODEL, "writer"]
    spec = REGISTRY[MODEL]
    assert {m["context_length"] for m in rows} == {spec.ctx_size // spec.parallel_slots}
    assert rig.vlm.model_id is None  # listing loads nothing


def test_the_server_is_named_after_the_model() -> None:
    cmd = VlmClient()._build_command(REGISTRY[MODEL], 1)
    assert cmd[cmd.index("--alias") + 1] == MODEL


# ---- thinking -------------------------------------------------------------


@pytest.mark.parametrize(
    "extra, expected",
    [
        ({}, {}),
        ({"enable_thinking": True}, {"enable_thinking": True}),
        ({"enable_thinking": "false"}, {"enable_thinking": False}),
        ({"think": True}, {"enable_thinking": True}),
        ({"thinking": {"type": "enabled"}}, {"enable_thinking": True}),
        ({"thinking": {"type": "disabled"}}, {"enable_thinking": False}),
        ({"reasoning": {"enabled": False}}, {"enable_thinking": False}),
        ({"reasoning": {"effort": "none"}}, {"enable_thinking": False}),
        ({"reasoning_effort": "none"}, {"enable_thinking": False}),
        ({"reasoning_effort": "max"}, {"enable_thinking": True}),
        (
            {"chat_template_kwargs": {"enable_thinking": "true"}},
            {"enable_thinking": True},
        ),
        (
            {"chat_template_kwargs": {"enable_thinking": False, "x": 1}, "think": True},
            {"enable_thinking": False, "x": 1},
        ),
    ],
)
def test_thinking_spellings(extra: Dict[str, Any], expected: Dict[str, Any]) -> None:
    out = normalize_thinking({**ASK, **extra})
    assert out.pop("chat_template_kwargs", {}) == expected
    assert out == ASK


def test_effort_is_sent_only_while_thinking() -> None:
    assert normalize_thinking({"reasoning_effort": "high"}) == {
        "chat_template_kwargs": {"enable_thinking": True},
        "reasoning_effort": "high",
    }
    # Qwen4's template refuses "medium", the level tools send most.
    assert normalize_thinking({"reasoning_effort": "medium"}) == {
        "chat_template_kwargs": {"enable_thinking": True}
    }
    off = {"enable_thinking": False, "reasoning_effort": "high"}
    assert normalize_thinking(off) == {
        "chat_template_kwargs": {"enable_thinking": False}
    }


# ---- access ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_off_by_default(rig: Rig) -> None:
    rig.config = {}
    r = await rig.post()
    assert (r.status_code, _code(r)) == (403, "proxy_disabled")
    async with rig.http() as http:
        assert (await http.get(f"{PREFIX}/models")).status_code == 403
    for models in (None, [], {"llm_proxy": True}, {"llm_proxy": {"enabled": "yes"}}):
        assert get_llm_proxy_enabled({"models": models}) is False


@pytest.mark.asyncio
async def test_other_machines_need_the_api_key(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    r = await rig.post(host="192.168.1.20")
    assert (r.status_code, _code(r)) == (403, "local_only")
    monkeypatch.setattr(
        llm_proxy, "get_server_config", lambda: ServerConfig(api_key="k")
    )
    assert (await rig.post(host="192.168.1.20")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "origin, status",
    [
        ("https://evil.example", 403),
        ("null", 403),
        ("http://127.0.0.1.evil.example", 403),
        ("http://localhost:3000", 200),
        ("http://[::1]:3000", 200),
        ("app://tool", 200),
    ],
)
async def test_other_sites_pages_are_refused(
    rig: Rig, origin: str, status: int
) -> None:
    r = await rig.post(headers={"Origin": origin})
    assert r.status_code == status


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [b"", b"[1]", b"{", b"\xff"])
async def test_a_bad_body_is_a_400(rig: Rig, raw: bytes) -> None:
    async with rig.http() as http:
        r = await http.post(CHAT, content=raw)
    assert (r.status_code, _code(r)) == (400, "invalid_json")


# ---- the setting ----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_setting_is_stored_and_keeps_the_rest(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    store: Dict[str, Any] = {"models": {"huggingface_token": "t"}}
    monkeypatch.setattr(models_api, "load_app_config", lambda: store)
    monkeypatch.setattr(models_api, "save_app_config", lambda config: None)
    rig.app.include_router(models_api.router)
    async with rig.http() as http:
        r = await http.get("/api/models/llm-proxy")
        assert (r.json()["enabled"], r.json()["path"]) == (False, PREFIX)
        r = await http.post("/api/models/llm-proxy", json={"enabled": True})
    assert r.json()["enabled"] is True
    assert r.json()["models"][0]["id"] == "general"
    assert store["models"] == {
        "huggingface_token": "t",
        "llm_proxy": {"enabled": True},
    }


def test_the_app_serves_the_proxy() -> None:
    from backend.main import create_app

    assert f"{PREFIX}/chat/completions" in create_app().openapi()["paths"]
