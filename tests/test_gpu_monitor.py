"""The GPU meter: readings, llama-server's counters, the sampler, the API."""

import asyncio
import subprocess
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import gpu as gpu_api
from backend.services import gpu_monitor as gm
from backend.services.gpu_monitor import GpuMonitor, Probe, UnloadRefused
from metascan.core import gpu_stats
from metascan.core.gpu_guard import set_gpu_reservation
from metascan.core.gpu_stats import GpuReading, ProcessVram
from metascan.core.vlm_client import LlmCounters, VlmClient, _parse_counters
from tests._fake_llama_server import FakeLlamaServer

LLM_PID, COMFY_PID = 100, 200


# ---- readings --------------------------------------------------------------


def _smi(monkeypatch, stdout, returncode=0):
    monkeypatch.setattr(
        gpu_stats.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, returncode, stdout, ""),
    )


def test_read_gpu_takes_the_first_card(monkeypatch):
    _smi(
        monkeypatch,
        "Card A, 32768, 8192, 94, 61, 300.5, 575.00\nCard B, 1, 1, 1, 1, 1, 1\n",
    )
    gpu = gpu_stats.read_gpu()
    assert gpu == GpuReading("Card A", 32.0, 24.0, 8.0, 94.0, 61.0, 300.5, 575.0)


def test_read_gpu_keeps_what_the_card_does_report(monkeypatch):
    _smi(monkeypatch, "Card, 8192, 4096, [N/A], [N/A], [N/A], [N/A]\n")
    gpu = gpu_stats.read_gpu()
    assert gpu is not None and gpu.free_gb == 4.0
    assert gpu.load_pct is None and gpu.power_w is None


def test_read_gpu_without_nvidia(monkeypatch):
    def missing(*a, **k):
        raise FileNotFoundError

    monkeypatch.setattr(gpu_stats.subprocess, "run", missing)
    assert gpu_stats.read_gpu() is None
    _smi(monkeypatch, "", returncode=9)
    assert gpu_stats.read_gpu() is None


def test_process_memory_off_windows_has_no_spill(monkeypatch):
    monkeypatch.setattr(gpu_stats.sys, "platform", "linux")
    _smi(monkeypatch, "100, 2048\n200, [N/A]\n")
    assert gpu_stats.ProcessVramReader().read() == {100: ProcessVram(2.0, None)}


def test_counter_instances_add_up_per_process():
    assert gpu_stats._by_pid(
        [
            ("pid_100_luid_0x0_0x1_phys_0", 5),
            ("pid_100_luid_0x0_0x2_phys_0", 7),
            ("pid_200_luid_0x0_0x1_phys_0", 1),
            ("_Total", 99),
        ]
    ) == {100: 12, 200: 1}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows counters")
def test_the_windows_counters_answer_or_give_up_quietly():
    reader = gpu_stats.ProcessVramReader()
    try:
        for _ in range(2):
            for value in reader.read().values():
                assert value.vram_gb >= 0 and (value.spilled_gb or 0) >= 0
    finally:
        reader.close()


# ---- llama-server's counters --------------------------------------------------

METRICS = """# HELP llamacpp:tokens_predicted_total Number of generation tokens
# TYPE llamacpp:tokens_predicted_total counter
llamacpp:tokens_predicted_total 30
llamacpp:tokens_predicted_seconds_total 1.5
llamacpp:prompt_cache_disk_skips_total{reason="lora"} 0
"""


def _slot(busy, written=None):
    slot = {"is_processing": busy}
    if written is not None:
        slot["next_token"] = [{"n_decoded": written}]
    return slot


def test_counters_add_running_requests_to_finished_ones():
    read = _parse_counters(
        METRICS, [_slot(True, 12), _slot(True, 0), _slot(False, 9), _slot(False)]
    )
    assert read == LlmCounters(
        busy=2, reading=1, done_tokens=30, done_seconds=1.5, running_tokens=12
    )
    assert read.tokens == 42


async def test_counters_of_a_server_that_has_none():
    """An old build, or one that answers 404: no numbers, never an error."""
    async with FakeLlamaServer() as fake:
        client = VlmClient(spawn_override=lambda model_id: fake.base_url)
        assert await client.counters() is None
        try:
            await client.start("qwen3vl-2b")
            assert await client.counters() is None
        finally:
            await client.shutdown()


def test_llama_server_is_started_with_its_counters_on():
    from metascan.core.vlm_models import REGISTRY

    assert "--metrics" in VlmClient()._build_command(REGISTRY["qwen3vl-4b"], 1)


# ---- the sampler ---------------------------------------------------------------


