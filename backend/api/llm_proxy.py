"""OpenAI-compatible proxy to the llama-server Metascan manages.

``/api/llm/v1/models`` and ``/api/llm/v1/chat/completions`` give an external
tool one address that stays valid while the server behind it starts, stops,
swaps models and changes port. A request loads the model when it is not
running and counts as interactive work (like the chat window): Tagging yields
to it. Writer training and ComfyUI generation win: 503 with ``Retry-After``.

Off unless ``models.llm_proxy.enabled``. Without ``METASCAN_API_KEY`` only this
PC may use it, and never a page of another web site; with the key, the
``/api/`` auth middleware decides. Bodies are never logged: they are the
tool's private text.

Errors are OpenAI-shaped, ``{"error": {"message", "type", "code"}}``;
llama-server's own errors pass through unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
from typing import Any, AsyncIterator, Awaitable, Dict, List, Optional, Tuple, TypeVar
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from backend.api import comfy as comfy_api
from backend.api import t2i as t2i_api
from backend.api import vlm as vlm_api
from backend.config import get_llm_proxy_enabled, get_server_config, load_app_config
from backend.dependencies import interactive_vlm_hold
from backend.services.auto_index import generation_busy
from metascan.core.gpu_guard import GPU_BUSY_MESSAGE, GPU_BUSY_TRAINING, gpu_reserved
from metascan.core.vlm_client import STATE_READY, VlmError, VlmNotReady
from metascan.core.vlm_models import (
    REGISTRY,
    detected_cuda_vram_gb,
    serving_spec,
    slot_context,
)

logger = logging.getLogger(__name__)

PREFIX = "/api/llm/v1"
RETRY_AFTER_S = 30
ROLE_NAMES = ("general", "writer")
# The effort levels passed on. A template refuses a level it does not know
# (Qwen4 takes low / high / xhigh, not "medium"); any other level just means
# "think", at the model's own default effort.
_EFFORT_LEVELS = ("low", "high")

router = APIRouter(prefix=PREFIX, tags=["llm-proxy"])

_T = TypeVar("_T")


class ProxyError(Exception):
    """A refusal, answered in OpenAI's error shape."""

    def __init__(
        self, status: int, code: str, message: str, *, retry: bool = False
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry = retry

    def body(self) -> Dict[str, Any]:
        kind = "server_error" if self.status >= 500 else "invalid_request_error"
        return {"error": {"message": str(self), "type": kind, "code": self.code}}

    def response(self) -> JSONResponse:
        headers = {"Retry-After": str(RETRY_AFTER_S)} if self.retry else None
        return JSONResponse(self.body(), status_code=self.status, headers=headers)


# ---- access ---------------------------------------------------------------


def _is_loopback(host: Optional[str]) -> bool:
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return bool((mapped or ip).is_loopback)


def _foreign_page(origin: Optional[str]) -> bool:
    """True for a request a web page of another site made. Desktop apps send
    no Origin, or one with their own scheme (``app://``, ``file://``)."""
    if origin is None:
        return False
    if origin == "null":  # a sandboxed page
        return True
    try:
        parts = urlsplit(origin)
        return parts.scheme in ("http", "https") and not _is_loopback(parts.hostname)
    except ValueError:
        return True


async def _check_access(request: Request) -> None:
    if not get_llm_proxy_enabled(await asyncio.to_thread(load_app_config)):
        raise ProxyError(
            403,
            "proxy_disabled",
            "The Metascan LLM proxy is off. Turn it on in Config -> Models "
            '("External tools").',
        )
    if get_server_config().api_key:
        return  # the /api/ auth middleware checked the key
    client = request.client.host if request.client else None
    if not _is_loopback(client) or _foreign_page(request.headers.get("origin")):
        raise ProxyError(
            403,
            "local_only",
            "Only programs on this PC may use the Metascan LLM proxy unless "
            "METASCAN_API_KEY is set.",
        )


# ---- models ---------------------------------------------------------------


def _served(role: Any) -> Tuple[Any, Optional[str]]:
    """The role's client and the model it serves (loaded or not)."""
    client = vlm_api.get_vlm_client(role)
    if client is None:
        return None, None
    model_id = getattr(client, "preferred_model_id", None) or client.model_id
    return client, model_id if model_id in REGISTRY else None


def _resolve(name: Any) -> Tuple[Any, str]:
    """The client and model id a request's ``model`` names: a role, or a
    model id a role uses. No name means the general role."""
    if name is None or name == "":
        name = "general"
    known: List[str] = []
    for role in ROLE_NAMES:
        client, model_id = _served(role)
        if model_id is None:
            continue
        if name in (role, model_id):
            return client, model_id
        known += [role, model_id]
    if not known:
        raise ProxyError(503, "no_model", "Metascan has no language model set up.")
    if name in ROLE_NAMES:
        raise ProxyError(503, "no_model", f"Metascan has no {name} model set up.")
    raise ProxyError(
        404,
        "model_not_found",
        "Unknown model. Use one of: " + ", ".join(dict.fromkeys(known)),
    )


def model_rows() -> List[Dict[str, Any]]:
    """The names a tool may use, each with the context one request gets (the
    server's total is split across its parallel slots)."""
    rows: Dict[str, Dict[str, Any]] = {}
    vram = detected_cuda_vram_gb()
    for role in ROLE_NAMES:
        client, model_id = _served(role)
        if model_id is None:
            continue
        wanted = getattr(client, "context_per_request", None)
        context = slot_context(serving_spec(REGISTRY[model_id], vram, wanted))
        for name in (role, model_id):
            rows.setdefault(
                name,
                {
                    "id": name,
                    "object": "model",
                    "created": 0,
                    "owned_by": "metascan",
                    "context_length": context,
                    "meta": {"n_ctx": context, "model_id": model_id},
                },
            )
    return list(rows.values())


# ---- the request ----------------------------------------------------------


def _as_switch(value: Any) -> Optional[bool]:
    """A tool's on / off value, or None when it says neither."""
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):  # {"type": "enabled"}, {"enabled": true}, ...
        for key in ("type", "enabled", "effort"):
            if key in value:
                return _as_switch(value[key])
        return None
    if isinstance(value, str):
        word = value.strip().lower()
        if word in ("false", "off", "disabled", "none", "no", "0"):
            return False
        if word in ("true", "on", "enabled", "yes", "1", "adaptive"):
            return True
        if word in ("minimal", "low", "medium", "high", "xhigh", "max"):
            return True
    return None


