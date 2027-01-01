# API Reference

[← Back to README](../README.md)

The backend exposes a REST API at `http://localhost:8700`. Full interactive documentation is available at `/docs` (Swagger UI) or `/redoc`.

## Authentication

If `METASCAN_API_KEY` is set, every request must carry it as a bearer token:

```
Authorization: Bearer <METASCAN_API_KEY>
```

Without the env var the API is unauthenticated — fine for localhost, but set a key before exposing the server to a network.

## Key Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/media` | List media summaries (with sort/filter params). `include_hidden=true` also returns media hidden via storyboard beat-image curation (default: hidden rows are excluded) |
| GET | `/api/media/{path}` | Get single media record |
| DELETE | `/api/media/{path}` | Delete media (move to trash) |
| PATCH | `/api/media/{path}` | Update favorite/playback speed |
| GET | `/api/stream/{path}` | Stream file with HTTP Range support |
| GET | `/api/thumbnails/{path}` | Serve cached thumbnail |
| GET | `/api/filters` | Get filter groups with counts |
| POST | `/api/filters/apply` | Apply filters, return matching paths |
| POST | `/api/filters/tag_paths` | Resolve a list of tag keys to file path sets (used by smart folders) |
| GET | `/api/folders` | List static + smart folders |
| POST | `/api/folders` | Create folder |
| PATCH | `/api/folders/{id}` | Update folder name / icon / rules / sort order |
| DELETE | `/api/folders/{id}` | Delete folder |
| POST | `/api/folders/{id}/items` | Add items to a static folder |
| DELETE | `/api/folders/{id}/items` | Remove items from a static folder |
| POST | `/api/scan/prepare` | Count files for scan confirmation |
| POST | `/api/scan/start` | Begin scan (progress via WebSocket). A full clean is refused with 409 `scan_folders_missing` while a configured scan folder is missing, unreadable, or empty with images from it in the library |
| POST | `/api/similarity/search` | Find similar media (image → image); light unbounded results |
| POST | `/api/similarity/content-search` | CLIP text-to-image search; light unbounded results |
| POST | `/api/duplicates/find` | Find duplicate groups |
| GET | `/api/upscale/config` | Upscale settings and the workflows on offer, with what each can take |
| GET | `/api/upscale/state?path=` | A media item's upscale record and its candidates |
| POST | `/api/upscale/runs` | Start a run (`source_path`, `preset_id`, `count`, `seed`, `seed_policy`, `prompt`, `scale`). 409 `gpu_busy_training`, or `staging_folder_in_library` when results would land in the library |
| GET | `/api/upscale/runs` | Runs in progress |
| POST | `/api/upscale/runs/{id}/cancel` | Cancel a run; results already made stay |
| POST | `/api/upscale/candidates/{id}/accept` | Put a candidate in the library. Answers `{file_path}`, which an extension change moves. 409 `file_in_use`, `library_busy` or `originals_moving` |
| DELETE | `/api/upscale/candidates/{id}` | Discard a candidate |
| POST | `/api/upscale/revert` | Put the original back (`file_path`) |
| POST | `/api/upscale/original-folder` | Change the Original folder (`path`, "" = default). 202 `{status: "saved" \| "moving"}`; 400 `original_folder_in_library` |
| GET | `/api/models/status` | Per-model availability rows + tier + gates |
| GET | `/api/models/hardware` | Full hardware probe report |
| GET | `/api/comfy/status` | ComfyUI driver connection snapshot |
| GET | `/api/comfy/loras` | Lora filenames installed on the ComfyUI server |
| GET | `/api/comfy/presets` | List registered workflow presets |
| POST | `/api/comfy/presets` | Register a workflow preset |
| GET | `/api/comfy/presets/{id}` | Get one workflow preset including its workflow graph |
| PUT | `/api/comfy/presets/{id}` | Replace a preset's workflow in place (id preserved) |
| DELETE | `/api/comfy/presets/{id}` | Delete a workflow preset |
| POST | `/api/comfy/submit` | Submit a generation job |
| GET | `/api/comfy/jobs` | List generation jobs |
| GET | `/api/comfy/jobs/{id}` | Get one generation job |
| POST | `/api/comfy/jobs/{id}/cancel` | Cancel a queued or running job |
| GET | `/api/storyboard/templates` | List shot-list templates (`data/templates/*.json`) |
| GET | `/api/storyboard` | List storyboards |
| POST | `/api/storyboard` | Create a storyboard |
| GET | `/api/storyboard/{id}` | Full storyboard tree (subjects, scenes, panels, beats, beat images) |
| PATCH | `/api/storyboard/{id}` | Update storyboard fields |
| DELETE | `/api/storyboard/{id}` | Delete a storyboard (its folder survives) |
| POST | `/api/storyboard/{id}/parse` | VLM-parse source text into subjects/scenes/panels |
| POST | `/api/storyboard/{id}/compose` | Staged VLM compose: outline → scenes → shots → beats → dialogue (background, progress via WS) |
| POST | `/api/storyboard/{id}/synthesize` | Compose per-beat prompts (background, progress via WS) |
| POST | `/api/storyboard/{id}/generate` | Submit beats (still keyframes) to ComfyUI |
| POST | `/api/storyboard/{id}/cancel` | Stop writing, queued and running jobs, and an export of a storyboard |
| POST/PATCH/DELETE | `/api/storyboard/{id}/subjects`, `/api/storyboard/subjects/{id}` | Subject CRUD |
| POST/PATCH/DELETE | `/api/storyboard/{id}/scenes`, `/api/storyboard/scenes/{id}` | Scene CRUD |
| POST/PATCH/DELETE | `/api/storyboard/scenes/{id}/panels`, `/api/storyboard/panels/{id}` | Panel (shot) CRUD |
| POST/PATCH/DELETE | `/api/storyboard/panels/{id}/beats`, `/api/storyboard/beats/{id}` | Beat CRUD |
| POST | `/api/storyboard/beats/{id}/select` | Choose (or clear) a beat's keeper image |
| POST | `/api/i2v/prompt` | VLM-expand an idea into an I2VA video prompt (review-only, writes nothing) |
| POST | `/api/i2v/lint` | Lint a prompt and return the no-model rewrites it could apply (Apply fixes) |
| POST | `/api/i2v/batches` | Start a Batch x Count image-to-video run (202-style: returns at once, progress on the `i2v` WS channel) |
| GET | `/api/i2v/batches` | Running I2V runs |
| POST | `/api/i2v/batches/{id}/cancel` | Stop a run's unfinished writing and cancel its jobs |
| GET | `/api/i2v/videos` | List generated clips for a source image |
| GET | `/api/i2v/templates` | List cadence templates (with availability) |
| PATCH | `/api/i2v/videos/{id}` | Autosave the dialog's form into a clip's editable `form_state` |
| DELETE | `/api/i2v/videos/{id}` | Delete a generated clip |
| GET | `/api/i2v/output-preview` | Resolve where a clip would be saved for a root + prefix (config tab live preview) |
| GET | `/api/i2v/config` | Get the `i2v` config section (fast/quality presets, durations, megapixel ladder) |
| GET | `/api/config/browse` | List one level of the server's directories (directory picker; directories only) |
| WS | `/ws` | Multiplexed WebSocket — channels: `scan`, `upscale`, `embedding`, `models`, `folders`, `comfy`, `storyboard`, `i2v`, `t2i`, `categories`, `taste`, `training`, `background`, `library`, `gpu` |
| GET | `/api/gpu` | GPU meter: the latest sample and the last 5 minutes of speed (live samples: WS channel `gpu`, event `sample`) |
| POST | `/api/gpu/unload-comfy` | Ask an idle ComfyUI to unload its models; 409 `comfy_busy` / `comfy_unreachable` |

## Similarity Search Endpoints

Both search endpoints return a light, score-ordered list — no full media records:

```json
[ { "file_path": "/native/path/to/file.png", "similarity_score": 0.254 }, ... ]
```

- **`POST /api/similarity/content-search`** — body `{ "query": string, "threshold": float = 0.0, "max_results": int | null = null }`. Encodes the query with the active CLIP model and searches the FAISS index.
- **`POST /api/similarity/search`** — body `{ "file_path": string, "threshold": float = 0.7, "max_results": int | null = null }`. Encodes the image (or video keyframes) and searches the index.