class FakeVlm:
    def __init__(self):
        self.state = "ready"
        self.model_id = "qwen4-35b-a3b-q4"
        self.pid = LLM_PID
        self.in_flight = 0
        self.read = LlmCounters(0, 0, 0, 0.0, 0)

    async def counters(self):
        return self.read


class FakeComfy:
    base_url = "http://127.0.0.1:8188"

    def __init__(self):
        self.queue = 0
        self.ours = False
        self.freed = 0
        self.asked = 0

    async def queue_remaining(self, timeout_s=1.0):
        self.asked += 1
        return self.queue

    def has_active_jobs(self):
        return self.ours

    async def free_memory_if_idle(self):
        if self.queue or self.ours:
            return False
        self.freed += 1
        return True


@pytest.fixture
def rig():
    vlm, comfy = FakeVlm(), FakeComfy()
    world = SimpleNamespace(
        vlm=vlm, comfy=comfy, now=1000.0, sent=[], free=5.0, spilled=0.2, comfy_gb=6.0
    )

    def probe():
        return Probe(
            GpuReading("Card", 32.0, 32.0 - world.free, world.free, 94, 60, 300, 575),
            {
                LLM_PID: ProcessVram(23.0, world.spilled),
                COMFY_PID: ProcessVram(world.comfy_gb, 0.0),
            },
        )

    def build(**kw):
        args = dict(
            get_vlms=lambda: [vlm],
            comfy=comfy,
            publish=world.sent.append,
            watched=lambda: True,
            auto_unload=True,
            probe=probe,
            clock=lambda: world.now,
        )
        monitor = GpuMonitor(**{**args, **kw})
        monitor._comfy_pid = COMFY_PID
        return monitor

    world.build = build
    return world


async def _squeeze(rig, monitor, requests=1):
    rig.free, rig.spilled = 1.0, 3.7
    rig.vlm.in_flight = requests
    for _ in range(gm.SQUEEZED_SAMPLES):
        rig.now += gm.INTERVAL_S
        sample = await monitor.sample()
    await asyncio.sleep(0.01)
    return sample


async def test_speed_counts_running_and_finished_requests(rig):
    monitor = rig.build()
    rig.vlm.read = LlmCounters(1, 0, 100, 1.0, 50)
    await monitor.sample()
    rig.now += 2
    # That request ended at 250 tokens and another one wrote 100 since.
    rig.vlm.read = LlmCounters(1, 0, 350, 2.5, 100)
    sample = await monitor.sample()
    assert sample["llm"]["tokens_per_s"] == 150.0
    assert sample["status"] == "writing"


async def test_speed_of_a_request_between_two_samples(rig):
    """A half-second answer is not spread over the whole interval."""
    monitor = rig.build()
    await monitor.sample()
    rig.now += 2
    rig.vlm.read = LlmCounters(0, 0, 75, 0.5, 0)
    assert (await monitor.sample())["llm"]["tokens_per_s"] == 150.0
    rig.now += 2
    sample = await monitor.sample()
    assert sample["llm"]["tokens_per_s"] is None
    assert sample["llm"]["last_tokens_per_s"] == 150.0
    assert sample["status"] == "idle"


async def test_a_restarted_server_is_measured_afresh(rig):
    monitor = rig.build()
    rig.vlm.read = LlmCounters(1, 0, 900, 9.0, 0)
    await monitor.sample()
    rig.now += 2
    rig.vlm.pid = 101
    rig.vlm.read = LlmCounters(1, 0, 0, 0.0, 10)
    assert (await monitor.sample())["llm"]["tokens_per_s"] is None


async def test_a_server_too_busy_to_answer_still_counts_as_working(rig):
    monitor = rig.build()
    rig.vlm.read = LlmCounters(1, 0, 0, 0.0, 10)
    await monitor.sample()
    rig.now += 2
    rig.vlm.read, rig.vlm.in_flight = None, 1
    assert (await monitor.sample())["status"] == "reading"
    rig.now += 2
    rig.vlm.read = LlmCounters(1, 0, 0, 0.0, 410)
    assert (await monitor.sample())["llm"]["tokens_per_s"] == 100.0


async def test_status_follows_the_model_and_comfyui(rig):
    monitor = rig.build()
    assert (await monitor.sample())["status"] == "idle"
    rig.comfy.queue = 1
    assert (await monitor.sample())["status"] == "rendering"
    rig.vlm.state = "loading"
    sample = await monitor.sample()
    assert sample["status"] == "loading"
    assert sample["llm"]["models"] == ["Qwen4 35B-A3B"]
    rig.vlm.state, rig.comfy.queue = "stopped", 0
    assert (await monitor.sample())["status"] == "off"
    set_gpu_reservation(lambda: True)
    try:
        assert (await monitor.sample())["status"] == "training"
    finally:
        set_gpu_reservation(None)


