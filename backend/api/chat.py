"""Streaming multi-turn chat with the prompt writer's VLM.

Backs the chat window opened from an image's context menu ("Prompt
Playground…"). Deliberately separate from ``backend/api/prompt.py``: the
prompt endpoints are single-shot generate / transform / clean calls with
fixed meta-prompts, while this endpoint is a free-form conversation where
the client owns the system prompt and the full message history.

It talks to the ``writer`` role (the model T2I and I2V prompts are written
with, every adapter off) and starts its llama-server on demand, as they do:
nothing has to be loaded in Config first.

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

Errors that can be detected before the stream starts (writer model not
installed, missing file, bad history) are returned as ordinary HTTP errors so the
frontend's error handling matches every other endpoint.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Literal, Optional, Set, Tuple

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.api import vlm as vlm_api
from backend.dependencies import interactive_vlm_hold
from backend.services.gpu_lock import GPU_FREE
from metascan.core.vlm_client import STATE_READY, VlmClient, VlmError
from metascan.core.vlm_models import writer_missing_hint
from metascan.core.vlm_select import (
    VlmSelectError,
    pick_vlm_model,
    vlm_model_installed,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/chat", tags=["chat"])


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    messages: List[ChatMessage] = Field(min_length=1)
    system_prompt: str = ""
    # When set (and ``include_image`` is true) the image is attached to
    # the first user message of the conversation.
    file_path: Optional[str] = None
    include_image: bool = False
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1024, ge=1, le=8192)


# Model loads in progress: the loop keeps only weak references to tasks.
_loads: Set["asyncio.Task[None]"] = set()


async def _writer() -> Tuple[Any, str]:
    """The prompt writer's client and the model to start it with."""
    client = vlm_api.get_writer_vlm()
    if client is None:
        raise HTTPException(status_code=503, detail="The prompt writer is not running")
    try:
        model_id = await asyncio.to_thread(pick_vlm_model, client, "writer")
    except VlmSelectError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    if not await asyncio.to_thread(vlm_model_installed, model_id):
        raise HTTPException(status_code=503, detail=writer_missing_hint(model_id))
    return client, model_id


def _load_done(task: "asyncio.Task[None]") -> None:
    _loads.discard(task)
    if not task.cancelled():
        task.exception()  # seen, also when nobody waits for it any more


async def _ensure_loaded(client: Any, model_id: str) -> None:
    """Start the model (at once when it is running). Shielded: Stop or a
    closed window must not abort a half-started server. An explicit unload
    (for a ComfyUI render) that lands meanwhile wins over the load."""
    load = asyncio.create_task(
        client.ensure_started(model_id, unless_stopped_since=client.explicit_stops)
    )
    _loads.add(load)
    load.add_done_callback(_load_done)
    await asyncio.shield(load)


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

    client, model_id = await _writer()

    async def stream() -> AsyncIterator[bytes]:
        # Tagging yields for the request plus a grace: a chat has no clear end.
        with interactive_vlm_hold("Chat"):
            if client.state != STATE_READY:
                yield _ndjson({"type": "loading", "vlm_model_id": model_id})
            try:
                await _ensure_loaded(client, model_id)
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
