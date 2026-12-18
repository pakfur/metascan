# Qwen4 spike results (2026-12-18)

Task 1 of `docs/superpowers/plans/2026-12-17-qwen4-vlm-migration.md`. **The abort gate passes**: Qwen4-35B-A3B tags correctly with metascan's grammar, reasoning off, on llama.cpp b13418.

## Setup

- Host: RTX 5090 32 GB (WDDM, the desktop uses about 1.7 GB), 127 GB RAM.
- llama.cpp b13418, win-cuda-12.4 build.
- Weights: `Qwara/Qwen4-35B-A3B-Unsloth-abliterated-GGUF`, UD-Q4_K_M and UD-Q3_K_XL shard 1, the shared PLE shard 2, and `mmproj-F16.gguf`. All sha256-verified.
- The test copies sit on a USB hard disk (D:), which matters for the PLE table (next section).
- Prompt: the same tagging prompt and GBNF grammar as metascan, temp 0.2, `max_tokens` 512.
- Images: 50 synthetic 1024 px images with known contents (recall and sign reading), and 100 of the owner's photos, which the owner cleared for testing (no ground truth; review page only).
- VRAM is the peak above the desktop's baseline. On a card of a given size, add the desktop's share.

## Model facts, confirmed

- Architecture `qwen4exp`: 41 blocks, 256 experts with 8 used per token, embedding 2048.
- The PLE table is the tensor **`per_layer_token_embd.weight`**, alone in shard 2 (11.5 GB, `[128, 160003584]`).
- Expert weights are 20.7 GB of the 23.7 GB Q4 shard, about 0.5 GB per layer.
- Flags in b13418: `--n-cpu-moe`, `--reasoning on|off|auto`, `-lm/--load-mode`, `-lzm/--lazy-mode on|auto|off` (auto = lazy for tensors over 4 GiB, which means the PLE table), `--spec-type draft-mtp`, `--image-max-tokens`.
- **`--fit` defaults to on in b13418.** It adjusts unset arguments to fit device memory. The spike ran with `--fit off` so its measurements stay fixed. Metascan's own command leaves it on: in the end-to-end run below, llama-server logged no fit adjustment (`--n-gpu-layers 99` and `--ctx-size` are set explicitly), and throughput matched the spike.
- Image tokens are capped at 2116 by default. A 1024 px image uses about 1024 tokens, so `models.tag_image_max_edge` (1024 at most) needs no extra flag.
- Reasoning off works: `reasoning_content` was empty on every request.

## The PLE table must not be read lazily from a slow disk

| Q4, 8 slots | load | img/s | single-request decode |
|---|---|---|---|
| `--lazy-mode auto` (table read on demand from the USB HDD) | 313 s | 0.44 | 7.8 tok/s |
| `--lazy-mode off` (table resident in RAM) | 143 s cold, 10 s warm | 1.59 | 190 tok/s |

Lazy mode reads table rows for every token, so a hard disk's random seeks dominate. Metascan keeps its models in `data/models/vlm`, normally an SSD. **Lazy mode from an NVMe SSD was not measured.** Until it is, use `--lazy-mode off` and gate on RAM: the table costs 11.5 GB resident, and the server's peak RSS was 27–32 GB, which includes the mmapped shard.

## Throughput and VRAM, synthetic set (all with `--lazy-mode off`)

| run | slots | ctx | peak VRAM GB | img/s | valid JSON | recall | signs |
|---|---|---|---|---|---|---|---|
| Q4, all on GPU | 8 | 64k | 25.8 | 1.59 | 50/50 | 0.955 | 18/18 |
| Q4, all on GPU | 4 | 32k | 24.7 | 1.56 | 50/50 | 0.965 | 18/18 |
| Q3, all on GPU | 8 | 64k | 21.8 | 1.49 | 50/50 | 0.956 | 18/18 |
| Q3, all on GPU | 4 | 32k | 20.8 | 1.62 | 50/50 | 0.958 | 18/18 |
| Q4 `--n-cpu-moe 8` | 4 | 32k | 21.3 | 0.88 | 50/50 | 0.956 | 18/18 |
| Q4 `--n-cpu-moe 22` | 4 | 32k | 14.8 | 0.56 | 50/50 | 0.961 | 18/18 |
| Q3 `--n-cpu-moe 18` | 4 | 32k | 14.3 | 0.65 | 50/50 | 0.956 | 18/18 |
| Q4 `--n-cpu-moe 30` | 4 | 32k | 11.1 | 0.46 | 50/50 | 0.955 | 18/18 |
| Q3 `--n-cpu-moe 28` | 4 | 32k | 10.5 | 0.50 | 49/50 | 0.915 | 17/18 |

