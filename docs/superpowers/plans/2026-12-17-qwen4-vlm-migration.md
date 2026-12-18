# Qwen4 VLM Migration Plan

> **Status (2026-12-18):** Tasks 1, 2 and 3–8 are done. The spike ([results](../specs/2026-12-qwen4-spike-results.md)) dropped the expert-offload profiles and the 12/16 GB tiers: offloaded Qwen4 ran 3–4x slower than `qwen3vl-8b`. Task 3 shipped as `extra_files` plus a RAM gate, not `offload_profiles`. Both quants were added: Q4 from 30 GB of VRAM, Q3 from 22 GB. Task 9 was partly done: metascan's `VlmClient` served Qwen4 and tagged synthetic images end to end. The upgrade path and the UI were covered by tests, not by a run in the app.

> **For agentic workers:** Use superpowers:subagent-driven-development or superpowers:executing-plans to carry this plan out task by task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move metascan's tagging and general VLM role to the Qwen4 family, using abliterated GGUFs, wherever Qwen4 can serve the hardware. Leave Qwen3-VL in place where it can't.

**Decision rule (from the owner):** If Qwen4 quants cover 8, 12, 16, 24 and 32 GB of VRAM, metascan goes Qwen4-only. If not, the smaller Qwen3 models stay as options in Config → Models.

**Status of research (2026-12-17) and the resulting decision:** Qwen4 does **not** cover the full range. The smaller Qwen3 models stay. The details are below.

---

## 1. What exists today (December 2026)

### Qwen4 open weights

- **One open-weight model: Qwen4-35B-A3B.** It was released around 4 Dec 2026 under Apache-2.0. It is a mixture-of-experts model with 35B parameters in total and about 3B active per token. It takes text, images and video natively.
- It also has a large **per-layer n-gram embedding table** (PLE, the tensor `per_layer_token_embd`). In 4-bit quants the table is about 11.5 GB. It can stay in system RAM or on disk (mmap, lazy load) instead of on the GPU.
- Qwen4-Max is API-only.
- Smaller Qwen4 models (4B / 8B / 27B, "Flash") are announced but have **no release date**.

### Abliterated GGUFs

Each of these was checked on its Hugging Face page. All are Apache-2.0 and all are abliterated from Qwen/Qwen4-35B-A3B.