async def test_spilled_memory_is_fine_while_the_gpu_has_room(rig):
    """Measured: 1.5 GB out with 5 GB free ran at full speed."""
    monitor = rig.build()
    rig.vlm.in_flight, rig.spilled, rig.free = 1, 1.5, 5.0
    for _ in range(4):
        assert (await monitor.sample())["squeezed"] is False
    assert rig.comfy.freed == 0


async def test_one_sample_is_not_enough_to_call_it_squeezed(rig):
    monitor = rig.build()
    rig.free, rig.spilled, rig.vlm.in_flight = 1.0, 3.7, 1
    assert (await monitor.sample())["squeezed"] is False
    assert (await monitor.sample())["squeezed"] is True


async def test_a_squeezed_model_gets_comfyuis_memory(rig):
    monitor = rig.build()
    sample = await _squeeze(rig, monitor)
    assert sample["status"] == "squeezed"
    assert rig.comfy.freed == 1
    await _squeeze(rig, monitor)
    assert rig.comfy.freed == 1, "asked again too soon"
    rig.now += gm.UNLOAD_COOLDOWN_S
    await _squeeze(rig, monitor)
    assert rig.comfy.freed == 2
    await monitor.aclose()


@pytest.mark.parametrize("why", ["idle model", "off", "render", "nothing held"])
async def test_comfyui_keeps_its_models(rig, why):
    monitor = rig.build(auto_unload=why != "off")
    if why == "render":
        rig.comfy.queue = 1
    if why == "nothing held":
        rig.comfy_gb = 0.3
    await _squeeze(rig, monitor, requests=0 if why == "idle model" else 1)
    assert rig.comfy.freed == 0


async def test_an_absent_comfyui_is_not_asked_every_time(rig):
    monitor = rig.build()
    rig.comfy.queue = None
    sample = await monitor.sample()
    assert sample["comfy"]["reachable"] is False and not sample["comfy"]["busy"]
    await monitor.sample()
    assert rig.comfy.asked == 1
    rig.now += gm.COMFY_RETRY_S
    await monitor.sample()
    assert rig.comfy.asked == 2


async def test_the_loop_rests_while_nobody_looks(rig, monkeypatch):
    monkeypatch.setattr(gm, "INTERVAL_S", 0.01)
    monitor = rig.build(watched=lambda: False)
    monitor.start()
    try:
        await asyncio.sleep(0.1)
        assert rig.sent == []
        rig.vlm.in_flight = 1
        for _ in range(500):
            if rig.sent:
                break
            await asyncio.sleep(0.01)
        assert rig.sent
    finally:
        await monitor.aclose()


async def test_unload_says_why_it_was_refused(rig):
    monitor = rig.build()
    rig.comfy.queue = 2
    with pytest.raises(UnloadRefused, match="comfy_busy"):
        await monitor.unload_comfy()
    rig.comfy.queue = None
    with pytest.raises(UnloadRefused, match="comfy_unreachable"):
        await monitor.unload_comfy()


# ---- API -------------------------------------------------------------------------


def test_api(rig):
    app = FastAPI()
    app.include_router(gpu_api.router)
    monitor = rig.build()
    asyncio.run(monitor.sample())
    with TestClient(app) as client:
        assert client.get("/api/gpu").status_code == 503
        gpu_api.set_gpu_monitor(monitor)
        try:
            body = client.get("/api/gpu").json()
            assert body["sample"]["gpu"]["total_gb"] == 32.0
            assert len(body["history"]) == 1
            assert client.post("/api/gpu/unload-comfy").json() == {"status": "unloaded"}
            rig.comfy.queue = 1
            refused = client.post("/api/gpu/unload-comfy")
            assert refused.status_code == 409
            assert refused.json()["detail"]["code"] == "comfy_busy"
        finally:
            gpu_api.set_gpu_monitor(None)


async def test_comfyui_reports_only_a_count(tmp_path):
    import httpx

    from metascan.core.comfy_client import ComfyClient

    comfy = ComfyClient(
        base_url="http://comfy.test", output_root=tmp_path, db=None, scanner=None
    )
    await comfy._http.aclose()
    asked = []

    def answer(request):
        asked.append(request.url.path)
        if len(asked) > 1:
            return httpx.Response(500)
        return httpx.Response(200, json={"exec_info": {"queue_remaining": 3}})

    comfy._http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    try:
        assert await comfy.queue_remaining() == 3
        assert await comfy.queue_remaining() is None
        assert asked == ["/prompt", "/prompt"]
    finally:
        await comfy._http.aclose()
