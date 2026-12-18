"""Sanity tests for the Qwen3-VL model registry."""

import pytest

from metascan.core.vlm_models import REGISTRY, VlmModelSpec, get_spec, resolve_repo


def test_all_entries_present():
    expected = {
        "qwen3vl-2b",
        "qwen3vl-4b",
        "qwen3vl-8b",
        "qwen3vl-30b-a3b",
        "qwen38-27b",
        "qwen4-35b-a3b-q4",
        "qwen4-35b-a3b-q3",
    }
    assert set(REGISTRY.keys()) == expected


def test_specs_are_well_formed():
    for mid, spec in REGISTRY.items():
        assert isinstance(spec, VlmModelSpec)
        assert spec.model_id == mid
        assert spec.hf_repo
        assert spec.gguf_filename.endswith(".gguf")
        assert spec.mmproj_filename.endswith(".gguf")
        assert spec.quant in {"Q4_K_M", "Q5_K_M", "UD-Q4_K_M", "UD-Q3_K_XL"}
        assert spec.min_vram_gb > 0
        assert spec.parallel_slots in (2, 4)


def test_min_vram_is_monotonic_within_qwen3vl_family():
    sizes = ["qwen3vl-2b", "qwen3vl-4b", "qwen3vl-8b", "qwen3vl-30b-a3b"]
    vrams = [REGISTRY[s].min_vram_gb for s in sizes]
    assert vrams == sorted(vrams)


def test_qwen38_entry_shape():
    spec = REGISTRY["qwen38-27b"]
    assert spec.hf_repo == "chimingw/Qwen3.8-27B-Uncensored-OrcaRouter-GGUF"
    assert spec.gguf_filename == "Qwen3.8-27B-Uncensored-OrcaRouter-Q4_K_M.gguf"
    # Repo path may carry a subdir; the local filename must be flat.
    assert spec.mmproj_repo_filename.startswith("AUX/")
    assert "/" not in spec.mmproj_filename
    assert spec.ctx_size == 65536
    # Reasoning must be disabled — grammar enforcement is inactive while
    # thinking is enabled (ggml-org/llama.cpp#20345). Pin the exact value:
    # reasoning-on silently disables grammar enforcement.
    assert spec.extra_args == ("--reasoning", "off")


def test_moe_kv_cache_quant_moved_to_extra_args():
    assert "--cache-type-k" in REGISTRY["qwen3vl-30b-a3b"].extra_args
    assert REGISTRY["qwen3vl-4b"].extra_args == ()


def test_get_spec_returns_spec():
    spec = get_spec("qwen3vl-4b")
    assert spec.model_id == "qwen3vl-4b"


def test_get_spec_raises_on_unknown():
    with pytest.raises(KeyError):
        get_spec("qwen3vl-bogus")


def test_resolve_repo_returns_default_when_no_override():
    assert resolve_repo("qwen3vl-2b") == REGISTRY["qwen3vl-2b"].hf_repo


def test_resolve_repo_returns_default_when_override_misses():
    assert (
        resolve_repo("qwen3vl-2b", {"qwen3vl-99b": "x"})
        == REGISTRY["qwen3vl-2b"].hf_repo
    )


def test_resolve_repo_applies_override_when_key_matches():
    assert (
        resolve_repo("qwen3vl-2b", {"qwen3vl-2b": "user/custom-repo"})
        == "user/custom-repo"
    )


def test_resolve_repo_raises_on_unknown_id_without_override():
    with pytest.raises(KeyError):
        resolve_repo("qwen3vl-bogus")


def test_qwen4_entries_shape(tmp_path):
    from metascan.core.vlm_models import QWEN4_IDS

    assert QWEN4_IDS == ("qwen4-35b-a3b-q4", "qwen4-35b-a3b-q3")
    for mid in QWEN4_IDS:
        spec = REGISTRY[mid]
        # Split GGUF: llama.cpp finds shard 2 beside shard 1 by name, so the
        # shard names must share the prefix.
        assert spec.gguf_filename.endswith("-00001-of-00002.gguf")
        assert spec.extra_files == (
            spec.gguf_filename.replace("-00001-of-", "-00002-of-"),
        )
        # Reasoning off (grammar enforcement), the PLE table resident in RAM.
        assert spec.extra_args == ("--reasoning", "off", "--lazy-mode", "off")
        # A base-only prompt writer: adapters run on qwen3vl-8b.
        assert spec.writer_allowed is True
        assert spec.min_ram_gb == 32.0
        assert spec.parallel_slots == 4
        assert spec.large_vram_slots is None
        assert "/" not in spec.mmproj_filename
        assert spec.local_files() == (
            spec.gguf_filename,
            *spec.extra_files,
            spec.mmproj_filename,
        )
        # Installed only with every file present.
        for name in spec.local_files()[:-1]:
            (tmp_path / name).write_bytes(b"x")
        assert spec.weights_present(tmp_path) is False
        (tmp_path / spec.mmproj_filename).write_bytes(b"x")
        assert spec.weights_present(tmp_path) is True
    # Each quant has its own mmproj name, so deleting one keeps the other's.
    assert len({REGISTRY[m].mmproj_filename for m in QWEN4_IDS}) == 2


def test_retired_models_name_their_qwen4_replacements():
    from metascan.core.vlm_models import QWEN4_IDS, is_retired

    retired = {mid for mid, spec in REGISTRY.items() if spec.retired}
    assert retired == {"qwen3vl-30b-a3b", "qwen38-27b"}
    for mid in retired:
        assert REGISTRY[mid].replaced_by == QWEN4_IDS
        assert is_retired(mid)
    assert not is_retired("qwen3vl-8b")
    assert not is_retired("not-a-model")


def test_replacement_for_takes_the_first_usable_replacement():
    from metascan.core.vlm_models import replacement_for

    assert replacement_for("qwen38-27b", lambda m: True) == "qwen4-35b-a3b-q4"
    assert (
        replacement_for("qwen38-27b", lambda m: m == "qwen4-35b-a3b-q3")
        == "qwen4-35b-a3b-q3"
    )
    # No usable replacement: the retired model keeps serving.
    assert replacement_for("qwen3vl-30b-a3b", lambda m: False) == "qwen3vl-30b-a3b"
    # Not retired, unknown, None: unchanged.
    assert replacement_for("qwen3vl-8b", lambda m: True) == "qwen3vl-8b"
    assert replacement_for("nope", lambda m: True) == "nope"
    assert replacement_for(None, lambda m: True) is None