The `threshold` is applied server-side (results with `similarity_score >= threshold`). When `max_results` is omitted or null, the result set is unbounded — every indexed file above the threshold is returned. Paths are native-format, matching `/api/media`.

## WebSocket Envelope

Every message on `/ws` carries a JSON envelope:

```json
{ "channel": "scan", "event": "progress", "data": { "completed": 42, "total": 100 } }
```

Subscribe per channel on the frontend with `useWebSocket('<channel>', handler)`.

## Error Shapes

Most errors are FastAPI's default `{ "detail": "..." }`. These endpoints return a structured error:

- **Dim mismatch (HTTP 409)** from similarity endpoints when the loaded CLIP model's embedding dim differs from the on-disk FAISS index:
  ```json
  { "detail": { "code": "dim_mismatch", "index_dim": 768, "model_dim": 1024 } }
  ```
  The frontend renders an actionable "Rebuild index" prompt in the filter panel's SEARCH section.
- **Scan folders missing (HTTP 409)** from `POST /api/scan/start` with `full_clean: true` while a configured scan folder's files can't be seen: it is missing (an unplugged drive), can't be read, or is empty while the library (or the pending ratings of an unfinished full clean) has images from it (an unmounted mount point). Nothing is deleted:
  ```json
  { "detail": { "code": "scan_folders_missing", "folders": ["/Volumes/Art/AI"], "message": "Full clean refused: the scan folder /Volumes/Art/AI is missing, ..." } }
  ```
  The UI does not match on `code`: the scan dialog shows `message` as it is. It names each folder and why, says to reconnect (or mount) the drive first, and to remove a folder from the scan list only if it is gone for good, since its images' ratings are then dropped from the library.

## Scan progress (`scan` WebSocket channel)

### `complete`
Sent once by every scan that runs to its end (a cancel that lands in the
last folder included):

```json
{ "processed": 120, "stale_removed": 0, "missing_folders": [],
  "unreachable_output": ["/mnt/d/comfy/t2i"],
  "unreadable_output": ["/home/me/metascan/data/storyboards/i2v/cat/i2v_cat_1767225600.mp4"],
  "unreadable_output_count": 1, "output_check_failed": false }
```

- `processed`: the files it imported; `stale_removed`: the entries the
  stale cleanup removed.
- `missing_folders`: the configured scan folders it could not see (missing,
  unreadable, or empty while the library has images from them).
- The other keys are about Text-to-Image and Image-to-Video output, which a
  scan imports again while a Full clean & rescan is unfinished:
  `unreachable_output` lists the output roots (`t2i.output_root` /
  `i2v.output_root`, or their default under `comfy.output_root`) that are
  missing or unreadable and held a file the rescan did not find;
  `unreadable_output` lists the generated files that are on disk but could
  not be read or imported (sorted, at most 50), and
  `unreadable_output_count` counts all of them; `output_check_failed` is
  `true` when the import itself failed, so nothing about the output is known:
  the server log and `full_clean_incomplete` name the error's type, and the
  next scan tries again.
