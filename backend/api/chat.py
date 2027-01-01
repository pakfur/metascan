"""Streaming multi-turn chat with a Qwen VLM, the prompt writer's by default.

Backs the chat window opened from an image's context menu ("Prompt
Playground…"). Deliberately separate from ``backend/api/prompt.py``: the
prompt endpoints are single-shot generate / transform / clean calls with
fixed meta-prompts, while this endpoint is a free-form conversation where
the client owns the system prompt and the full message history.

It talks to the ``writer`` role (the model T2I and I2V prompts are written
with, every adapter off), or to the installed model the request names, which
changes no role (``VlmRoles.playground_client``). Either llama-server is
started on demand: nothing has to be loaded in Config first.

The response is NDJSON (``application/x-ndjson``), one JSON object per
line:

* ``{"type": "loading", "vlm_model_id": str}`` — first, when the model has to
  be started before it can answer
* ``{"type": "delta", "text": "..."}`` — answer tokens
* ``{"type": "reasoning", "text": "..."}`` — thinking tokens (reasoning
  models only)
* ``{"type": "done", "elapsed_ms": int, "vlm_model_id": str}`` — success
* ``{"type": "error", "message": str}`` — failure after streaming began,
  a model that would not load included

Errors that can be detected before the stream starts (model not
installed, missing file, bad history) are returned as ordinary HTTP errors so the
frontend's error handling matches every other endpoint.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import (
    Any,
    AsyncIterator,
    Coroutine,
    Dict,
    List,
    Literal,
    Optional,
    Set,
    TypeVar,
)

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.api import vlm as vlm_api
from backend.dependencies import interactive_vlm_hold
from backend.services.gpu_lock import GPU_FREE
from metascan.core.vlm_client import STATE_READY, VlmClient, VlmError
from metascan.core.vlm_models import REGISTRY, is_retired, writer_missing_hint
from metascan.core.vlm_select import (
    VlmSelectError,
    pick_vlm_model,
    vlm_model_installed,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/chat", tags=["chat"])

_T = TypeVar("_T")


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    messages: List[ChatMessage] = Field(min_length=1)
    system_prompt: str = ""
    # The model to answer with; None: the prompt writer's.
    model_id: Optional[str] = None
    # When set (and ``include_image`` is true) the image is attached to
    # the first user message of the conversation.
    file_path: Optional[str] = None
    include_image: bool = False
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1024, ge=1, le=8192)


# Model loads in progress: the loop keeps only weak references to tasks.
_loads: Set["asyncio.Task[Any]"] = set()


async def _model_to_use(choice: Optional[str]) -> str:
    """``choice``, or the prompt writer's model; an HTTP error when it
    cannot answer."""
    writer = vlm_api.get_writer_vlm()
    if writer is None:
        raise HTTPException(status_code=503, detail="The prompt writer is not running")
    if choice is not None:
        if choice not in REGISTRY:
            raise HTTPException(status_code=422, detail=f"unknown model: {choice}")
        if is_retired(choice):
            raise HTTPException(status_code=422, detail=f"{choice} is retired")
        if not await asyncio.to_thread(vlm_model_installed, choice):
            raise HTTPException(
                status_code=503,
                detail=f"{choice} is not installed — download it in Models",
            )
        return choice
    try:
        model_id = await asyncio.to_thread(pick_vlm_model, writer, "writer")
    except VlmSelectError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    if not await asyncio.to_thread(vlm_model_installed, model_id):
        raise HTTPException(status_code=503, detail=writer_missing_hint(model_id))
    return model_id


def _load_done(task: "asyncio.Task[Any]") -> None:
    _loads.discard(task)
    if not task.cancelled():
        task.exception()  # seen, also when nobody waits for it any more


async def _finish(work: Coroutine[Any, Any, _T]) -> _T:
    """``work``'s result. Stop or a closed window ends only the wait: a model
    switch or load must not be left half done."""
    task = asyncio.create_task(work)
    _loads.add(task)
    task.add_done_callback(_load_done)
    return await asyncio.shield(task)


def _ndjson(obj: Dict[str, Any]) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


@router.post("", dependencies=GPU_FREE)
async def chat(body: ChatRequest) -> StreamingResponse:
    if body.messages[-1].role != "user":
        raise HTTPException(
            status_code=422, detail="last message must be from the user"
        )

    image_path: Optional[Path] = None
    if body.include_image:
        if not body.file_path:
            raise HTTPException(
                status_code=422, detail="include_image requires file_path"
            )
        image_path = Path(body.file_path)
        if not image_path.is_file():
            raise HTTPException(
                status_code=404, detail=f"file not found: {body.file_path}"
            )
        if not VlmClient.is_image_path(image_path):
            raise HTTPException(
                status_code=422,
                detail=f"not an image the VLM can read: {image_path.suffix}",
            )

    messages: List[Dict[str, str]] = []
    if body.system_prompt.strip():
        messages.append({"role": "system", "content": body.system_prompt})
    messages.extend({"role": m.role, "content": m.content} for m in body.messages)

    model_id = await _model_to_use(body.model_id)

    async def stream() -> AsyncIterator[bytes]:
        # Tagging yields for the request plus a grace: a chat has no clear end.
        with interactive_vlm_hold("Chat"):
            try:
                client = await _finish(vlm_api.get_playground_vlm(body.model_id))
                if client.state != STATE_READY:
                    yield _ndjson({"type": "loading", "vlm_model_id": model_id})
                # An explicit unload (for a ComfyUI render) landing meanwhile
                # wins over the load.
                await _finish(
                    client.ensure_started(
                        model_id, unless_stopped_since=client.explicit_stops
                    )
                )
            except Exception as e:
                logger.warning("chat: loading %s failed: %s", model_id, e)
                reason = str(e) or type(e).__name__
                yield _ndjson(
                    {
                        "type": "error",
                        "message": f"{model_id} could not be loaded: {reason}",
                    }
                )
                return
            start = time.monotonic()
            try:
                async for kind, text in client.chat_stream(
                    messages=messages,
                    image_path=image_path,
                    temperature=body.temperature,
                    max_tokens=body.max_tokens,
                ):
                    yield _ndjson(
                        {"type": "delta" if kind == "content" else kind, "text": text}
                    )
            except VlmError as e:
                logger.warning("chat stream failed: %s", e)
                yield _ndjson({"type": "error", "message": str(e)})
                return
        elapsed = int((time.monotonic() - start) * 1000)
        yield _ndjson(
            {
                "type": "done",
                "elapsed_ms": elapsed,
                "vlm_model_id": client.model_id or "",
            }
        )

    return StreamingResponse(stream(), media_type="application/x-ndjson")
