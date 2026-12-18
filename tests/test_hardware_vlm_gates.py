"""Gate tests for Qwen3-VL VLM tagging across all hardware tiers.

Each test constructs a HardwareReport directly and calls feature_gates()
so no real hardware probes or detect_hardware() caching are involved.
"""

from metascan.core.hardware import (
    CudaInfo,
    HardwareReport,
    feature_gates,
)


def _report(*, cuda_gb=None, mps=False, ram_gb=16.0, machine="x86_64", os_="Linux"):
    cuda = CudaInfo(name="test", vram_gb=cuda_gb, capability="8.6") if cuda_gb else None
    return HardwareReport(
        os=os_,
        machine=machine,
        python="3.11",
        cpu_count=8,
        ram_gb=ram_gb,
        cuda=cuda,
        mps=mps,
    )


def test_cpu_only_recommends_clip_offers_2b_4b():
    g = feature_gates(_report(ram_gb=32.0))
    assert g["qwen3vl-2b"].available is True
    assert g["qwen3vl-2b"].recommended is False
    assert g["qwen3vl-4b"].available is True  # ram_gb >= 16
    assert g["qwen3vl-4b"].recommended is False
    assert g["qwen3vl-8b"].available is False
    assert g["qwen3vl-30b-a3b"].available is False
    assert g["qwen38-27b"].available is False
    assert g["qwen38-27b"].reason == "Requires GPU acceleration."
    assert g["qwen4-35b-a3b-q4"].available is False


def test_cpu_only_low_ram_only_2b():
    g = feature_gates(_report(ram_gb=8.0))
    assert g["qwen3vl-2b"].available is True
    assert g["qwen3vl-4b"].available is False


def test_cuda_entry_recommends_2b():
    g = feature_gates(_report(cuda_gb=4.0))
    assert g["qwen3vl-2b"].recommended is True
    assert g["qwen3vl-4b"].available is False
    assert g["qwen3vl-8b"].available is False
    assert g["qwen3vl-30b-a3b"].available is False


def test_cuda_mainstream_low_band_recommends_4b():
    g = feature_gates(_report(cuda_gb=8.0))
    assert g["qwen3vl-4b"].recommended is True
    assert g["qwen3vl-8b"].available is False  # below 10 GB sub-band


def test_cuda_mainstream_high_band_offers_8b():
    g = feature_gates(_report(cuda_gb=11.0))
    assert g["qwen3vl-4b"].recommended is True
    assert g["qwen3vl-8b"].available is True
    assert g["qwen3vl-8b"].recommended is False
    assert g["qwen3vl-30b-a3b"].available is False


def test_cuda_workstation_recommends_8b():
    g = feature_gates(_report(cuda_gb=16.0))
    assert g["qwen3vl-8b"].recommended is True
    assert g["qwen3vl-30b-a3b"].available is False  # below 24 GB
    assert g["qwen38-27b"].available is False


def test_cuda_workstation_24gb_recommends_qwen4_q3():
    g = feature_gates(_report(cuda_gb=24.0, ram_gb=64.0))
    assert g["qwen4-35b-a3b-q3"].available is True
    assert g["qwen4-35b-a3b-q3"].recommended is True
    # Q4 needs 30 GB.
    assert g["qwen4-35b-a3b-q4"].available is False
    assert "30 GB" in g["qwen4-35b-a3b-q4"].reason
    # Retired models stay available (still served) but never recommended.
    assert g["qwen38-27b"].available is True
    assert g["qwen38-27b"].recommended is False
    assert g["qwen3vl-30b-a3b"].available is True
    assert g["qwen3vl-30b-a3b"].recommended is False
    assert g["qwen3vl-8b"].recommended is False


def test_cuda_workstation_32gb_recommends_qwen4_q4():
    # A 32 GB card reports 31.8 GiB; a 32 GB machine a little under 32.
    g = feature_gates(_report(cuda_gb=31.8, ram_gb=31.3))
    assert g["qwen4-35b-a3b-q4"].recommended is True
    assert g["qwen4-35b-a3b-q3"].available is True
    assert g["qwen4-35b-a3b-q3"].recommended is False


def test_qwen4_needs_32gb_of_ram():
    g = feature_gates(_report(cuda_gb=31.8, ram_gb=16.0))
    for mid in ("qwen4-35b-a3b-q4", "qwen4-35b-a3b-q3"):
        assert g[mid].available is False
        assert g[mid].reason == "Requires 32 GB of system RAM; detected 16 GB."
    # The pick falls back to the 8B.
    assert g["qwen3vl-8b"].recommended is True


def test_qwen4_ram_unknown_does_not_hide_it():
    g = feature_gates(_report(cuda_gb=24.0, ram_gb=None))
    assert g["qwen4-35b-a3b-q3"].available is True


def test_qwen4_is_not_offered_on_apple_or_cpu():
    apple = feature_gates(
        _report(mps=True, ram_gb=128.0, machine="arm64", os_="Darwin")
    )
    cpu = feature_gates(_report(ram_gb=128.0))
    for g in (apple, cpu):
        for mid in ("qwen4-35b-a3b-q4", "qwen4-35b-a3b-q3"):
            assert g[mid].available is False
            assert g[mid].recommended is False
            assert g[mid].reason == "Requires an NVIDIA GPU."


def test_cuda_workstation_20gb_band_qwen38_unavailable_recommends_8b():
    g = feature_gates(_report(cuda_gb=20.0))
    assert g["qwen38-27b"].available is False  # below its 22 GB floor
    assert "22 GB" in g["qwen38-27b"].reason
    assert g["qwen3vl-8b"].recommended is True
    assert g["qwen3vl-30b-a3b"].available is False  # below its 24 GB floor


def test_cuda_workstation_16gb_recommends_8b_qwen38_unavailable():
    g = feature_gates(_report(cuda_gb=16.0))
    assert g["qwen3vl-8b"].recommended is True
    assert g["qwen38-27b"].available is False
    assert "22 GB" in g["qwen38-27b"].reason


def test_apple_silicon_recommends_4b_offers_all():
    g = feature_gates(_report(mps=True, machine="arm64", os_="Darwin", ram_gb=64.0))
    assert g["qwen3vl-2b"].available is True
    assert g["qwen3vl-4b"].available is True
    assert g["qwen3vl-4b"].recommended is True
    assert g["qwen3vl-8b"].available is True
    assert g["qwen3vl-30b-a3b"].available is True
    assert g["qwen38-27b"].available is True
    assert g["qwen38-27b"].recommended is False


def test_llama_server_gate_present():
    g = feature_gates(_report(cuda_gb=16.0))
    assert "llama-server" in g
