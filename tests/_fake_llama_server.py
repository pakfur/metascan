"""A minimal stand-in for llama-server used by VlmClient tests.

Spawned as a subprocess via ``sys.executable`` so the VlmClient under test
can manage it the same way it manages the real binary (start, /health,
SIGTERM, restart, etc.). One ephemeral port per fixture instance.
"""

from __future__ import annotations

import asyncio
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path
from typing import Optional, Sequence

import httpx


_FAKE_SCRIPT = textwrap.dedent(
    """
    import argparse, asyncio, json, sys
    from aiohttp import web

    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--load-ms", type=int, default=0)
    ap.add_argument("--canned-response", type=str, default='["a","b","c"]')
    ap.add_argument("--crash-after-n", type=int, default=0)
    ap.add_argument("--health-fails-forever", action="store_true")
    ap.add_argument("--reply-delay-ms", type=int, default=0)
    ap.add_argument("--term-delay-ms", type=int, default=0)
    # JSON lines: {"argv": [...]} at start, then {"body": {...}} per chat
    # request -- what a test asserts the client spawned with and sent.
    ap.add_argument("--record", type=str, default="")
    # llama-server flags the fake accepts and ignores (they are recorded).
    ap.add_argument("--lora", action="append", default=[])
    ap.add_argument("--lora-init-without-apply", action="store_true")
    args = ap.parse_args()

    def record(entry):
        if args.record:
            with open(args.record, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\\n")

    record({"argv": sys.argv[1:]})

    state = {"ready": False, "served": 0}
    # As the real llama-server (b10456, b13418): every --lora starts at
    # scale 1.0 even with --lora-init-without-apply.
    scales = [1.0] * len(args.lora)

    async def health(request):
        if args.health_fails_forever or not state["ready"]:
            return web.Response(status=503, text='{"status":"loading"}')
        return web.json_response({"status": "ok"})

    async def lora_get(request):
        return web.json_response(
            [{"id": i, "path": p, "scale": scales[i]} for i, p in enumerate(args.lora)]
        )

    async def lora_post(request):
        body = await request.json()
        record({"lora_adapters": body})
        for item in body:
            scales[int(item["id"])] = float(item["scale"])
        return web.json_response({"success": True})

    def applied(body):
        # The adapters a request runs with: a non-empty "lora" list sets
        # the ids it names and leaves the rest at 0; no field, or an empty
        # list, uses the server-wide scales.
        req = body.get("lora")
        if req:
            eff = [0.0] * len(args.lora)
            for item in req:
                eff[int(item["id"])] = float(item["scale"])
        else:
            eff = list(scales)
        return [i for i, s in enumerate(eff) if s != 0.0]

    async def chat(request):
        body = await request.json()
        record({"body": body, "applied": applied(body)})
        if args.reply_delay_ms:
            await asyncio.sleep(args.reply_delay_ms / 1000.0)
        state["served"] += 1
        if body.get("stream"):
            out = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await out.prepare(request)
            for word in ("one ", "two"):
                chunk = {"choices": [{"index": 0, "delta": {"content": word}}]}
                await out.write(f"data: {json.dumps(chunk)}\\n\\n".encode())
            await out.write(b"data: [DONE]\\n\\n")
            return out
        resp = {
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": args.canned_response},
                "finish_reason": "stop",
            }],
        }
        async def crash_later():
            await asyncio.sleep(0.05)
            sys.exit(1)
        if args.crash_after_n and state["served"] >= args.crash_after_n:
            asyncio.create_task(crash_later())
        return web.json_response(resp)

    async def main():
        if args.load_ms:
            await asyncio.sleep(args.load_ms / 1000.0)
        state["ready"] = True
        sys.stderr.write("READY\\n")
        sys.stderr.flush()
        app = web.Application()
        app.router.add_get("/health", health)
        app.router.add_get("/lora-adapters", lora_get)
        app.router.add_post("/lora-adapters", lora_post)
        app.router.add_post("/v1/chat/completions", chat)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", args.port)
        await site.start()
        if args.term_delay_ms:
            # A slow shutdown like a real llama-server freeing VRAM: on
            # SIGTERM stop listening and drop every open connection at
            # once, but only exit after the delay.
            import os, signal

            async def term():
                if state.get("terming"):
                    return
                state["terming"] = True
                await site.stop()
                for conn in list(runner.server.connections):
                    if conn.transport is not None:
                        conn.transport.abort()
                await asyncio.sleep(args.term_delay_ms / 1000.0)
                os._exit(0)

            asyncio.get_running_loop().add_signal_handler(
                signal.SIGTERM, lambda: asyncio.ensure_future(term())
            )
        while True:
            await asyncio.sleep(3600)

    asyncio.run(main())
    """
).strip()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeLlamaServer:
    """Async context manager that spawns and tears down a fake llama-server."""

    def __init__(
        self,
        *,
        load_ms: int = 0,
        canned_response: str = '["a", "b", "c"]',
        crash_after_n_requests: int = 0,
        health_fails_forever: bool = False,
    ) -> None:
        self._load_ms = load_ms
        self._canned = canned_response
        self._crash_after = crash_after_n_requests
        self._health_fails = health_fails_forever
        self._port = _free_port()
        self._proc: Optional[subprocess.Popen] = None  # type: ignore[type-arg]
        self._script_path: Optional[Path] = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    @property
    def port(self) -> int:
        return self._port

    def process_returncode(self) -> Optional[int]:
        if self._proc is None:
            return None
        return self._proc.poll()

    def _raise_if_subprocess_died(self, phase: str) -> None:
        """If the subprocess has exited, raise with its captured stderr.

        Without this, a subprocess that dies at import time (e.g.
        ``ModuleNotFoundError: No module named 'aiohttp'``) is invisible:
        every /health probe raises ``ConnectionRefused`` which the polling
        loops below swallow, and the test eventually times out with a
        generic "did not become ready" message that hides the real cause.
        """
        if self._proc is None:
            return
        rc = self._proc.poll()
        if rc is None:
            return
        stderr = b""
        if self._proc.stderr is not None:
            try:
                stderr = self._proc.stderr.read() or b""
            except Exception:
                pass
        raise RuntimeError(
            f"fake llama-server subprocess exited with rc={rc} during {phase}. "
            f"stderr:\n{stderr.decode(errors='replace')}"
        )

    async def wait_ready(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        async with httpx.AsyncClient(timeout=1.0) as client:
            while time.monotonic() < deadline:
                # Catch subprocess death BEFORE issuing another /health probe —
                # otherwise we silently consume the whole timeout polling a
                # process that's already exited.
                self._raise_if_subprocess_died("readiness wait")
                try:
                    r = await client.get(f"{self.base_url}/health")
                    if r.status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.05)
        # Final check at the timeout boundary — surfaces a death that
        # happened in the last polling slot.
        self._raise_if_subprocess_died("readiness wait")
        raise TimeoutError("fake llama-server did not become ready")

    async def __aenter__(self) -> "FakeLlamaServer":
        fd = tempfile.NamedTemporaryFile(
            prefix="fake_llama_", suffix=".py", delete=False, mode="w"
        )
        fd.write(_FAKE_SCRIPT)
        fd.close()
        self._script_path = Path(fd.name)
        cmd = [
            sys.executable,
            str(self._script_path),
            "--port",
            str(self._port),
            "--load-ms",
            str(self._load_ms),
            "--canned-response",
            self._canned,
            "--crash-after-n",
            str(self._crash_after),
        ]
        if self._health_fails:
            cmd.append("--health-fails-forever")
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
        # Brief startup-death check. An import-time failure (e.g. missing
        # aiohttp in the venv) kills the subprocess in ~10 ms; without
        # this, tests that bypass ``wait_ready`` and probe /health
        # directly would consume their entire poll budget waiting for a
        # process that's already gone.
        for _ in range(6):  # ~30 ms total — well under typical aiohttp import time
            await asyncio.sleep(0.005)
            if self._proc.poll() is not None:
                self._raise_if_subprocess_died("startup")
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:  # type: ignore[override]
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
        if self._script_path is not None:
            try:
                self._script_path.unlink()
            except FileNotFoundError:
                pass


