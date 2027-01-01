# Configuration

[← Back to README](../README.md)

Configuration is stored in `config.json` in the application directory.

```json
{
  "library_root": "/path/to/your/ai/images",
  "watch_directories": true,
  "thumbnail_size": [200, 200],
  "cache_size_mb": 500,
  "sort_order": "date_added",
  "theme": "light_blue_500.xml",
  "similarity": {
    "clip_model": "small",
    "device": "auto",
    "phash_threshold": 10,
    "clip_threshold": 0.7,
    "search_results_count": 100,
    "video_keyframes": 4,
    "compute_phash_during_scan": true
  },
  "ui": {
    "map_tile_url": "https://tiles.openfreemap.org/styles/liberty"
  },
  "models": {
    "preload_at_startup": ["clip-large"],
    "huggingface_token": "",
    "vlm_repos": {}
  },
  "comfy": {
    "base_url": "http://127.0.0.1:8188",
    "in_flight": 2,
    "unload_vlm_during_generation": true,
    "output_root": "data/storyboards",
    "request_timeout_s": 30.0
  }
}
```

## Top-Level Options

- **`library_root`** — the one folder the media library lives in, set in **Config → Directories** (Library Folder). Every image and video in it and in its subfolders is imported, and the [`t2i`](#t2i) and [`i2v`](#i2v) output roots are folders inside it, written relative to it. It must be an existing absolute folder. Saving it from the Configuration panel also writes `directories` as a one-entry list, so an older build still finds the library.
- **`directories`** — the legacy list of scan folders, read only while `library_root` is unset: a list of one folder counts as the library root; several keep being scanned as before, with no root for the output folders, until a root is saved (then only the root is scanned).
- **`watch_directories`** — enable always-on import of new and moved files in the scan directories (default on)
- **`thumbnail_size`** — thumbnail dimensions `[width, height]` in pixels
- **`cache_size_mb`** — maximum thumbnail cache size in megabytes
- **`sort_order`** — default sorting (`"date_added"`, `"file_name"`, `"date_modified"`)
- **`theme`** — selected UI theme

## `similarity`

- **`clip_model`** — CLIP model size (`"small"`, `"medium"`, `"large"`)
- **`device`** — compute device (`"auto"`, `"cpu"`, `"cuda"`, `"mps"`)
- **`clip_threshold`**, **`phash_threshold`**, **`search_results_count`** — legacy keys, not consumed by search: the search thresholds are per-session sliders in the filter panel's SEARCH section (text 0–0.45, Find Similar 0–1), results are unbounded, and the duplicate finder uses a fixed Hamming distance
- **`compute_phash_during_scan`** — compute perceptual hashes during scan

## `ui`

- **`map_tile_url`** — MapLibre GL style URL for the location metadata panel. Defaults to OpenFreeMap liberty if absent. Override to point at any compatible style URL, including a self-hosted tile server.

## `models`

Managed by the Models tab in the config dialog. Both fields are surfaced via the `/api/models/status` endpoint.

- **`preload_at_startup`** — model ids to preload on server start. The lifespan loop reads this; supplying `clip-<key>` triggers a CLIP weights load before the first request.
- **`huggingface_token`** — masked in the UI; injected as `HF_TOKEN` into subprocess env so embedding/inference workers can pull gated weights.
- **`vlm_repos`** — `{"<model_id>": "<hf-repo>"}`, one entry per VLM registry id (`qwen3vl-2b|4b|8b`, `qwen4-35b-a3b-q4|q3`, retired `qwen3vl-30b-a3b`, `qwen38-27b`) to override the default HuggingFace repo `setup_models.py` downloads from — e.g. to point at a different quant or remix. The GGUF/mmproj filenames still have to match what the registry expects. Defaults to `{}` (use the registry's built-in repo for every model). The legacy key `qwen3vl_repos` is still read for backward compatibility if `vlm_repos` is absent.

- **`context_per_request`** — tokens of context one language-model request gets: `16384`, `32768` or `65536`; unset or `null` = the model's own (8,192 for most). The largest size up to it that fits the GPU is served. Set in **Config → Models** (Context size).
- **`llm_proxy`** — `{"enabled": false}`. `true` lets other programs use the managed llama-server at `/api/llm/v1`. Set in **Config → Models** (External tools). See [Using Metascan's language model from other tools](llm-proxy.md).
- **`writer_train_repo`** — optional Hugging Face repo for the full-precision writer weights used by prompt-writer training (default: the 8B writer's `huihui-ai/Huihui-Qwen3-VL-8B-Instruct-abliterated`). See [Prompt-Writer Training](writer-training.md).
- **`llama_cpp_dir`** — optional path to your own llama.cpp checkout, used for `convert_lora_to_gguf.py`. Unset: **Config → Training** downloads the converter into `data/llama.cpp`. A configured directory is never modified or deleted.
- **`writer_train_python`** — optional Python interpreter for the training worker (default: the server's own). Use it when the training packages live in a separate virtualenv.
- **`writer_train_vram_cap_gb`** — optional VRAM-cap rehearsal for prompt-writer training (GB, at least 8; `0` or absent = off): the training worker limits itself to that much GPU memory so a 32 GB card behaves like a smaller one. The training window's Advanced setting overrides it per run. See [Training profiles](writer-training.md#training-profiles-vram-and-performance).

Model ids surfaced by `GET /api/models/status`: `clip-small|medium|large`, `nltk-punkt|punkt-tab|stopwords`, `qwen3vl-2b|4b|8b`, `qwen4-35b-a3b-q4|q3`, retired `qwen3vl-30b-a3b` / `qwen38-27b`, `writer-train-base`, `llama-cpp-converter`. The same ids are keys in the `gates` map; `nltk-punkt` vs `nltk-punkt-tab` are mutually exclusive — feature_gates marks exactly one available based on the installed NLTK version. The VLM ids are also the valid keys for `vlm_repos` above.

## `upscale`

Read by `backend.config.get_upscale_config`, and edited in **Config → Upscale** and **Config → Directories**. See [Upscaling](upscaling.md).

- **`original_root`** — the Original folder. Empty means `<data dir>/_original`. It must not overlap a scan folder or generated-output folder, and a change with originals present moves them, so set it from **Config → Directories**.
- **`default_image_preset_id`**, **`default_video_preset_id`** — the workflow the Upscale window starts on. Default: the first listed.
- **`max_count`** — most results in one run. Default `8`.
- **`window`** — unfinished jobs one run keeps in the queue. Default `2`.
- **`scales`**, **`default_scale`** — the Scale menu, offered when a workflow has `MS_SCALE`. Default `[2, 4]`, `2`.

## `comfy`

Read by `backend.config.get_comfy_config` and consumed by the FastAPI lifespan to construct the `ComfyClient` singleton. `GET /api/comfy/status` does **not** echo this whole section back — see `docs/api-reference.md` for exactly what it returns.

- **`base_url`** — ComfyUI server URL. Default `"http://127.0.0.1:8188"`.
- **`in_flight`** — max jobs `ComfyClient` holds inside ComfyUI at once; metascan queues the rest itself so a reroll can jump the line and cancellation stays responsive. Default `2`, floored at `1`.
- **`unload_vlm_during_generation`** — the language models and ComfyUI take turns on the GPU: the language models unload before a render, and ComfyUI is asked to unload its models (when it is idle) before a language model loads that would not fit beside them, and when a loaded one runs short of GPU memory (see [GPU meter](gpu-meter.md)). Default `true`; set `false` when ComfyUI runs on another machine or both fit.
- **`output_root`** — directory generated images are written to, relative to the repo root. Default `"data/storyboards"`.
- **`transfer_timeout_s`** — limit in seconds for one upload to or download from ComfyUI (a whole video). Default `600`.
- **`request_timeout_s`** — HTTP timeout (seconds) for calls to ComfyUI (`/prompt`, `/upload/image`, `/history`, `/view`). Default `30.0`.

## `i2v`

Read by `backend.config.get_i2v_config` and served to the frontend by `GET /api/i2v/config`. Everything here is editable from **Configuration → Video** in the UI; you rarely need to hand-edit it. Setting up the two workflows this section points at is covered in [Image-to-Video Workflow Setup](i2v-workflow-setup.md).

```jsonc
{
  "i2v": {
    "fast_preset_id": null,
    "quality_preset_id": null,
    "durations": [6.0, 10.0, 15.0, 20.0],
    "default_duration": 6.0,
    "default_quality": "fast",
    "megapixels": [0.25, 0.5, 0.75, 1.0],
    "default_megapixels": 0.75,
    "steps": [20, 25, 30, 35, 40],
    "default_steps": 25,
    "output_root": "",
    "output_prefix": "/%Y-%m-%d/i2v_",
    "max_batch_size": 20,
    "max_count_per_batch": 20,
    "window": 4
  }
}
```

- **`fast_preset_id`** / **`quality_preset_id`** — a `workflow_presets.id`, or `null` if unset. These are the two quality slots the Image to Video dialog offers; a generation against an unset slot returns 400 naming it. Both must be `ref2v` presets tagged `minimax` / `i2va`.
- **`durations`** — clip lengths (seconds) offered in the dialog. Duration also drives the beat count of the generated I2VA prompt (6→3 beats, 10→4, 15→5, 20→6). Junk or empty falls back to the default list.
- **`default_duration`** — which entry the dialog opens with. Falls back to the first entry if it isn't in `durations`.
- **`default_quality`** — `"fast"` or `"quality"`; anything else falls back to `"fast"`.
- **`megapixels`** — output size choices, as a pixel budget. Non-positive entries are dropped; an empty result falls back to the default ladder. There is deliberately no orientation or aspect-ratio setting — the source image is the first frame, so the output ratio always follows it. Dimensions are derived per generation by `i2v_compiler.i2v_dims` and land on a multiple of 32.
- **`default_megapixels`** — which budget the dialog opens with. Falls back to the first entry if it isn't in `megapixels`.
- **`steps`** — sampler step counts offered in the dialog's Steps selector. Non-positive entries are dropped; junk or empty falls back to the default ladder. The selector is enabled only for **High quality**, and only reaches a preset whose workflow has an `MS_STEPS` node; Fast (turbo) presets always keep their baked-in count.
- **`default_steps`** — which entry the selector opens with. Falls back to the first entry if it isn't in `steps`.
- **`output_root`** — the folder generated clips are saved under, written **relative to `library_root`** (for example `generated/i2v`), chosen with the **Browse…** picker, which walks only the library folder on the *server*. An absolute path, `..` or the library root itself is refused on save. A root saved as an absolute path before this rule keeps working; the tab shows its relative form when it lies in the library. Empty keeps the default layout, `<comfy.output_root>/i2v/<image name>/`. The directory must already exist — a generate against a missing one returns 400 rather than creating it.
- **`output_prefix`** — a path *relative to `output_root`* whose last component is the file name prefix; a unique number (epoch seconds) and the extension are appended. `strftime` date tokens expand at generate time: `%Y` year, `%m` month, `%d` day, `%H` hour, `%M` **minute**, `%S` second. With the library at `/mnt/d/Media`, root `images` and prefix `/%Y-%m-%d/minimax_`, a clip lands at `/mnt/d/Media/images/2026-09-20/minimax_1789930000.mp4`. A leading slash is cosmetic (never the filesystem root), missing subdirectories are created, `..` is rejected, and characters illegal in file names become `-`. An existing file is never overwritten — a `_2`, `_3`… tail is added instead. Ignored while `output_root` is empty. The config tab shows a live preview of the resolved path and warns about `%M` used without `%H` (almost always a typo for `%m`).
- **`max_batch_size`** / **`max_count_per_batch`** — the ceilings for the dialog's **Batch** (prompts per run) and **Count** (videos per prompt) fields, which the batch endpoint enforces. Defaults `20` and `20`, floored at `1`; config-file only.
- **`window`** — how many unfinished jobs one run keeps inside ComfyClient's queue at once; the rest wait in the run. Default `4`, floored at `1`; config-file only.

## `t2i`

Read by `backend.config.get_t2i_config` and served to the frontend by `GET /api/t2i/config`. The output folder, name prefix, workflows, sizes, default model and content mode are editable from **Configuration → Text to Image**; `window`, the batch limits and `identity` are config-file only. How the feature works is covered in [Text to Image](t2i.md).

```jsonc
{
  "t2i": {
    "output_root": "",
    "output_prefix": "/%Y-%m-%d/t2i_",
    "megapixels": [0.5, 1.0, 1.5, 2.0],
    "default_megapixels": 1.0,
    "default_model": "krea2",
    "model_workflows": { "krea2": null, "qwen": null, "sd": null, "zimage": null, "moss": null },
    "content_mode": "uncensored",
    "identity": {},
    "window": 4,
    "max_batch_size": 500,
    "max_count_per_batch": 32
  }
}
```

- **`output_root`** — the folder generated images are saved under, written **relative to `library_root`**, with the same picker and rules as the [`i2v`](#i2v) root. Empty means `<comfy.output_root>/t2i`, created on demand. A configured directory must already exist — starting a batch against a missing one returns 400.
- **`output_prefix`** — a path *relative to `output_root`* whose last component is the file name prefix; a unique number and the extension are appended. Same `strftime` tokens, `..` rule, and never-overwrite behaviour as the [`i2v`](#i2v) prefix. Default `"/%Y-%m-%d/t2i_"`.
- **`megapixels`** / **`default_megapixels`** — size choices as a pixel budget, and the entry the dialog opens with (first entry if the default is not in the list). Width and height are derived from the budget and the aspect ratio and land on a multiple of the model's grid (16, or 64 for SDXL).
- **`default_model`** — `krea2`, `qwen`, `sd`, `zimage` or `moss`; anything else falls back to `krea2`.
- **`model_workflows`** — a `workflow_presets.id` (kind `t2i`) or `null` per model. Choosing a model in the dialog selects its default workflow.
- **`content_mode`** — `uncensored` (append the *Uncensored / Adult Detail* directive to the prompt-writing system prompt), `sfw` (append *Keep SFW*), or `default` (append nothing). Anything else falls back to `uncensored`.
- **`identity`** — optional per-model override of how a later mention of a character reads: `ref`, `noun` or `name`. Unknown models and styles are dropped. Defaults: `ref` for `krea2`/`qwen`/`zimage`/`moss`, `noun` for `sd`.
- **`window`** — how many unfinished jobs one batch keeps inside ComfyClient's queue at once. Default `4`, floored at `1`.
- **`max_batch_size`** / **`max_count_per_batch`** — ceilings the batch endpoint enforces. Defaults `500` and `32`.
