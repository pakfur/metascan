---
paths:
  - "frontend/src/components/storyboard/**"
  - "frontend/src/views/StoryboardView.vue"
  - "frontend/src/stores/storyboard.ts"
  - "frontend/src/api/storyboard.ts"
  - "frontend/src/types/storyboard.ts"
  - "frontend/src/utils/storyboard*.ts"
---

# Storyboard authoring UI (frontend)

Moved out of the root CLAUDE.md so it loads only when you work with the files above;
the root CLAUDE.md still applies.

- **`stores/storyboard.ts` correlates ComfyUI jobs to panels/beats
  client-side.** `refreshActiveJobs()` rebuilds `jobToPanel` and
  `jobToBeat` from `GET /api/comfy/jobs`
  (`comfyApi.listJobs('queued'|'running', 1000)`) filtered to the current
  tree's panel ids and beat ids — this is what survives a page reload
  mid-generation, since there's no other durable client record of
  in-flight jobs. Live
  updates then come off the `comfy` WS channel: `job_update` moves a panel
  in/out of `panelJobState` (`done`/`cancelled` clears it), `job_progress`
  sets `{state: 'running', value, max}`; `job_outputs` is ignored on this
  channel — image ingestion is signaled separately. The `storyboard` channel
  drives refreshes: `beat_images_changed` and `synthesis_complete` both
  trigger a full `refresh()` (no per-panel GET exists, and refresh preserves
  selection), `synthesis_progress` updates the running counter in place, and
  `synthesis_error` surfaces the message without refetching. Both handlers
  drop events whose `storyboard_id` doesn't match the loaded `tree.value.id`
  — necessary because `attachWs()` is called from `StoryboardView`'s
  `<script setup>` on every mount (no module-level "already attached"
  guard), so switching boards must not let a stale board's events leak in.
  Keeper selection always goes through `selectImage(beatId, …)` →
  `POST /api/storyboard/beats/{id}/select` — never
  `PATCH /api/storyboard/beats/{id}`,
  which has no concept of `beat_images` and cannot flip `media.hidden` on
  the old/new keeper. (No UI calls `selectImage` since the video-only UX
  pass removed the keeper strip; the rule binds any reintroduction.)
- **Storyboard UX is video-only (2026-08-20).** All image-generation UX
  was removed from the frontend: the "Generate all" / per-beat Reroll /
  Re-synth buttons, the per-beat prompt editor (+ `BeatPromptDialog.vue`,
  deleted), the candidates/keeper strip and keeper thumbnails, the Image LoRAs editor, the subject LoRA name/strength inputs,
  and the create/settings dialog fields that only fed the image path
  (target model, stills preset, batch size, style block, negative, image
  name prefix — verified: `generate_video` reads `base_seed` but not
  `negative`/`style_block`). `PresetRegistrationDialog.vue` registers
  `ref2v` only. This was strictly a frontend pass: the backend endpoints
  (`/synthesize`, `generate()`, `/beats/{id}/select`), the store actions,
  and the DB columns all remain — `StoryboardLanding.vue` silently
  sends a default `target_model` because the column is NOT NULL, and the
  `DeleteImagesDialog.vue` purge/keep flows are kept because legacy
  boards still hold generated images the delete cascades must handle.
- **The address names the shot** (`/storyboard/3?shot=12`, a panel id). `StoryboardView`
  keeps it and `store.selectedPanelId` in step with `router.replace`, so Back leaves the
  storyboard instead of stepping through shots. `load(id, shot)` picks that shot, else the
  last one seen on this board (`localStorage`), else the first; a dead id is corrected.
  Link to a shot with that query; never set the selection from outside.