_SCRIPT_FILE: Optional[Path] = None


def fake_llama_command(
    port: int,
    *,
    canned_response: str = '["a", "b", "c"]',
    reply_delay_ms: int = 0,
    term_delay_ms: int = 0,
    load_ms: int = 0,
    record: Optional[Path] = None,
    extra_args: Sequence[str] = (),
) -> list:
    """argv that runs the fake llama-server on ``port`` -- for a real
    ``VlmClient`` to Popen (override its ``_build_command``), so terminate,
    proc.wait and a slow shutdown are real."""
    global _SCRIPT_FILE
    if _SCRIPT_FILE is None or not _SCRIPT_FILE.exists():
        fd = tempfile.NamedTemporaryFile(
            prefix="fake_llama_", suffix=".py", delete=False, mode="w"
        )
        fd.write(_FAKE_SCRIPT)
        fd.close()
        _SCRIPT_FILE = Path(fd.name)
    return [
        sys.executable,
        str(_SCRIPT_FILE),
        "--port",
        str(port),
        "--load-ms",
        str(load_ms),
        "--canned-response",
        canned_response,
        "--reply-delay-ms",
        str(reply_delay_ms),
        "--term-delay-ms",
        str(term_delay_ms),
        *(["--record", str(record)] if record is not None else []),
        *extra_args,
    ]