- Every root and file path is absolute (a relative one is joined to the
  server's working directory) and in the server's native form; a root is
  listed once however the configuration spells it.
- With nothing to report they are `[]`, `[]`, `0` and `false`: after every
  scan without `full_clean` (the UI starts none) while no full clean is unfinished, and after a scan cancelled
  during the import, whose findings are partial.

Any of them keeps the full clean unfinished: no deleted file is recorded and
the pending ratings wait. The scan dialog's Done step lists them, each with
its way out. `full_clean_incomplete` in the data folder notes only the
generated-output findings (the unreachable roots; how many files could not
be read or imported, and in which output folders; or the type of the error
that stopped the check), with no file path in it.

## VLM tagging (`/api/vlm/*`)

### `GET /api/vlm/status`
Returns the current `VlmClient` snapshot:
`{state, model_id, base_url, progress, error}`. State is one of
`idle | spawning | loading | ready | error | stopped`.

### `POST /api/vlm/tag`
Body: `{path: string}`. Re-tags one image with the active VLM. If no model
is active, picks the recommended one for the host tier and starts it.
Returns `{tags: string[]}`. 404 if the file doesn't exist; 503 if no
recommended VLM model is available on this hardware.

### `POST /api/vlm/retag` (status: 202)
Body: `{scope: 'paths' | 'all_clip', paths?: string[], force?: boolean}`.
Enqueues a background re-tag job. Returns `{job_id, total}`. Progress is
broadcast on the `models` WS channel as `vlm_progress` events:
`{job_id, current, total}`.

### `DELETE /api/vlm/retag/{job_id}`
Cancels a running re-tag job. Returns `{status: 'cancelled'}`. Returns 404
if the job id is unknown.

### `POST /api/vlm/active`
Body: `{model_id: string}`. Switches the loaded VLM to a different model
in the `vlm_models.REGISTRY`. Cancels any in-flight retag jobs first.
Returns the new VlmClient snapshot. 400 if `model_id` isn't recognised.

## Chat (`/api/chat`)

Backs the Prompt Playground chat window. Answers with the prompt writer
model (**Config → Models → Prompt writer**, no adapter), or with the model the
request names, and starts its llama-server on demand, so nothing has to be
loaded first. Separate from `/api/prompt/*`,
which keeps serving the single-shot generate / transform / clean calls.

### `POST /api/chat`
Body: `{messages: [{role: "user"|"assistant", content}], system_prompt,
file_path?, include_image, temperature, max_tokens, model_id?}`. The last
message must be from the user. `model_id` names an installed VLM for this
request only: no role and no setting changes. Naming another one later, or
none, unloads it unless a role uses it. With `include_image: true` the image at
`file_path` is attached to the **first** user message (llama-server is
stateless, so the full history is resent each turn and the image is
sent once). A blank `system_prompt` is omitted.

Streams NDJSON (`application/x-ndjson`), one object per line:
`{type: "loading", vlm_model_id}` first when the model has to be started,
`{type: "delta", text}`, `{type: "reasoning", text}` (reasoning models
only), then `{type: "done", elapsed_ms, vlm_model_id}` or
`{type: "error", message}` if the model cannot be loaded or llama-server
fails mid-stream. Pre-stream failures are plain HTTP errors: 503 (the
model is not installed), 409 (`gpu_busy_training`), 404 (file
missing), 422 (bad history, an unknown or retired `model_id`, or a non-image file
with `include_image`).

## LLM proxy (`/api/llm/v1`)

An OpenAI-compatible door to the managed llama-server for external tools:
`GET /api/llm/v1/models` and `POST /api/llm/v1/chat/completions`. Setup and
behaviour: [Using Metascan's language model from other tools](llm-proxy.md).

Errors are `{"error": {"message", "type", "code"}}`: 403 `proxy_disabled` /
`local_only`, 404 `model_not_found`, 400 `invalid_json`, 503 (all but
`no_model` with `Retry-After`) `no_model` / `model_not_ready` /
`model_load_failed` / `gpu_busy_generation` / `gpu_busy_training`, 502
`upstream_failed`. llama-server's own errors pass through. A stream cut short
ends with an error event, `stream_interrupted`.

`GET /api/models/llm-proxy` returns `{enabled, path, models}`;
`POST /api/models/llm-proxy` takes `{enabled}`.

`GET /api/models/context-size` returns `{model_id, tokens, default, choices:
[{tokens, extra_gb}]}` for the general model; `POST` takes `{tokens}`, one of
the choices (422 `invalid_context_size` otherwise).

## ComfyUI driver (`/api/comfy/*`)

The `ComfyClient` singleton is constructed in the FastAPI lifespan from the
`comfy` section of `config.json` (see `docs/configuration.md`) and connects
to an existing ComfyUI server — metascan never spawns one. A ComfyUI that
isn't reachable yet is not an error: `ComfyClient.start()` never blocks, and
the driver reconnects with backoff once ComfyUI comes up. Endpoints that
call into the client (`POST /submit`, `POST /jobs/{id}/cancel`,
`POST /presets`) return 503 only in the (non-standard) case where no
`ComfyClient` singleton was installed at all. The remaining endpoints —
`GET /status`, `GET /presets`, `DELETE /presets/{id}`, `GET /jobs`,
`GET /jobs/{id}` — read only from the database service layer and never
require the client, so they work even before the driver comes up.

### `GET /api/comfy/status`
Returns the driver's connection snapshot, not the full `comfy` config
section: `{base_url, client_id, in_flight}`, where `client_id` is a
per-process UUID generated by `ComfyClient` (not a config key) that
identifies this metascan instance to ComfyUI's websocket. `output_root`,
`unload_vlm_during_generation`, and `request_timeout_s` are not included.
When no client is installed, returns `{base_url: null, client_id: null,
in_flight: 0}` with a 200 — this endpoint never errors.

### `GET /api/comfy/loras`
Returns the lora filenames installed on the connected ComfyUI server
(`["style.safetensors", ...]`), read live from ComfyUI's
`/object_info/LoraLoader`. Best-effort: an unreachable server or missing
client returns `[]` with a 200 — the frontend lora picker degrades to
free-text entry.

### `GET /api/comfy/presets`
Returns registered workflow presets, summary shape (omits the workflow
graph): `[{id, name, kind, bindings, created_at, updated_at}, ...]`.

### `POST /api/comfy/presets`
Body: `{name: string, kind: "t2i" | "ref", workflow: object}`, where
`workflow` is a ComfyUI API-format export with `MS_*` node titles. Returns
`{id: int}`. 400 with the missing/invalid title list if the workflow
doesn't satisfy the `MS_*` binding contract (`BindingError`).

### `GET /api/comfy/presets/{id}`
One preset with its graph: the list shape plus `video_target`,
`video_mode` and `workflow` (the parsed API-format object — never the raw
`workflow_json` string). The registration dialog's update flow populates
its form from this. **404** if the preset doesn't exist.

### `PUT /api/comfy/presets/{id}`
Body: `{workflow: object}`. Replaces the preset's workflow **in place** and
re-resolves its bindings snapshot; `updated_at` is bumped. The workflow is
the only updatable part — `name`, `kind`, `video_target` and `video_mode`
are fixed at registration, and any such keys in the body are ignored. The
id is preserved, so the `i2v` config slots, storyboards and
`generation_jobs` rows that reference the preset keep working; this is the
way to change a preset that has job history, since `DELETE` answers 409
for one. Validated exactly like `POST`, against the preset's *stored* kind
and dialect tag. Needs no ComfyUI connection. Jobs already queued against
the preset pick up the new graph when they dispatch. Returns
`{id: int, warnings: string[]}`.
- **400** `{code: "validation_failed", findings, fixes, fixed_workflow?}`
  on validation errors (nothing is written), or a `BindingError` message.
- **404** if the preset doesn't exist.

### `DELETE /api/comfy/presets/{id}`
Returns `{status: "deleted"}`.
- **404** if the preset doesn't exist.
- **409** if generation jobs still reference it. Job history is never
  cascaded away, so a preset that has ever been used cannot be deleted
  while its jobs remain; the detail names how many are in the way, e.g.
  `Preset 3 still has 12 generation job(s) referencing it. Delete those
  jobs first; preset history is never removed automatically.`

### `POST /api/comfy/submit`
Body:
```json
{
  "preset_id": 1,
  "positive": "a cat",
  "seed": 42,
  "width": 1024,
  "height": 576,
  "batch_size": 1,
  "negative": null,
  "lora_name": null,
  "lora_strength": null,
  "ref_image": null,
  "priority": false
}
```
Returns `{job_id: int}` immediately — the job is enqueued and reaches
ComfyUI once an `in_flight` slot frees up (or right away if `priority` is
`true`, which jumps the queue). Validation happens synchronously before
the job is created, so a bad request never reaches the queue:
- **404** if `preset_id` doesn't name a registered preset.
- **400** if the preset doesn't support a supplied parameter (e.g.
  `negative` with no `MS_NEGATIVE` node) — the detail names the missing
  node title.
- **503** if the driver isn't installed (no `ComfyClient` singleton).

Once a validated job is actually dispatched to ComfyUI, a rejection there
(as opposed to a local validation failure) surfaces asynchronously: the
job's `state` flips to `failed` and `error` holds ComfyUI's own message —
poll `GET /api/comfy/jobs/{id}` or subscribe to the `comfy` WS channel's
`job_update` event to see it.

### `GET /api/comfy/jobs`
Query params: `state` (optional, filters to one state), `limit` (default
100). Returns generation job rows, newest-id-last.

### `GET /api/comfy/jobs/{id}`
Returns one generation job row: `{id, preset_id, panel_id, beat_id, state,
params, comfy_prompt_id, error, created_at, started_at, finished_at}`.
Still-image (keyframe) jobs carry both `panel_id` and `beat_id`; video jobs
carry `panel_id` only (`beat_id` is `null` — video generation stays per
shot). `state` is
one of `queued | running | done | failed | cancelled`. 404 if unknown.

### `POST /api/comfy/jobs/{id}/cancel`
Cancels a queued or running job — a queued job never reaches ComfyUI; a
running job is interrupted there. Returns `{status: "cancelled"}`. 404 if
the job doesn't exist. `ComfyClient.cancel()` is a no-op on a job that has
already reached a terminal state (`done` / `failed` / `cancelled`) — the
response is still `{status: "cancelled"}` in that case, but the job's own
`state` (`GET /api/comfy/jobs/{id}`) is left exactly as it was; the
response describes the cancel request being accepted, not a guarantee that
it changed anything.

### `comfy` WebSocket channel
Bridged from `ComfyClient.on_job_event` via
`ws_manager.broadcast_sync("comfy", event, payload)`:

- **`job_update`** — `{job_id, state, error}`, sent on every state
  transition (queued → running → done/failed/cancelled).
- **`job_progress`** — `{job_id, value, max}`, ComfyUI's step progress for
  the running job.
- **`job_outputs`** — `{job_id, files}`, sent once a job's images have been
  downloaded and ingested; `files` is a list of local paths.

## Storyboard domain (`/api/storyboard/*`)

The `StoryboardRunner` singleton is constructed in the FastAPI lifespan
alongside `ComfyClient` and installed via `set_storyboard_runner`. Plain
CRUD routes (storyboards, subjects, scenes, panels, beats, select) go
straight
through `StoryboardService` and never need the runner. Routes that drive
the pipeline (`parse`, `synthesize`, `generate`, `cancel`) return **503**
`"storyboard runner not initialized"` if the singleton is missing.

As of the 2026-08-17 shot/beat model reorganization, a metascan **panel**
is a shot (an H3-scene-like container: `action` summary, `duration_s`, the
compiled `video_*` fields) and a **beat** is the shot's internal timeline
unit, where a cut opens an H3 `[Shot n]` section. All the per-shot creative fields —
framing (`shot_size`/`angle`/`lens`), `subject_ids`, the still-image
`prompt`/`prompt_locked`/`prompt_source`/`brief`, and the keeper
(`selected_image_id`) — live on beats, not panels. Generated keyframes
(`beat_images`, formerly `panel_images`) are owned by the beat that
generated them.

### `GET /api/storyboard`
Lists storyboards (summary rows, no nested subjects/scenes/panels).

### `POST /api/storyboard`
Body: `{name, target_model, architecture="t2i", aspect_ratio="16:9",
style_block?, negative?, preset_id?, base_seed?, batch_size=4}`.
Returns
`{id: int}`.
- `base_seed` omitted → a random `0..2**31-1` seed is assigned.
- `batch_size` is clamped to `1..16`.
- **400** if `bucket_dims(aspect_ratio, target_model)` rejects the aspect
  ratio (unsupported ratios: anything outside `1:1`, `4:3`, `16:9`,
  `2.39:1`, `9:16`) — validated at save time, not at generate time.
- The storyboard starts with `video_target = "minimax"`, `video_mode = "ref2va"` and the
  newest registered `ref2v` workflow that fits. Registering a `ref2v` workflow
  gives it to storyboards that have none.

### `GET /api/storyboard/templates`
Lists shot-list templates loaded from `data/templates/*.json`
(`shot_templates.list_templates`), each summarized as `{id, function,
description, roles: [{id, screen_side, note}], sections: [{panel_index,
duration_s, label, slot_count}], slot_count, duration_s}`. Registered
before `/{storyboard_id}` so the literal path wins the route match.
**500** if a template file on disk fails validation.

### `GET /api/storyboard/{id}`
Returns the full nested tree: `{...storyboard fields, outline_hash,
subjects: [...], scenes: [{...scene fields, template_problems: [...],
template_warnings: [...], outline_stale: bool, panels: [{...panel
fields, beats: [{...beat fields, images: [...]}]}]}]}`. Panel fields are
just `id`, `scene_id`, `sort_order`, `action`, `duration_s`, the
`video_*` fields, and timestamps — the framing/prompt/subject/keeper
fields live on each beat in its `beats` array instead, along with
`images` (the beat's `beat_images` rows, paths via `to_native_path`).
404 if unknown.

`outline_hash` and the per-scene `template_problems`/`template_warnings`/
`outline_stale` fields are computed live on every read by
`shot_templates.annotate_tree` — they are never stored:
- `template_problems` — errors from `validate_assignment` for the
  scene's `template_id` (e.g. the template needs more castable
  characters than the storyboard has, or `template_id` no longer names a
  template on disk). A scene with problems can't be built by the shots
  compose stage until the selection is fixed (see `POST
  .../compose` below).
- `template_warnings` — advisory-only mismatches (the template's
  `function` differs from the scene's `function`; the template's
  duration differs from the scene's rough share of the story's runtime).
  These never block anything.
- `outline_stale` — `true` when the scene has been composed
  (`composed_from` is set) but its `composed_from.outline_hash` no
  longer matches the storyboard's current `outline_hash` — i.e. the
  outline changed since this scene's shots were last built from it.

### `PATCH /api/storyboard/{id}`
Partial update of any storyboard column. Returns `{status: "updated"}`.
404 if unknown. If the effective `aspect_ratio` or `target_model` after
the patch changes, `bucket_dims` is re-validated the same way as create
(400 on mismatch).

All five storyboard/subject/scene/panel/beat PATCH routes use
`model_dump(exclude_unset=True)`, not `exclude_none=True`: a field that's
**absent** from the request body is left untouched, but a field sent as
explicit JSON `null` clears the column (e.g. `{"preset_id": null}`,
`{"shot_size": null}`). Sending explicit `null` for a
`NOT NULL` column (`name`, `aspect_ratio`, `target_model`, `architecture`,
`base_seed`, `batch_size` on storyboards; `name`/`description`/`sort_order`
on subjects; `name`/`sort_order` on scenes; `sort_order`/`action`/
`duration_s`/`video_prompt_locked` on panels; `sort_order`/`duration_s`/
`action`/`is_cut`/`dialog`/`subject_ids`/`prompt_locked` on beats) is
rejected with **400**, naming
the offending field(s), rather than surfacing as a raw 500 from a SQLite
NOT NULL constraint violation.

### `DELETE /api/storyboard/{id}?purge_images=false`
Returns `{status: "deleted"}`. 404 if unknown. The storyboard's linked
"Storyboard: <name>" folder (if any) is deleted with it (`folder_items`
cascade; a `folder_deleted` event goes out on the `folders` WS channel).
Generated images: by default their media rows are unhidden — released
into the main library. With `purge_images=true` the media rows are
deleted and the files moved to the OS trash instead, except files still
referenced by another beat's `beat_images`, a subject's
`reference_path`, or a scene's `reference_path`, which are unhidden
rather than deleted.

### `POST /api/storyboard/{id}/parse`
Body: `{text: string, confirm: boolean = false}`. VLM-parses free text
into subjects/scenes/panels and destructively replaces the storyboard's
existing structure. Returns the fresh tree (same shape as `GET
/api/storyboard/{id}`, including the `outline_hash` and per-scene
`template_problems`/`template_warnings`/`outline_stale` annotation).
- **409** `{code: "confirm_required"}` if the storyboard already has
  scenes and `confirm` wasn't set — re-parsing destroys panel/beat
  identity (locked prompts, beat images, job history keyed by
  `panel_id`/`beat_id`).
- **422** if the VLM's output doesn't validate against the parse schema.
- **503** if no VLM client is available to parse with.

### Following a changed story
A scene whose shots were written from an older premise or outline has `story_changed` in the
tree; `story_undo` says that the edit can still be taken back.
- `GET /api/storyboard/{id}/follow-story`: `{scenes: [{scene_id, name, template, shots, filmed,
  kept}]}`, what following it would do. **400** without an outline.
- `POST /api/storyboard/{id}/follow-story` (202), body `{scene_ids?}`: rewrites those scenes, or
  all of them. Ends with `rewrite_complete` or `rewrite_error`.
- `POST /api/storyboard/{id}/leave-scenes`, body `{scene_ids}`: they stay as they are and lose
  the mark.
- `POST /api/storyboard/{id}/undo-story`: puts the premise and outline back. **409** when there
  is nothing to undo.

### `POST /api/storyboard/{id}/compose` (status: 202)
Body: `{stages?: string[], scene_ids?: int[], panel_ids?: int[], confirm:
boolean = false}`. Runs the staged VLM story engine
(`outline` → `scenes` → `shots` → `beats` → `dialogue`, default all five) in the
background. Returns immediately: `{status: "started"}`; progress and
completion stream on the `storyboard` WS channel (below) — there is no
other signal that a 202'd run has finished.
- **400** if `stages` names an unknown stage, if `outline` is requested
  with no premise (`source_text`) set, or — when `shots` is requested
  without `scenes` in the same call — if any target scene's selected
  `template_id` fails `validate_assignment` (e.g. a template that needs
  more castable characters than the storyboard has, or a `template_id`
  that no longer names a template on disk). This check runs before the
  confirm gate and **regardless of `confirm`** — a bad template
  selection can't be forced through. Duration and scene-function
  mismatches between a template and its scene are warnings only and
  never block the call (see `template_warnings` on the tree above).
  When `scenes` is also in `stages`, this check is skipped entirely: the
  scenes stage recreates every scene row with `template_id` reset to
  `NULL`, so whatever was selected is about to be discarded anyway.
- **409** `{code: "confirm_required"}` if the target already has content
  a stage would destroy (an existing outline, existing scenes, or shots
  for a target scene that already has panels) and `confirm` wasn't set.
  Beats-only recompose asks for `confirm` when any target beat already
  has `beat_images`, a locked prompt or a dialogue line the user wrote.
  `dialogue` never asks: it replaces only lines it wrote itself.

`beats` alone leaves the new beats without lines; send `beats` and
`dialogue` together. `scene_ids` limits `shots`, `beats` and `dialogue`;
`panel_ids` limits `beats` and `dialogue`.
- **400** if the storyboard doesn't exist — `check_compose_gates` raises a
  plain `StoryboardError` for an unknown id and the route maps every
  non-confirm `StoryboardError` to 400 (not 404).

### `POST /api/storyboard/{id}/rewrite` (status: 202)
Brings the story after an edited step in line with it: replan, then beats,
dialogue and video prompts where needed. Body: exactly one of `panel_id`
(rewrite the shots after it) or `scene_id` (that scene's shots; with
`scenes_after: true` the scenes after it instead), plus
`include_rendered: boolean = false`. Ends with `rewrite_complete` or
`rewrite_error`. 422 for a body with both or neither id, 404 for an unknown
storyboard, 400 when there is nothing to rewrite or no outline. The same run
starts by itself a few seconds after an edit while `auto_rewrite` is on.

### `POST /api/storyboard/plan-versions/{version_id}/restore`
Puts a scene back as it was before a rewrite; the state it replaces becomes
the next version, so a second restore undoes the first. Returns `{scene_id,
restored: [panel_id], kept: [panel_id]}`. 404 for an unknown version, 409
`storyboard_running` while the storyboard is being written.

### `POST /api/storyboard/{id}/synthesize` (status: 202)
Body: `{beat_ids?: int[], force: boolean = false}`. Composes (or
recomposes) per-beat still-image prompts in the background. Returns
immediately:
`{status: "started", total: n}`, where `n` is the number of beats in
scope (all beats, or the given `beat_ids` filtered to ones that exist)
— **not** reduced by however many are prompt-locked and get skipped.
Progress streams on the `storyboard` WS channel as `synthesis_progress`
events (now carrying `beat_id` alongside `panel_id`). 404 if the storyboard doesn't exist.

### `POST /api/storyboard/{id}/generate`
Body: `{beat_ids?: int[], only_failed: boolean = false}`. Submits beats
with a composed `prompt` to ComfyUI via the storyboard's `preset_id`.
Returns `{jobs: [job_id, ...]}` once every beat has been submitted (or
none, if none qualified). **400** if generation can't proceed — no
workflow preset, a negative prompt with no `MS_NEGATIVE` node, a subject
LoRA with no `MS_LORA` node, shot `image_loras` with no `MS_LORA_STACK`
node, or a `ref`-kind preset with no subject
reference image. Validation runs over every targeted beat before any
job is submitted, so a bad beat never leaves earlier ones half-queued.

### `POST /api/storyboard/{id}/generate-video`
Body: `{panel_ids?: int[], only_failed: boolean = false, confirm: boolean =
false}`. Submits `ref2v`
(H3/MiniMax) video jobs for the storyboard's panels — video generation
stays per shot, unlike stills. Synchronous (not 202 fire-and-forget).
Returns `{jobs: [job_id, ...], skipped: [{panel_id, error}, ...], waiting:
[panel_id, ...]}`. `waiting` holds the shots that continue from another shot
of the same request, and those whose earlier take was not looked at yet (its
last moment goes into the prompt first): each is submitted once that is done, and
`video_chain_progress` (`{storyboard_id, waiting, error}`, channel
`storyboard`) reports every step. A clip that fails stops only the shots that
continue from it. A compiled prompt that no longer matches its shot is compiled
again first; one the user wrote answers **409** `confirm_required` until
`confirm: true`. 400 if a shot is already waiting, or if it continues from a
shot with no usable take. A panel can land in `skipped` for a runtime-only failure (frame
extraction/upload) even after upfront validation passes for everyone
else.

### `POST /api/storyboard/{id}/scenes/{scene_id}/join`
Joins the scene's chosen takes into one H.264 / AAC file, cut at the exact
frame, and adds it to the library and the storyboard's folder. Returns
`{file_path, duration_s, clips, warnings}`; `warnings` names shots with no
take and takes that do not follow from the one before. 400 when no shot has a
take or a file is missing.

### `POST /api/storyboard/{id}/cancel`
Cancels every `queued`/`running` ComfyUI job for the storyboard's panels
and beats.
Returns `{cancelled: n}`. 404 if the storyboard doesn't exist.

### Subjects, scenes, panels, beats
- `POST /api/storyboard/{id}/subjects` · `PATCH
  /api/storyboard/subjects/{id}` · `DELETE
  /api/storyboard/subjects/{id}` — subject CRUD (name, description,
  `lora_name`, `lora_strength`, `reference_path`, `reference_path_2`,
  `sort_order`, `voice`, `voice_ref_path`).
  `reference_path`(`_2`) FKs `media(file_path)`; **400** if it doesn't name a
  row in the media library.
- `POST /api/storyboard/{id}/scenes` · `PATCH
  /api/storyboard/scenes/{id}` · `DELETE /api/storyboard/scenes/{id}` —
  scene CRUD (name, setting, location, time_of_day, mood,
  lighting, sort_order, reference_path, `template_id`, `brief`;
  `music` on PATCH only: the scene's score, `null` = the next compile
  chooses it, `"N/A"` = none).
  `template_id` is the user's shot-list template selection (an id from
  `GET /api/storyboard/templates`, or `null` for free-form shots — the
  create default) that the shots compose stage builds the scene from;
  sending an id that doesn't name a template on disk is rejected with
  **400** `unknown template '<id>'` on both create and PATCH, before any
  write. `brief` is a free-form scene summary emitted by the scenes
  compose stage (or hand-edited) and fed into the shots/beats prompts;
  both fields are nullable and PATCH follows the usual
  `exclude_unset`/explicit-`null`-clears rule.