Baselines on the same build and set: qwen3vl-8b 2.41 img/s (4 slots, 11.9 GB), qwen3vl-30b-a3b 2.27 (8 slots, 23.2 GB), qwen38-27b 1.02 (8 slots, 26.4 GB).

- **8 slots buy nothing over 4.** A single request decodes at 190 tok/s, but 8 concurrent requests get about 20–25 tok/s each. Per-token work on the CPU (probably the PLE lookup) caps the total. Use 4 slots and no `large_vram_slots`.
- **Q3 on the GPU beats Q4 with offload at 24 GB**: 1.62 against 0.88 img/s, with 20.8 GB against 21.3 GB of VRAM.
- **Offloading experts is not worth shipping.** The profiles that would fit 16 GB (about 14.3 GB plus the desktop is already 16 GB, so it needs a few more layers) run at about 0.6 img/s, and 12 GB at about 0.45. On those cards qwen3vl-8b runs at 2.4 img/s. At 28 offloaded layers Q3's quality also starts to slip.

## Real photos (100, `--lazy-mode off`, 8 slots)

| model | VRAM GB | img/s | valid JSON | tags/img |
|---|---|---|---|---|
| qwen3vl-8b | 11.9 | 2.20 | 98/100 | 22.5 |
| qwen3vl-30b-a3b | 23.2 | 1.85 | 92/100 | 25.6 |
| qwen38-27b | 26.4 | 1.10 | 100/100 | 21.7 |
| **qwen4 Q4** | 25.8 | 1.33 | **100/100** | 23.5 |
| **qwen4 Q3** | 21.8 | 1.58 | 99/100 | 22.4 |

- **No repetition loops.** 30B-A3B loops on 8 % of these photos. Q3's one invalid answer was 154 distinct tags that ran into `max_tokens`, because the grammar does not cap the count. Capping the tag count in `TAGGING_GRAMMAR` (for example 40) would end that case for every model.
- Tag overlap (Jaccard) between Q4 and Q3 is 0.46. Between any two different models it is 0.18–0.26, so Q3 behaves like Q4.
- Side-by-side review: `D:\qwen4-spike\results\review_real.html` (all five models; on this PC only, since it shows the owner's photos).

## Recommendation for Tasks 3–9

| VRAM | general model | serving |
|---|---|---|
| ≥ 30 GB | `qwen4-35b-a3b-q4` | all on GPU, 4 slots, ctx 32768, about 24.7 GB |
| 22–30 GB | `qwen4-35b-a3b-q3` | all on GPU, 4 slots, ctx 32768, about 20.8 GB |
| < 22 GB | unchanged: qwen3vl-8b / 4b / 2b | Qwen4 is not offered |

- Both entries: `--lazy-mode off`, `--reasoning off`, `writer_allowed=False`, and a RAM gate of 32 GB (11.5 GB table plus the process's working set).
- **Drop `offload_profiles` and the RAM-aware 12/16 GB tiers from the plan.** The measurements above show they are 3–4x slower than the qwen3vl model that fits those cards. That keeps Task 3 to `extra_files` (the shared PLE shard and mmproj) and a RAM gate.
- The writer stays qwen3vl-8b (training is tied to it).
- One entry might do instead of two: Q3 matches Q4 on speed and nearly on quality, and is 4.3 GB smaller on disk (31.8 GB against 36.1 GB). Shipping Q3 only, for all cards of 22 GB and up, is a simpler option that loses little. It's the owner's call after the review page.

## End-to-end check with metascan's client

`VlmClient` serving `qwen4-35b-a3b-q4` from a separate data folder, with the registry's real command line (`--parallel 4 --ctx-size 32768 --n-gpu-layers 99 --reasoning off --lazy-mode off`): ready in 10 s with the files cached, 20 of 20 synthetic images tagged through `generate_tags` (the grammar path), 23 tags per image, 1.47 img/s.

## Not checked

- Lazy mode with the table on an NVMe SSD. If it is near the in-RAM speed, it would remove the RAM gate.
- `--spec-type draft-mtp` (the MTP sidecar was not downloaded).
- LoRA on Qwen4 (not needed: the writer stays qwen3vl-8b).
- Apple Silicon / Metal support for `qwen4exp`.
- The satellitedown IQ4_XS single-file alternative (not needed: the Qwara quants passed).