def normalize_thinking(body: Dict[str, Any]) -> Dict[str, Any]:
    """``body`` with its thinking switch in the one form llama-server takes:
    a boolean ``chat_template_kwargs.enable_thinking``.

    Tools spell it several ways, and llama-server ignores a top-level
    ``enable_thinking``, refuses the string "true", and fails with a 500 on
    a ``reasoning_effort`` while thinking is off (Qwen4's template). The most
    explicit spelling wins; with none, thinking stays off, the server's
    default."""
    out = dict(body)
    kwargs = out.pop("chat_template_kwargs", None)
    kwargs = dict(kwargs) if isinstance(kwargs, dict) else {}
    effort = out.pop("reasoning_effort", None)
    reasoning = out.pop("reasoning", None)
    if effort is None and isinstance(reasoning, dict):
        effort = reasoning.get("effort")
    candidates = (
        kwargs.pop("enable_thinking", None),
        out.pop("enable_thinking", None),
        out.pop("thinking", None),
        out.pop("think", None),
        reasoning,
        effort,
    )
    switches = (_as_switch(c) for c in candidates)
    thinking = next((s for s in switches if s is not None), None)
    if thinking is not None:
        kwargs["enable_thinking"] = thinking
    if thinking and effort in _EFFORT_LEVELS:
        out["reasoning_effort"] = effort
    if kwargs:
        out["chat_template_kwargs"] = kwargs
    return out


async def _read_body(request: Request) -> Dict[str, Any]:
    try:
        body = json.loads(await request.body())
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise ProxyError(400, "invalid_json", "The body must be a JSON object.")
    return body


def _drop_result(task: "asyncio.Future[Any]") -> None:
    """Mark a load nobody waits for any more as seen."""
    if not task.cancelled():
        task.exception()