- `POST /api/storyboard/{id}/scenes/merge` — body `{scene_ids: [...]}`,
  two or more **adjacent** scenes; returns `{id}` of the surviving (first)
  scene. Deterministic, no VLM: descriptors come from the first scene,
  `charge_out` from the last, `brief` is joined, `arc_beats` is
  the ordered union, `template_id` is cleared, `composed_from.stage` is
  `"merge"`, and the absorbed scenes' shots are re-parented in order (no
  beats/images/jobs touched). 400 on fewer than two ids, non-adjacent
  scenes, or ids outside the storyboard; 404 for an unknown storyboard.
- `POST /api/storyboard/scenes/{id}/panels` · `PATCH
  /api/storyboard/panels/{id}` · `DELETE /api/storyboard/panels/{id}` —
  panel (shot) CRUD: `action`, `end_state` (PATCH only: where everyone is
  as the shot ends), `duration_s`, `sort_order`, `image_loras`
  / `video_loras` (lists of `{name, strength}` injected into the still /
  video preset's `MS_LORA_STACK` node; never `null` — clear with `[]`),
  the `video_*`
  fields (`video_prompt`, `video_prompt_locked`, `video_anchor`),
  `join_mode` (`cut` or `continue`: from the shot before it, in the previous
  scene for a scene's first shot) and `selected_video_id` (one of the
  shot's takes; `null` = the newest). `GET /api/storyboard/{id}` adds
  `join` to each shot (`{continues, new_framing` (it cuts to another framing
  or place)`, new_place, previous_framing, framing, max_s, stale,
  chosen_video_id, conflict` (why the shot cannot start from how the take before
  it really ends, or null)`, first_action` (how the video prompt tells the first
  beat to fit that ending, or null when it is told as written)`}`) and `video_waiting` to the storyboard, whose
  `geiru_drop` and `auto_rewrite` (booleans, default true) are set with
  `PATCH`. Each shot also has `beats_stale`, `prompt_stale` and `rewrite_due`,
  each take `stale`, and each scene `rewrite_due` and `plan_version` (`{id,
  reason, created_at}` or `null`); they are worked out on every read.
  `plan_locked` (shots and scenes) keeps the text word for word in a rewrite;
  editing the text sets it. A
  `PATCH` whose body includes `video_prompt` also sets
  `video_prompt_locked=1, video_prompt_source="user"` server-side (and
  clears `video_prompt_warnings`), overriding whatever the caller sent
  for those fields — sending `video_prompt: null` clears the whole
  video-prompt block instead. Since the shot/beat reorg, panels carry
  **no** framing/subject/still-prompt/keeper fields — those all moved to
  beats.
- `POST /api/storyboard/panels/{id}/hand-back` — the shot's text, beats and
  lines are Metascan's again, so a story change may rewrite them. Clears
  `own_text`, which `GET /api/storyboard/{id}` sets on each panel.
- `POST /api/storyboard/panels/{id}/match-framing` — gives a continued shot's
  opening beats the shot size, angle and lens the shot before it ends on.
  Returns `{beats: n}` (how many changed). 400 when the shot does not continue
  from one in the same place, 404 for an unknown shot.
- `POST /api/storyboard/panels/{id}/beats` · `PATCH
  /api/storyboard/beats/{id}` · `DELETE /api/storyboard/beats/{id}` —
  beat CRUD: `action`, `duration_s`, `sort_order`, `shot_size`, `angle`,
  `lens`, `subject_ids`, `camera_motion`, `camera_amplitude`,
  `camera_speed`, `is_cut`, `dialog`, `sound`, `brief`, `prompt`,
  `prompt_locked`, `prompt_source`, and `exchange` (PATCH only: what
  people want when they talk in the beat, for the dialogue stage). Each
  `dialog` line comes back with a server-set `source`: `llm` for a line
  the dialogue stage wrote, else `user` or none. A `PATCH` of `dialog`
  marks new and changed lines `user`. A `PATCH` whose body includes
  `prompt`
  also sets `prompt_locked=1, prompt_source="user"` server-side,
  overriding whatever the caller sent for those two fields. Create routes
  404 if the named parent (storyboard / scene / panel) doesn't exist. `selected_image_id`
  is not settable through the beat `PATCH` — use `POST
  /beats/{id}/select`, which keeps `media.hidden` in sync.
- The scene, panel, and beat `DELETE` routes accept the same
  `?purge_images=true` query flag as the storyboard delete: default
  unhides the affected beats' generated images into the library; with the
  flag
  their media rows are deleted and files moved to the OS trash (same
  shared-reference exceptions). Deleting a panel releases (or purges) all
  of its beats' images first.

Every create returns `{id: int}`; every PATCH on a storyboard/subject/scene
returns `{status: "updated"}`; panel `PATCH`, beat `PATCH`, and the select
route return
the full updated panel/beat row (they have a getter, subjects/scenes don't);
every DELETE returns `{status: "deleted"}`.

### `POST /api/storyboard/beats/{id}/select`
Body: `{image_id: int | null}`. Sets (or, with `null`, clears) a beat's
keeper: the new keeper's `media.hidden` flips to `0`, the previous
keeper's (if any) flips back to `1`. Returns the updated beat row.
**404** if the beat doesn't exist, or `image_id` doesn't belong to it.
(Replaces the pre-reorg `POST /api/storyboard/panels/{id}/select`.)

### `storyboard` WebSocket channel
Bridged from `StoryboardRunner.on_event`. The runner also emits
`folder_created` / `folder_items_changed` through the same callback, but
those go out on the **`folders`** channel, not `storyboard`:

- **`story_progress`** — `{storyboard_id, stage, done, total}`, emitted
  repeatedly within a stage as `POST .../compose` works through its
  scope.
- **`story_stage_complete`** — `{storyboard_id, stage, warnings, ...}`,
  sent once per finished stage. For `stage: "shots"` it also carries
  `template_scenes: [scene_id, ...]` — the ids of scenes that were built
  from a selected `template_id` rather than free-form.
- **`story_complete`** — `{storyboard_id, counts}`, sent once when a
  `POST .../compose` background run finishes every requested stage;
  `counts` maps stage name to the number of scenes/panels/beats it
  produced. Since `compose` returns 202 immediately, this (or
  `story_error`) is the only signal a client gets that the run is
  actually done.
- **`story_error`** — `{storyboard_id, stage, error}`, sent instead of
  `story_complete` if the background run raises, naming the stage it
  failed in.
- **`rewrite_complete`** — `{storyboard_id, shots, beats, kept: [{panel_id,
  reason}], scene_ids, ends_differently, warnings, from: [{scene_id,
  panel_id}], scenes_after}`: how many shots and beat lists were written, what
  was kept and why, and the scene whose ending changed (or `null`). Progress
  comes as `story_progress`, with the stage `replan` first.
- **`rewrite_error`** — `{storyboard_id, error}`, sent instead.
- **`synthesis_progress`** — `{storyboard_id, panel_id, beat_id, done,
  total, prompt_source}`, one per beat as `POST .../synthesize` works
  through
  its scope.
- **`synthesis_complete`** — `{storyboard_id, synthesized, fallback,
  skipped_locked}`, sent once when a `POST .../synthesize` background run
  finishes successfully; counts are per-beat. Since `synthesize` returns
  202 immediately, this
  (or `synthesis_error`) is the only signal a client gets that the run is
  actually done.
- **`synthesis_error`** — `{storyboard_id, error}`, sent instead of
  `synthesis_complete` if the background run raises (e.g. the VLM fails to
  load).
- **`beat_images_changed`** — `{storyboard_id, panel_id, beat_id, files}`,
  sent
  once a ComfyUI job's outputs have been ingested as `beat_images` rows.
  Replaces the pre-reorg `panel_images_changed`.

## Image-to-video (`/api/i2v/*`)

The `I2vRunner` singleton is constructed in the FastAPI lifespan alongside
`ComfyClient`/`StoryboardRunner` and installed via `set_i2v_runner`. It
turns a single library image into a MiniMax H3 I2VA video clip: an idea
expands into a compiled prompt (review-only — nothing is written until the
user generates), then a `ref2v` ComfyUI preset drives the image in as the
first frame. Unlike storyboard clips, generated videos are never hidden —
they're ordinary visible library media, favorited via `media.is_favorite`.

### `POST /api/i2v/prompt`
Body: `{source_path: string, idea: string = "", duration_s: float,
template_id?: string | null}`.
VLM-expands the idea into an I2VA prompt scaled to the requested duration's
beat count; writes nothing. Returns `{prompt: string, warnings: string[]}`
(advisory lint warnings from `lint_i2v_prompt`).
- **400** if `duration_s <= 0`, on `I2vRequestError` (e.g. the source
  path isn't a recognized image), or when `duration_s` doesn't match a
  supplied `template_id`'s fixed duration.
- **404** if `template_id` names a template that doesn't exist. The
  runner re-raises the lookup failure as `I2vRequestError(...) from exc`;
  the route distinguishes this case from the plain 400s above by checking
  `isinstance(exc.__cause__, I2vTemplateError)` on the caught exception,
  not by matching the error message text.
- **502** if the VLM call itself fails (`I2vError` / `VlmError` /
  timeout / runtime error).
- **503** if the i2v runner isn't installed, or no VLM model is available
  to expand with (`I2vUnavailableError` / `VlmSelectError`).

### `POST /api/i2v/lint`
Body: `{prompt: string, duration_s: float, template_id?: string | null}`.
Advisory lint of the prompt
text plus the rewrites that need no model call. When `template_id` is
given, the response's `warnings` also include `lint_against_template`'s
findings (shot count/numbering, cut timing, camera phrasing, spoken-line
counts per shot); an unknown `template_id` adds a single warning and the
text is linted as a single take instead of a 404. Returns
`{warnings: string[], fixes: [{code, message, original, replacement}, ...],
fixed_prompt: string | null}`. `fixes` is the fixable subset of the
warnings — `code` is `camera_phrase` (natural camera wording → the MiniMax
guide's motion vocabulary, e.g. "slowly dollies in" → "pushes in at slow
speed") or `speech_format` (quoted speech → `<speaker> (S1) says:
<d>[English] …</d>`, words verbatim). `fixed_prompt` is the prompt with
every fix applied, `null` when there is nothing to fix. The route never
rewrites on its own; the dialog's **Apply fixes** button opts in. Ambiguous
wording ("moves left": a pan or a truck?) and quotes with no identifiable
speaker stay warnings with no fix. Pure text analysis — needs neither the
i2v runner nor the VLM. **400** if `duration_s <= 0`.

### `POST /api/i2v/batches`
Body: `{source_path, prompt, duration_s, quality: "fast" | "quality", seed,
seed_policy: "fixed" | "increment" | "decrement" | "random", batch_size,
count_per_batch, megapixels = 0.75, short_edge = null, loras = [], idea?, writer?, steps?,
template_id?, category_ids?, writer_id?, draft_prompt?, writer_model?}`.
Batch is how many prompts the run uses and Count how many videos each
renders (`i2v.max_batch_size` / `i2v.max_count_per_batch`, 1..20). Text in
`prompt` is batch 1's prompt; an empty one is written, as are batches 2..N.
Returns `{batch_id, total_videos, next_seed, warnings}`. This replaces the
removed `POST /api/i2v/generate`; a single render is `batch_size = count_per_batch = 1`.
`template_id` is recorded into the clip's `form_state` only — it is not
re-validated against the template library, since the prompt text already
embodies the cadence. The config's `fast_preset_id` or `quality_preset_id`
is used for the requested `quality`.
Output dimensions are derived server-side from the source image's aspect
ratio and `megapixels` (`i2v_compiler.i2v_dims`), or with `short_edge: 768`
(Native 768p, MiniMax H3's canvas: short edge 768, long edge by aspect up to
1344, `i2v_native_dims`; any other value is 400), and written to the
preset's `MS_RESOLUTION` node; a workflow without one keeps its baked-in
resolution. There is no orientation parameter — the source image is the
first frame, so the output ratio always follows it.
`steps` is written to the preset's `MS_STEPS` node **only when `quality`
is `"quality"`** and the workflow binds that title; it is ignored for
`"fast"` (a step-distilled build) and for a quality preset with no
`MS_STEPS`, which keeps its baked-in count.
To stop a job, use the generic `POST /api/comfy/jobs/{job_id}/cancel` with
the returned `job_id` — a queued job is dropped, a running one is
interrupted inside ComfyUI by prompt id; `job_update` → `cancelled` follows
on the `comfy` WS channel.
- **400** if `duration_s <= 0`, `megapixels <= 0`, `steps` is outside
  1–200, `quality` isn't
  `"fast"`/`"quality"`, no preset is configured for the requested quality slot (set one in
  Configuration → Image to Video), or on `I2vRequestError` /
  `BindingError` / `PresetNotFoundError`.
- **502** if ComfyUI rejects the submission (`ComfyError`).
- **503** if the i2v runner isn't installed.

### `GET /api/i2v/templates`
Every template under `data/i2v_templates/`, as
`[{id, name, description, duration_s, look, soundscape_hint, roles,
beats, available, unavailable_reason}, ...]`. `available` is false when
the template's fixed `duration_s` is not one of the configured
`i2v.durations`. A malformed template file is a **500** naming it.

`POST /api/i2v/prompt`, `POST /api/i2v/lint` and `POST /api/i2v/batches`
accept `template_id` (string or null). On `/prompt` an unknown id is
**404** and a `duration_s` that differs from the template's is **400**;
on `/lint` an unknown id adds a warning and lints as a single take; on
`/batches` it is recorded into the clip's `form_state` only.

### `GET /api/i2v/batches`
The runs still going, `[{batch_id, source_path, phase: "writing" | "rendering",
batch, total_batches, queued, total_videos}, ...]`. A run lives in server memory
only; a restart ends it (jobs already submitted stay).

### `POST /api/i2v/batches/{batch_id}/cancel`
Stops the run's prompt writing and cancels its unfinished jobs; returns
`{status: "cancelled"}`. Idempotent for a run that has already ended; **404**
only for an id the server never saw.

### `GET /api/i2v/videos?source_path=&limit=&before_id=`
Without `source_path`, returns a page of **every** clip in the library, newest
first, each in the shape below: `limit` (1..200, default 60) and `before_id`
(only clips with a smaller id) page it, and nothing is pruned on this read.
With `source_path`, `limit` and `before_id` are ignored and the reply is
every clip generated from that source image, newest first:
`[{id, source_path, file_path, prompt_used, idea, seed, duration_s,
quality, width, height, steps, render_s, preset_id, comfy_prompt_id,
created_at, is_favorite, grade, megapixels, loras, form_state}, ...]`. Each row
carries two sets of values. Everything except `form_state` is an
**as-rendered fact** about the clip, written once at ingest and never
changed (`megapixels`/`loras` are `null` for clips ingested before they
were recorded). `form_state` — `{idea, prompt, duration_s, quality,
megapixels, steps, seed, loras, template_id}` — is the **editable copy** the dialog
loads when a clip is clicked and autosaves into; it is always complete:
for a clip that predates the column the server builds it from the facts
(megapixels snapped from `width × height` to the nearest configured
option). `steps` is the step count actually
applied (`null` for Fast renders and presets without `MS_STEPS`);
`render_s` is wall-clock render seconds from the job row (`null` for clips
ingested before it was recorded); `created_at` is UTC with no zone marker.
`is_favorite` joined live from `media.is_favorite`; `grade` is the clip's ✓ `pass` / ✗ `fail` / `null` from its judgment, independent of `is_favorite`. Rows whose backing
media has been deleted from the library are pruned lazily on read —
deleting the *source* image, by contrast, leaves its generated videos in
place (`i2v_videos` has no foreign key to media). Until a Full clean &
rescan is finished (a scan has since walked every configured folder to the
end and brought back every generated file still on disk) they are only left
out, never deleted, so the rescan can bring them back; deleting
`full_clean_incomplete` from the data folder ends that early, once no full
clean is running and no pending ratings file
(`taste_snapshot_before_full_clean.json`) is left. A generated file the
rescan did not find holds the clean back only while the output root it was
under is missing or unreadable: I2V's, `i2v.output_root` or else
`<comfy.output_root>/i2v`, or T2I's. A folder missing *below* a root that
is there (a source image's or a day's) holds nothing back: its files count
as deleted. A root gone for good keeps the clean unfinished (the scan's
`complete` event names it in `unreachable_output`): recreate it (empty is
fine) and run a full clean. Its missing files then count as deleted: each
one the pending snapshot has an entry for (a grade, a view, ★, a category, a
brief) is tombstoned with its lineage, and any other loses its row with no
tombstone. A generated file that is on disk but can't be read or imported
holds the clean back too, however many scans fail on it (the event lists it
in `unreadable_output`): delete it or move it somewhere else (or repair
it), then run a full clean.

### `PATCH /api/i2v/videos/{video_id}`
Merges a partial `form_state` — any of `idea`, `prompt`, `duration_s`,
`quality` (`fast`/`quality`), `megapixels`, `steps` (`null` allowed),
`seed`, `loras` (`[{name, strength}]`), `template_id` (string or `null`)
— into the clip's stored one and
returns the updated row. Only `form_state` is written: the as-rendered
columns are not reachable through this route, so a clip's tile label and
provenance can never be edited into describing a render that didn't
happen. **400** for an empty body, an unknown field, or a bad value (the
message names the field); **404** for an unknown id. Needs neither the
i2v runner nor ComfyUI. Nothing is ever persisted for a render that did
not ingest — there is no draft or pre-ingest record.

### `DELETE /api/i2v/videos/{video_id}`
Deletes one generated clip: its `i2v_videos` row plus its media row (moved
to the OS trash, subject to the usual "still referenced elsewhere" survival
checks). Returns `{status: "deleted"}`. **404** if the video id doesn't
exist. **500** `{code: "trash_failed", message}` when the file could be neither moved
to the trash nor deleted; the rows are kept.

### `GET /api/i2v/output-preview?root=&prefix=`
Where a clip generated right now would land for the given (possibly
unsaved) `i2v.output_root` / `output_prefix` values:
`{path: string | null, error: string | null, warnings: string[]}`. Always
**200** — a bad value is form feedback, not a failed request. `path` is
`null` on error and for a blank `root` (the default layout depends on the
source image). `warnings` is the advisory prefix lint (`%M` without `%H`).

### `GET /api/i2v/config`
Returns the `i2v` config section with defaults filled in:
```json
{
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
  "window": 4,
  "quality_steps_supported": false
}
```
`quality_steps_supported` is computed per request, not stored: `true` when
the configured quality preset's workflow binds `MS_STEPS`. The dialog
disables its Steps selector when it is `false`.
`fast_preset_id`/`quality_preset_id` name a `workflow_presets.id` or
`null` if unset — the frontend's Configuration → Image to Video tab is
where they're picked.

### `i2v` WebSocket channel
- **`i2v_videos_changed`** — `{source_path, files}`, sent once a ComfyUI
  job's outputs have been downloaded and ingested as `i2v_videos` rows.
- **`batch_progress`** — `{batch_id, source_path, phase, batch, total_batches,
  queued, total_videos, warnings}` while a run writes prompts and submits jobs.
- **`batch_done`** — the same fields (with `warnings`), once every job of the
  run has ended.
- **`batch_failed`** — the same fields except `warnings`, plus `error`; what
  was already queued stays queued.
- **`batch_cancelled`** — the same fields except `warnings`, after
  `POST /api/i2v/batches/{id}/cancel`.

## Text-to-image (`/api/t2i/*`)

The `T2iRunner` singleton is constructed in the FastAPI lifespan after the `I2vRunner` and installed via `set_t2i_runner`. It owns caption resolution, prompt generation, server-side batches and image ingest. A batch is a background task: closing the dialog does not stop it. Generated images are ordinary visible library media. See [Text to Image](t2i.md) for the feature guide.

Errors follow the i2v routes: **400** validation, **404** unknown id, **409** a Random batch is already running, **502** ComfyUI/VLM failure, **503** the runner is not running. The image, path and output-preview routes need neither the runner nor ComfyUI.

### `GET /api/t2i/config`
The `t2i` config section with defaults filled in (see `docs/configuration.md`), plus `models` (`[{id, label, has_negative, identity}]`), `aspect_ratios`, `seed_policies`, `seed_max`, `csv` (`{available, total, error}`) and `wildcards` (`{slots, warnings}` — `warnings` lists every rejected list line).

### `GET /api/t2i/captions/meta`
`{total, columns}` for the Filter popover. Each column is `{key, label, type: "choice" | "tags", options: [{value, count}]}`, `{key, label, type: "range", min, max, step}` (the three scores) or `{key, label, type: "int_range", min, max}` (`males`, `females`). Only columns present in the CSV appear.

### `POST /api/t2i/captions/count`
Body: `{filter}`. Returns `{count, total}`. A `filter` may carry `nudity` (any-of), `artistic_quality` / `erotic_score` / `pornographic_score` / `males` / `females` (`{min?, max?}`), `aspect_ratios` (any-of), `clothing_any`, `clothing_none`. **400** on an unknown key or a bad value.

### `POST /api/t2i/captions/random`
Body: `{filter}`. Returns one caption row `{id, caption, aspect_ratio, nudity, artistic_quality, erotic_score, pornographic_score, males, females, clothing}` with its tokens intact. **400** for a bad filter, **404** if nothing matches, **503** if the caption CSV is unavailable. `captions/count` and `captions/meta` answer `0` / empty for an unavailable CSV rather than an error.

### `POST /api/t2i/captions/resolve`
Body: `{caption, seed, model}`. Returns `{resolved_caption, characters: {NAME: {slot: value}}, warnings}`. Pure and deterministic — the same caption and seed always resolve identically. The `characters` depend on the caption text alone, so a different `seed` gives the same ones; `seed` only picks the value of a plain `__TOKEN__` wildcard.

### `POST /api/t2i/prompt`
Body: `{caption, seed, model}`. Resolves the caption, then has the VLM write the model-styled prompt; writes nothing. Returns `{prompt, negative, resolved_caption, warnings}` (`negative` is `null` for models that write none). With no VLM available it returns **200** with the resolved caption as the prompt and a warning.
- **400** for an empty caption or unknown model.
- **502** when the VLM call fails or times out.

### `POST /api/t2i/batches`
Body: `{mode: "manual" | "random", model, preset_id, megapixels, seed, seed_policy: "fixed" | "increment" | "decrement" | "random", batch_size = 1, count_per_batch = 1, loras: [{name, strength}], caption?, prompt?, negative?, aspect_ratio?, filter?}`. `caption`, `prompt`, `negative` and `aspect_ratio` are Manual fields; `filter` is a Random field. A Random request decides its **first batch** from those fields (every later batch rolls a caption and writes its prompt): a non-blank `prompt` (with an `aspect_ratio`, and optionally a `caption` and `negative`) is rendered as it stands, with no caption drawn and no prompt written for it; with no prompt, a non-blank `caption` (with an `aspect_ratio`) has a prompt written for **that** caption and no caption is drawn for it; with neither (blank counts as absent) the server rolls a caption as for every other batch. A prompt wins over a caption. The dialog sends whatever its Prompt and Caption boxes hold, so the same boxes always give the same run. Returns `{batch_id, total_images, warnings}` and starts a background task.
- **400** with a named reason for: unknown model; missing or non-`t2i` workflow; LoRAs against a workflow with no `MS_LORA_STACK`; `count_per_batch > 1` with a Fixed seed; Manual with `batch_size != 1`; counts above the configured limits; Manual with an empty prompt or an unsupported aspect ratio; a Random request that names a prompt or a caption but carries an unsupported aspect ratio; Random whose filter matches nothing; a configured `output_root` that is not a directory; a seed outside `0..2147483647`; non-positive `megapixels`.
- **409** `random_batch_active` when a Random batch is already running.
- **502** if ComfyUI rejects the job at submit time.
`warnings` carries non-fatal notes (e.g. a negative dropped because the workflow has no `MS_NEGATIVE`: one the user typed for a Manual run or a Random first step, or one the model writes for a drawn step).

### `GET /api/t2i/batches`
Active batches: `[{batch_id, mode, state: "prompting" | "rendering", total_steps, step, images_total, images_done, images_failed, seed, next_seed, started_at}]`. `seed` is the seed of the image being rendered (the first one not yet accounted for), and the next unused seed once all are; `next_seed` is the *planned* next unused seed from the moment the batch starts (a fresh random one under Randomize; `null` only when the seed range ran out). `step` is the batch **on show** — `{step, total_steps, caption, aspect_ratio, seed, prompt, negative, warnings}` — or `null` until the first prompt is written. The dialog uses it to reattach after a reload.

### `POST /api/t2i/batches/{batch_id}/cancel`
Cancels the batch's task (including an in-flight VLM call) and every unfinished job. Returns `{status: "cancelled"}`; idempotent for a batch that already finished. **404** for an id the server has never seen.

### `GET /api/t2i/images?limit=60&before_id=`
Generated images, newest first, each with a **complete** `form_state`: `{id, file_path, file_name, batch_id, model, preset_id, caption, prompt_used, negative_used, seed, prompt_seed, width, height, megapixels, aspect_ratio, loras, render_s, comfy_prompt_id, created_at, is_favorite, grade, form_state}`. `grade` is the image's ✓ `pass` / ✗ `fail` / `null` from its judgment, independent of `is_favorite`. Rows whose media is gone are pruned — until a Full clean & rescan is finished (every configured folder walked and every generated file still on disk back) they are only left out, as for `GET /api/i2v/videos` (deleting `full_clean_incomplete` ends that only when no full clean is running and no pending ratings file is left; an image the rescan did not find holds the clean back only while the output root it was under — T2I's, `t2i.output_root` or else `<comfy.output_root>/t2i`, or I2V's — is missing or unreadable, and a missing dated folder below a root that is there holds nothing back; a root gone for good: recreate it, empty, and run a full clean — its missing images are then tombstoned with their lineage when the pending snapshot has an entry for them, and the rest lose their rows with no tombstone; an image on disk that can't be read or imported holds the clean back too, listed in the scan's `unreadable_output`: delete it or move it somewhere else (or repair it), then run a full clean).

### `PATCH /api/t2i/images/{image_id}`
Autosaves the dialog's form into one image's editable `form_state`. Partial: send only what changed. The as-rendered columns are not reachable from here. **400** for an unknown field or a bad value (the message names the field); **404** for an unknown id.

### `DELETE /api/t2i/images/{image_id}`
Deletes the `t2i_images` row plus its media row (the file goes to the OS trash). Returns `{status: "deleted"}`. **404** for an unknown id. **500** `{code: "trash_failed", message}` when the file could be neither moved to the trash nor deleted; the rows are kept.

### `GET /api/t2i/paths`
Native paths of every T2I image still in the library, for the smart-folder rule *Generated with T2I*.

### `GET /api/t2i/output-preview?root=&prefix=`
Where an image generated now would land for the given (possibly unsaved) `output_root` / `output_prefix`: `{path, error, warnings}`. Always **200**; `path` is `null` on error. A blank `root` previews the default location, `<comfy.output_root>/t2i`.

### `t2i` WebSocket channel
- **`batch_started`** — `{batch_id, mode, total_steps, total_images}`.
- **`batch_step`** — `{batch_id, step, total_steps, caption, aspect_ratio, seed, prompt, negative, warnings}`; the batch **on show**, which fills the dialog's Caption, Prompt and Aspect boxes. It is the batch being rendered: sent when batch 1's prompt is written, then again as each batch's images are all accounted for and the next one takes over. A prompt written ahead of the render (all of them with the VLM unloaded for the render, the next one otherwise) waits and is shown when its turn comes. `seed` here is the batch's first image's seed.
- **`batch_progress`** — `{batch_id, phase: "prompting" | "rendering", images_done, images_failed, images_total, seed, next_seed, last_error?}`; sent at the start, when the phase flips, and after every image. `seed` is the seed of the image being rendered now and moves on after each image (the dialog's Seed box follows it); `next_seed` is the planned seed after the run.
- **`batch_complete`** / **`batch_cancelled`** — `{batch_id, images_done, images_failed, images_total, images_cancelled, next_seed}`; exactly one terminal event per batch.
- **`batch_error`** — the same counters plus `error` (and `last_error` when a job failed earlier). A failed submit cancels the batch's unfinished jobs first.
- **`t2i_images_changed`** — `{batch_id, files}`, sent once a job's outputs have been ingested as `t2i_images` rows.

Per-job progress reuses the `comfy` channel (`job_update`, `job_progress`).