- **The film view** (`FilmView.vue`): `StoryList` left; `FilmMonitor`, `FilmTakes` and
  `FilmTimeline` on top; the shot editor below a divider (`metascan.storyboard.filmHeight.v1`).
  There is ONE selection, `store.selectedPanelId`. `stores/film.ts` holds the playhead: the
  selected shot plus `atTime` in its clip. Move it only through `pick` / `step` / `seek` /
  `advance`; they count `jumps`, which is what tells the monitor to seek. Scrubbing moves the
  playhead alone, and the selection follows on release (`followPlayhead`).
  *Playback:* what plays, and up to which second, comes from `GET /{id}/playback`, never from
  the takes. Two `<video>` elements: the next clip is loaded in the hidden one, and `show()`
  swaps them with a `sync` watcher so the cut costs no frame. It cuts 0.03 s early: at 60 Hz a later
  cut lets a frame through that Export film leaves out. Frame timing cannot be judged in a hidden
  browser pane (about 1 frame a second); use a headless browser.
  *Keys:* Space plays, left / right change shot; never while typing, with a modifier, or with
  a dialog over the timeline (`covered()`). Space on a button presses it, except inside `data-space-plays`.
  *State:* `store.shotStatus` (`busy` or the server's `film.state`) is the only source of the
  dots, stripes and counts; `shotErrors` (this tab only) holds why a render failed.
  *Order:* drag and Alt + up / down both end in `store.setOrder`, which shows the new order at
  once: the list puts the focus back on the next tick. *Delete:* a shot with no files goes
  through `deleteWithUndo`: the server is told when the Undo message closes, so every action
  that sends an order or adds a shot awaits `settleDelete` first.
- **Filming starts in two places only**: `UpdateFilmDialog.vue` (asks the server for the
  film plan; shots with the user's own older prompt start unticked) and "New take" / "Film
  this shot" (`store.filmShot`, `again`). Both go through `store.updateFilm`.
- **The list** (`GET /api/storyboard`, `film.board_card`) carries `shots`, `filmed`,
  `out_of_date`, `cover` and `edited_at`, newest edit first. It has its own `listLoading`
  / `listError`: the board switcher loads it while a board is open.
- **Shots are numbered through the whole board** (`store.shotNumbers`, on the server
  `clip_joins.shot_numbers`), never per scene, and a user never sees a panel id. The
  numbers in the writer's prompts stay per scene: that is all the model sees.
- **What an edit leaves out of date comes from the server, never from the editor.**
  `GET /api/storyboard/{id}` flags it (`beats_stale`, `prompt_stale`, `rewrite_due`,
  `videos[].stale`; `core/storyboard_plan.py`, and `panel.film`, `core/storyboard_film.py`), but PATCH answers do not, so every
  edit action calls `refreshFlagsSoon()` (a debounced `refresh()`); a new edit action
  must too. A new field a stage reads goes into the fingerprint there, not into the UI.
  `utils/storyboardDeps.ts` holds only the two edits that must be ASKED about: a beat's
  `exchange` (Rewrite the dialogue, in `FilmTakes.vue`) and a template scene or a changed template
  (Rebuild the shots, in `SceneEditor.vue`). Every re-beat
  sends `dialogue` too. `rewrite_complete` fills `rewriteResult`, shown by
  `StoryMessage.vue` (what was rewritten or kept, Undo, the scenes after, "Rewrite them too"). Undo uses the
  scene's `plan_version` from the last tree. `updateFilm` sends `confirm: true` only for
  a prompt of the user's own that they agreed to film. A premise or arc edit sets
  `scene.story_changed`; `StoryPage.vue` offers Undo (`story_undo`) or `FollowStoryDialog.vue`,
  where an unticked scene is left as it is (`leaveScenes`) and loses the mark.
- **The Story page** (`StoryPage.vue`, `?view=story`): premise, title, length, aspect ratio, look,
  arc, `CastCard`s. Without a `view` in the address a board with scenes opens on the film, one
  without on its story; the page sets `view=story` when it starts writing, or the first scene
  would switch it. A run it started ends in the film; a stopped one (`story.stage` null) stays.
  `write()` awaits the premise's PATCH, since the run reads it from the database. Rebuild asks
  with the server's own sentence (`askFirst`). `AdvancedDialog.vue` saves each field on change
  and shows its own errors: the page's bar is under it.
- **The editor under the film** is `SceneEditor` while `store.openScene` is set, else
  `ShotEditor` with a `BeatRow` per beat. Every edit saves on leaving the field; there is
  no Save button. All seven camera settings (`utils/camera.ts`) stay visible on every beat;
  How far and Speed are off while the camera is still. "Your text is kept" shows the
  server's `panel.own_text`; a click calls `handBack` (`POST /panels/{id}/hand-back`).
  A beat rewritten during an edit has a new id: `patchBeatFields` then rolls back and shows
  the lost text in the error bar. Compiling is never a button.
- **`FilmTakes.vue` shows one note at a time and offers, never acts, when a continued shot
  does not match the shot before it** (`panel.join`: `new_framing`, `new_place`, `previous_framing`,
  `framing`, `conflict`): "Open on the same
  framing" (`store.matchFraming`); "Rewrite…" on the shot writes a continuation. Another place or time cuts by design: no offer.
  This notice replaces the `beats_stale` one while both apply. `join.rebeat`
  (`take` / `plan`) says that a render writes the beats again first; the server
  leaves `conflict` and `first_action` out then, since they judge the old beat.