async def _ensure_loaded(client: Any, model_id: str) -> None:
    """Load the model unless something with a better claim has the GPU."""
    if gpu_reserved():
        raise ProxyError(503, GPU_BUSY_TRAINING, GPU_BUSY_MESSAGE, retry=True)
    if client.state != STATE_READY and generation_busy(
        t2i_api.get_t2i_runner(), comfy_api.get_comfy_client()
    ):
        # Metascan unloaded the model to render: loading it now would take
        # the memory ComfyUI is using.
        raise ProxyError(
            503, "gpu_busy_generation", "GPU busy: generating images", retry=True
        )
    # A tool that hangs up must not abort a half-started server.
    load = asyncio.ensure_future(
        client.ensure_started(model_id, unless_stopped_since=client.explicit_stops)
    )
    load.add_done_callback(_drop_result)
    try:
        await asyncio.shield(load)
    except VlmNotReady as e:
        raise ProxyError(503, "model_not_ready", str(e), retry=True) from e
    except Exception as e:
        logger.warning("LLM proxy: loading %s failed: %s", model_id, type(e).__name__)
        raise ProxyError(
            503, "model_load_failed", f"{model_id} could not be loaded.", retry=True
        ) from e


class _ClientGone(Exception):
    """The tool closed the connection."""


async def _unless_gone(request: Request, work: Awaitable[_T]) -> _T:
    """``work``'s result; cancels it when the tool hangs up, so an abandoned
    request frees its slot. Only once the body has been read."""

    async def gone() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    task = asyncio.ensure_future(work)
    watcher = asyncio.ensure_future(gone())
    try:
        await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            return task.result()
        raise _ClientGone()
    finally:
        for t in (task, watcher):
            if not t.done():
                t.cancel()
        await asyncio.gather(task, watcher, return_exceptions=True)


class _ClosingStream(StreamingResponse):
    """A stream that releases the upstream request however it ends, also when
    the tool leaves before the first chunk (the generator never runs then)."""

    def __init__(self, *args: Any, resources: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._resources = resources

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._resources.aclose()


async def _relay(upstream: Any) -> AsyncIterator[bytes]:
    try:
        async for chunk in upstream.aiter_bytes():
            yield chunk
    except Exception as e:
        # The status is long sent: say it in the stream, as OpenAI does.
        logger.warning("LLM proxy: stream ended early: %s", type(e).__name__)
        error = ProxyError(503, "stream_interrupted", "The model was stopped.")
        yield f"\n\ndata: {json.dumps(error.body())}\n\n".encode("utf-8")


@router.get("/models")
async def list_models(request: Request) -> Response:
    try:
        await _check_access(request)
        rows = await asyncio.to_thread(model_rows)
    except ProxyError as e:
        return e.response()
    return JSONResponse({"object": "list", "data": rows})


@router.post("/chat/completions")
async def chat_completions(request: Request) -> Response:
    resources = contextlib.AsyncExitStack()
    handed_over = False
    try:
        await _check_access(request)
        body = normalize_thinking(await _read_body(request))
        client, model_id = _resolve(body.get("model"))
        body["model"] = model_id
        # A slot is the server's to pick: a pinned one can be Tagging's.
        body.pop("id_slot", None)

        resources.enter_context(interactive_vlm_hold("External tool"))

        async def open_upstream() -> Any:
            await _ensure_loaded(client, model_id)
            return await resources.enter_async_context(client.forward_chat(body))

        upstream = await _unless_gone(request, open_upstream())
        media_type = upstream.headers.get("content-type", "application/json")
        if media_type.startswith("text/event-stream"):
            handed_over = True
            return _ClosingStream(
                _relay(upstream),
                status_code=upstream.status_code,
                media_type=media_type,
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                resources=resources,
            )
        content = await _unless_gone(request, upstream.aread())
        return Response(
            content, status_code=upstream.status_code, media_type=media_type
        )
    except ProxyError as e:
        return e.response()
    except _ClientGone:
        return Response(status_code=499)  # nobody reads it
    except VlmNotReady as e:
        return ProxyError(503, "model_not_ready", str(e), retry=True).response()
    except Exception as e:
        if not isinstance(e, VlmError):
            logger.error("LLM proxy: request failed: %s", type(e).__name__)
        return ProxyError(
            502, "upstream_failed", "The model server did not answer.", retry=True
        ).response()
    finally:
        if not handed_over:
            await resources.aclose()