| Repo | Files | Vision projector (mmproj) | Notes |
|---|---|---|---|
| `Qwara/Qwen4-35B-A3B-Unsloth-abliterated-GGUF` | Unsloth UD quants split in two: shard 1 holds the model (IQ1_S 9.75 GB, IQ3_XXS 17.2, IQ3_S 18.3, Q3_K_XL 19.4, Q4_K_M 23.7 GB). Shard 2 is the PLE table (IQ4_NL, 11.52 GB, the same for every quant). Also an MTP sidecar (2.0 GB) | `mmproj-F16.gguf` (899 MB, Unsloth's, untouched) | The table is a separate file, so one copy of it serves every quant. The README says the files were checked structurally and numerically only, with no behavioral eval |
| `satellitedown/Qwen4-35B-A3B-Abliterated-GGUF` | One file per quant, table included: IQ4_XS 31 GB, Q4_K_M 36.1, Q6_K 51.3, Q8_0 60 GB | `mmproj-Qwen4-35B-A3B-BF16.gguf` (903 MB, official, untouched) | Needs llama.cpp b12973+. The author claims about 19–22 GiB of RAM/VRAM, with the table lazily on SSD |
| `orcarouter/Qwen4-35B-A3B-abliterated-GGUF` | Mix-31G (30.9 GB) and Mix-33G (33.1 GB) | **None: text only** | Gated repo. Measured on the GPU: 20.4 GB / 22.5 GB at 32k context with the table on disk. **Not usable for tagging** |

No page reports a tested **vision** run with an abliterated Qwen4.

### llama.cpp

- Qwen4 (`qwen4exp`) support first shipped in **b12969** (3 Dec 2026).
- **v1.2.0** (16 Dec, latest) adds Qwen4 fixes. It also lowers mtmd's default maximum image size (#33377), which matters for tagging at a 1024 px edge.
- Flags the model pages use:
  - `--load-mode mmap --lazy-mode on`
  - `-ot per_layer_token_embd=CPU`
  - `--n-cpu-moe N` (keeps N layers' experts on the CPU)
  - `--reasoning-budget 0` / reasoning off
  - `--spec-type draft-mtp`
- **None of these flags has been checked against `llama-server --help` of the build we will pin.** The release notes do not say whether LoRA conversion (`convert_lora_to_gguf.py`) supports `qwen4exp`.

### How Qwen4 maps to the VRAM tiers

GPU-resident figures are the model shard plus mmproj plus KV cache. They are estimates from file sizes and need to be measured in Task 1.

| VRAM | Qwen4 option | Verdict |
|---|---|---|
| 32 GB | UD-Q4_K_M fully on the GPU (about 23.7 + 0.9 GB + KV), table in RAM or on disk, 8 slots | ✅ Fits |
| 24 GB | UD-Q3_K_XL / IQ3_S on the GPU (about 19 GB), or Q4_K_M with a few `--n-cpu-moe` layers | ✅ Fits (measure Q3 against Q4 plus offload) |
| 16 GB | Q3/Q4 with `--n-cpu-moe ≈ 20–25`. Needs **≥ 32 GB system RAM** | ⚠️ Works only by offloading experts. CPU-bound, few slots, vision untested |
| 12 GB | `--n-cpu-moe ≈ 29`, ≥ 32 GB RAM | ⚠️ Same as 16 GB, slower |
| 8 GB | `--n-cpu-moe 32–36`, IQ3_XXS and ≥ 16–32 GB RAM, or IQ1_S | ❌ Not a fit for batch tagging. IQ1_S quality is too low, and offload rates (53–95 tok/s reported for single-stream text) are not image tagging throughput |

**Conclusion:** No quant gives full-GPU Qwen4 below about 20 GB. Below 24 GB, Qwen4 is possible only by offloading experts to the CPU, and that depends on system RAM, which metascan does not gate on today. So the decision rule's "else" branch applies:

- **Qwen4 replaces the two large models.** `qwen3vl-30b-a3b` and `qwen38-27b` are retired. Qwen4 becomes the recommended tagging/general model at ≥ 24 GB.
- **`qwen3vl-2b`, `qwen3vl-4b` and `qwen3vl-8b` stay** as selectable options in Config → Models. They remain the recommendations below 24 GB.
- **Qwen4 with offload is offered at 12 and 16 GB as an opt-in** (only when system RAM is ≥ 32 GB), and only if the measurements in Task 1 show it beats `qwen3vl-8b` on tag quality at acceptable throughput. If they don't, the 12/16 GB tiers keep Qwen3 only.

### The writer role does not migrate

The **writer** role (T2I/I2V prompt writing) stays on `qwen3vl-8b`, whatever Qwen4 does:

1. **No Qwen4 model in the writer's size range.** The writer needs to be small and fast, and to sit beside the general model in VRAM (`vlm_roles` co-residency).
2. **Writer-LoRA training is built on Qwen3-VL-8B:**
   - `writer_adapters.ADAPTER_BASE_MODEL`
   - `hf_train_repo`
   - `Qwen3VLForConditionalGeneration` in `writer_train_backend.py:346`
   - `LORA_TARGETS` and the `language_model.` tensor remap in `writer_train_worker.py`
   - the `≥ 32 GB` training gate

   Moving the writer would orphan every trained adapter (`base_model` mismatch, `vlm_roles.py:583`), and would mean porting the trainer, the converter and the T2I baseline (`ConfigTrainingTab.vue BASELINE_MODEL`) to a 35B MoE. That is out of reach on the 32 GB training gate.
3. **Qwen4 stays out of the writer role.** The new entries get `writer_allowed=False`, like `qwen38-27b`. A writer migration is recorded in `docs/future_ideas.md` for when a small dense Qwen4 ships.

---

## 2. Global constraints

- `make quality test` must pass after every task, and `cd frontend && npm run build` after any frontend task.
- **Private data:** every spike and benchmark uses **synthetic images** (generated fixtures, invented prompts, temp DBs), never the owner's library (CLAUDE.md "Private Data"). Throughput and quality comparisons run on a generated image set made for the purpose.
- Reasoning must be off for every Qwen4 entry. GBNF grammars are ignored while thinking is on (llama.cpp#20345), and every tagging call is grammar-constrained.
- Ids are checked with `mid in REGISTRY`, never by prefix.
- **Do not construct `DatabaseManager` outside a test.**

---

## 3. Tasks

### Task 1: Spike and abort gate (host GPU, no repo changes)

Steps:

- [ ] Build or download the target llama.cpp release (v1.2.0 or newer). Record `llama-server --help` and confirm the exact spelling of each flag:
  - `--load-mode`, `--lazy-mode`
  - `-ot` / `--override-tensor`
  - `--n-cpu-moe`
  - `--reasoning` / `--reasoning-budget`
  - `--spec-type draft-mtp`
- [ ] Confirm Qwen4's tensor name: `per_layer_token_embd` (some sources say `ple_ngram_embd`).
- [ ] Download the Qwara **UD-Q4_K_M** and **UD-Q3_K_XL** shards, the shared PLE shard and `mmproj-F16.gguf`. Also download satellitedown **IQ4_XS** as an alternative with the table built into a single file.
- [ ] **Vision works:** run one grammar-constrained tagging request (the `vlm_prompts.TAGGING_GRAMMAR` prompt) on 10 synthetic images. Check for valid JSON and sensible tags, with reasoning off.
- [ ] **Measure.** For each of the following, record VRAM, RSS, load time and **img/s** at 4 and 8 slots, with the table at `-ot ...=CPU` (and on disk with lazy mode on):
  - 32 GB card: Q4_K_M fully on the GPU
  - 24 GB (simulated with `CUDA_VISIBLE_DEVICES` and a VRAM cap, or by measuring peak): Q3_K_XL against Q4_K_M with `--n-cpu-moe`
  - 16 and 12 GB: `--n-cpu-moe` profiles

  Use as baselines `qwen38-27b` (0.95 img/s at 8 slots, 5090), `qwen3vl-30b-a3b` (2.10) and `qwen3vl-8b`.
- [ ] **Tag quality:** on 50 synthetic images, compare Qwen4 Q4 / Q3 against `qwen38-27b` and `qwen3vl-8b`, judged side by side by the owner.
- [ ] **Regression check on the new pin:**
  - `qwen3vl-8b` with a `--lora` adapter still loads and serves (a synthetic adapter from the test fixtures).
  - `convert_lora_to_gguf.py` from the new release still converts a Qwen3-VL adapter.
  - `qwen3vl-2b/4b/8b` tag correctly.
- [ ] **Abort gate:** stop and report if any of these hold:
  - Vision fails or the grammar is ignored.
  - Qwen4 Q4 tag quality is not at least that of `qwen38-27b`.
  - The pin bump breaks LoRA serving or conversion.

  Write the results to `docs/superpowers/specs/2026-12-qwen4-spike-results.md`, with the chosen quants, flags, `--n-cpu-moe` values per tier, slots and measured VRAM.

### Task 2: llama.cpp pin bump and binary refresh

**Files:**
- `metascan/utils/llama_server.py` (`LLAMA_CPP_RELEASE`, asset picker; check whether the Windows CUDA asset is still cu12.4)
- `setup_models.py` (`_ensure_target`)
- `backend/services/writer_training_assets.py` (`release_mismatch`)
- `scripts/build_llama_server.sh`
- `docs/build-llama-server.md`

Steps:

- [ ] Bump the pin to the release Task 1 validated.
- [ ] **Adapters load at full scale on the new build (found in the spike, b13418).**
  - **The problem:** `--lora-init-without-apply` is still accepted, but adapters start at scale 1.0 (`GET /lora-adapters` reports 1.0). A request with **no** `lora` field then runs with every adapter applied. Metascan's `generate_*` calls omit `lora` for "no adapter" (`vlm_client.py:1250` only sets it for an adapter), so tagging and base-writer requests on a client that carries adapters would silently use them.
  - **What doesn't work:** `--lora-scaled <file>:0` fails on Windows, because the drive letter's colon breaks the `FNAME:SCALE` parsing.
  - **The fix, tested on b13418 with a strong synthetic adapter:** right after `/health` turns 200, `VlmClient` sends `POST /lora-adapters` with `[{"id": i, "scale": 0.0}, ...]` for every loaded adapter, and treats the client as ready only after that returns 200. After it, a request with no field is clean, `scale 1` per request still applies the adapter, and the next request with no field is clean again. Belt and braces: also send an explicit all-zero `lora` list on requests that want no adapter.
  - **Test:** a fake-server test asserting the POST happens before the client reports ready.
  - **Status:** b10456 behaves the same way, so this was a live bug. It has been fixed on the current pin (`VlmClient._zero_lora_scales` / `_lora_field`, see `.claude/rules/vlm-llama.md`). For this task, only check the fix still holds on the new pin: the fake-server tests cover the protocol, and a quick run with a synthetic adapter on the real binary covers the binary.
- [ ] **Add a version marker** (`data/bin/.metascan-release`) next to the downloaded binary. An existing install with an older marker, or none, gets the binary re-downloaded (today `_ensure_target` skips any file already on disk, so existing users would stay on b10456 forever). Show "llama-server update available" on the Models tab row until it is refreshed.
- [ ] Warn when a `data/bin/local` override reports an older build than the pin. That override takes precedence over the bundled binary.
- [ ] The converter's `release_mismatch` flag will now light up for existing users. Check that its message and the re-download path are clear.
- [ ] Tests: marker read and write, a stale binary triggering a download, the local-override warning.

### Task 3: Registry fields for multi-file models and offload

**Files:**
- `metascan/core/vlm_models.py`
- `metascan/core/vlm_client.py:416-457` (`_build_command`)
- `setup_models.py:53-109`
- `backend/api/models.py` (rows, delete)

Steps:

- [ ] Add `extra_files: tuple[str, ...]` (repo paths) for the split PLE shard. Download all of them, delete all of them, count them in the row size, and treat the model as installed only when every file is present.
- [ ] Share one PLE shard between quant entries of the same repo. Delete it only when no remaining installed entry uses it.
- [ ] Add `offload_profiles: tuple[OffloadProfile, ...]`. Each profile holds `min_vram_gb`, `min_ram_gb`, `n_cpu_moe`, `parallel_slots`, `ctx_size` and `approx_vram_gb`. `serving_spec(spec, vram, ram)` picks the largest profile that fits; the existing `large_vram_slots` logic folds into it. `_build_command` emits `--n-cpu-moe N` when the profile's value is above 0. Static flags (`-ot per_layer_token_embd=CPU`, `--load-mode mmap --lazy-mode on`, reasoning off, KV-cache type) go in `extra_args`.
- [ ] Callers of `serving_spec` must pass RAM: `vlm_client.py:373`, `background/tagging.py:372`, `vlm_roles.py:381` (co-residency now uses the profile's `approx_vram_gb`).
- [ ] Check that `--n-gpu-layers 99` combines correctly with `--n-cpu-moe` and `-ot`. If not, make `-ngl` a spec field.
- [ ] Tests: argv per profile, profile selection by VRAM and RAM, multi-file download and delete, a shared shard surviving the delete of one entry.

### Task 4: Qwen4 registry entries

**Files:** `metascan/core/vlm_models.py`

Steps:

- [ ] Add the entries the spike chose. The likely pair:
  - `qwen4-35b-a3b-q4`: Qwara UD-Q4_K_M, PLE shard and mmproj. Profiles at ≥ 30 GB (all on the GPU, 8 slots) and at 24 GB (a few `--n-cpu-moe` layers, 4 slots). The 12/16 GB offload profiles are included only if Task 1 passed them.
  - `qwen4-35b-a3b-q3`: UD-Q3_K_XL, the 24 GB tier fully on the GPU.

  Both entries have `writer_allowed=False`, display names "Qwen4 35B-A3B (Abliterated, MoE, Q4)" / "(… Q3)", reasoning off in `extra_args`, `cuda_gate_vram_gb` from the lowest profile and `min_ram_gb` from that profile.
- [ ] mmproj stored locally as `mmproj-qwen4-35b-a3b-F16.gguf`. It is shared by both entries (same rule as the PLE shard).
- [ ] Check whether the v1.2.0 mtmd image-size change (#33377) caps images below `models.tag_image_max_edge` (1024). If it does, pass the image-size flag in `extra_args`.
- [ ] Update `tests/test_vlm_models.py` (exact key set) and `tests/test_models_vlm_rows.py`.

### Task 5: Gates and recommendations (RAM-aware)

**Files:** `metascan/core/hardware.py:337-377`, `tests/test_hardware_vlm_gates.py`

Steps:

- [ ] Gate each Qwen4 entry on VRAM **and system RAM**: available when any profile fits. The reason text names what is missing, for example "Requires 24 GB VRAM, or 12 GB VRAM with 32 GB RAM."
- [ ] New recommendations:
  - **Workstation ≥ 30 GB:** `qwen4-35b-a3b-q4`.
  - **Workstation 22–30 GB:** whichever of q4 or q3 Task 1 measured better.
  - **Workstation 12–22 GB:** `qwen3vl-8b` (unchanged). The Qwen4 offload profiles are available but not recommended.
  - **Mainstream, entry, Apple, CPU:** unchanged (4B / 2B / 4B / none).
- [ ] Apple Silicon: offer Qwen4 only with ≥ 48 GB unified memory, if llama.cpp's Metal backend supports `qwen4exp` (checked in Task 1). Otherwise not offered.
- [ ] CPU-only: Qwen4 is never offered.
- [ ] Downstream: `scan_dispatch.py:28-59` falls back to "the largest installed model by `min_vram_gb`". Make that "largest **available on this host**", so a Qwen4 download on a 16 GB box without enough RAM is never picked.

### Task 6: Retire `qwen3vl-30b-a3b` and `qwen38-27b`

**Files:**
- `metascan/core/vlm_models.py`
- `backend/services/vlm_roles.py`
- `backend/config.py`
- `backend/api/models.py`
- `frontend/src/components/dialogs/ConfigModelsTab.vue`

Steps:

- [ ] Add `retired: bool` to `VlmModelSpec`. A retired entry:
  - stays in `REGISTRY` for one release, so historical ids still resolve (`brief_model`, `writer_model`, `vlm_model_id` are historical records and need no rewrite)
  - is never recommended, never auto-picked, and is hidden from the role pickers
  - shows a delete-only Models row reading "Retired, replaced by Qwen4 35B-A3B" with its disk size, so the owner can free about 17 + 19 GB
- [ ] Config: `models.general_vlm`, `models.writer_vlm` or a `preload_at_startup` entry naming a retired id resolves to its replacement (`REPLACED_BY = {"qwen38-27b": <qwen4 id>, "qwen3vl-30b-a3b": <qwen4 id>}`) when the replacement is installed and available. Otherwise it keeps serving the retired model until the owner downloads the replacement, so tagging never stops. The replacement is only written back when the owner saves. A banner on the Models tab offers "Download Qwen4 35B-A3B".
- [ ] `scripts/caption_classifier/classify.py:92` and `eval.py:200`: change the default `--model` to the Qwen4 id.
- [ ] `setup_models.py`: help text, plus a generic `--vlm` flag (keep `--qwen3vl` as an alias).
- [ ] Remove the retired entries in the following release, once the replacement logic has run for at least one release.

### Task 7: Frontend

- [ ] Models tab:
  - shows Qwen4 rows with RAM requirements and the active profile ("GPU + 16 CPU expert layers")
  - groups Qwen3 rows under "Smaller models (Qwen3-VL)"
  - shows retired rows as delete-only
  - shows the llama-server update row from Task 2
- [ ] Role pickers: the general picker lists Qwen4 and Qwen3; the writer picker is unchanged (`writer_allowed`).
- [ ] `npm run build`.

### Task 8: Docs and rules

- [ ] `.claude/rules/vlm-llama.md`:
  - the registry now has Qwen3-VL 2B/4B/8B plus Qwen4 35B-A3B (retired: 30B-A3B, 27B)
  - offload profiles
  - the multi-file PLE shard
  - reasoning off
  - the writer stays `qwen3vl-8b` and why
- [ ] `.claude/rules/hardware.md`: RAM-aware VLM gates.
- [ ] `docs/architecture.md` §Qwen VLM tagger, `docs/hardware-detection.md` gate table, `docs/build-llama-server.md` pin.
- [ ] Release note in README.
- [ ] `docs/future_ideas.md`:
  - a writer migration once a small dense Qwen4 (≤ 9B) ships with transformers support, covering the trainer port, adapter retraining and converter support
  - MTP speculative decoding for Qwen4 (`--spec-type draft-mtp`, the Qwara MTP sidecar)

### Task 9: End-to-end check (host)

- [ ] In an isolated worktree with its own `config.json` / `data/` and a synthetic library:
  - download Qwen4 from the Models tab
  - tag the synthetic images
  - chat
  - switch general between Qwen4 and `qwen3vl-8b`
  - confirm the writer stays `qwen3vl-8b` and serves a synthetic adapter
  - confirm co-residency or turn-taking between Qwen4 (general) and 8B (writer) on 32 GB
- [ ] Upgrade path: a config naming `qwen38-27b`, with its files present, keeps tagging until Qwen4 is downloaded, then moves over.

---

## 4. Open risks

- **Abliterated vision is untested upstream.** Task 1 is the abort gate.
- **Flag names.** `--load-mode` / `--lazy-mode` / the PLE tensor name differ across sources. Confirm them in the pinned build.
- **Unsloth quants are new** (no behavioral eval). The satellitedown IQ4_XS single file is the fallback.
- **Disk:** the Q4 entry is about 23.7 + 11.5 + 0.9 ≈ 36 GB, against 17–19 GB for the retired models.
- **Writer and general together on 24 GB:** Qwen4 (about 20+ GB) plus 8B (9.5) never fit side by side, so the two roles take turns (the existing `_make_room` path). T2I Random batches already hold the writer, so expect more swaps when tagging and writing overlap.
- **Windows CUDA asset:** check that the new release still ships a cu12.x Windows build compatible with the installer's runtime DLLs.

## Sources

- https://huggingface.co/Qwara/Qwen4-35B-A3B-Unsloth-abliterated-GGUF
- https://huggingface.co/satellitedown/Qwen4-35B-A3B-Abliterated-GGUF
- https://huggingface.co/orcarouter/Qwen4-35B-A3B-abliterated-GGUF
- https://github.com/ggml-org/llama.cpp/releases (b12969, v1.2.0)
- https://www.artificialignorance.net/run-qwen4-35b-a3b-8gb-12gb-16gb-gpu/
- https://www.layer3labs.io/guides/qwen-4-explained
