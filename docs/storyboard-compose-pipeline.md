# The Storyboard Compose Pipeline

[← Back to README](../README.md)

How a one-paragraph premise becomes a fully specified tree of scenes, shots,
beats and dialogue. This documents the **compose** path only — everything that happens between
pressing **Write the story** and having a storyboard tree ready for video-prompt
compilation. Downstream stages (H3 compile, video generation) are covered at the
end only as far as their inputs connect.

**Code map**

| Concern | Where |
|---|---|
| Stage orchestration, VLM calls, DB writes | `metascan/core/storyboard_runner.py` — `compose_story` → `_compose_locked` → `_run_stage` |
| Grammars, validators, lints, prompt builders (pure, no I/O) | `metascan/core/storyboard_story.py` |
| System prompts (hot-reloaded YAML) | `data/meta_prompt.yml` — `STORY_OUTLINE_SYSTEM`, `STORY_SCENES_SYSTEM`, `STORY_SHOTS_SYSTEM`, `STORY_BEATS_SYSTEM`, `STORY_DIALOGUE_SYSTEM` |
| Dialogue: grammar, checks, fitting lines to seconds (pure) | `metascan/core/storyboard_dialogue.py` |
| What each call is told of the film around it (pure) | `metascan/core/storyboard_context.py` |
| Shot-duration cap per video dialect | `metascan/core/video_targets.py` — `shot_cap()` |
| HTTP entry point | `POST /api/storyboard/{id}/compose` (`backend/api/storyboard.py`) |
| UI entry point | `StoryPage.vue` (the Story page) |

## Pipeline at a glance

```mermaid
flowchart TD
    P["Premise\nstoryboards.source_text"] --> O
    R["Subject roster\nstoryboard_subjects"] --> O
    SC["story_scale\nor shot_count"] --> O
    O["Stage 1 — OUTLINE\n1 VLM call\n(+ 1 per undescribed picture)"] --> OJ["storyboards.outline JSON\npeople, arc, every shot\n+ pacing + new subjects"]
    OJ --> S["Stage 2 — SCENES\n1 VLM call"]
    S --> SR["scenes rows\nstory_shots, charges, setting"]
    SR --> SH["Stage 3 — SHOTS\n1 VLM call per scene\nin story order"]
    OJ --> SH
    PG["Pacing table ×\nshot_cap(video_target) ×\nstory_scale"] --> SH
    SH --> PN["panels rows\naction, duration_s, subtext, end_state, is_turn"]
    PN --> B["Stage 4 — BEATS\n1 VLM call per shot\nsequential in scene, parallel across scenes"]
    OJ --> B
    SR --> B
    R --> B
    B --> BR["beats rows\naction, camera, subjects, exchange, sound"]
    BR --> D["Stage 5 — DIALOGUE\n1 VLM call per scene\nin story order"]
    P --> SH
    P --> B
    P --> D
    D --> DL["beats.dialog\nlines fitted to each beat's seconds"]
    DL --> C["→ compile_video / generate_video\n(out of scope here)"]
```

Each stage is one grammar-constrained VLM conversation per unit of work. The
stages are strictly ordered — every stage after outline refuses to run without
`storyboards.outline` — but the API takes any *subset* of
`("outline", "scenes", "shots", "beats", "dialogue")`, so you can rebuild just the shots of
one scene, or just the beats of three panels, without touching the rest.

---

## Entry point: the compose request

**Inputs**

| Element | Description |
|---|---|
| `stages` | Subset of `outline` / `scenes` / `shots` / `beats` / `dialogue`. Write the story and Rebuild the story send all five; the scene editor sends the last three for one scene. Always run in canonical order regardless of request order. |
| `scene_ids` | Optional filter for the **shots**, **beats** and **dialogue** stages — only these scenes. `null` = all scenes. |
| `panel_ids` | Optional filter for the **beats** and **dialogue** stages — only these shots. `null` = all shots. |
| `confirm` | The destructive-recompose acknowledgment. Doubles as the **purge** flag: a confirmed recompose deletes the destroyed subtree's generated media (files go to the OS trash), instead of releasing it into the library. |
| `storyboards.source_text` | The premise. Edited on the Story page, which saves it before writing. |
| `storyboards.story_scale`, `storyboards.shot_count` | `short` / `standard` / `extended`, or an exact number of shots (2 to 24). Edited on the Story page; take effect when the story is written or rebuilt. |

**What happens.** The route calls `check_compose_gates` synchronously *before*
creating the 202 fire-and-forget task, so gate failures are real HTTP errors,
not WebSocket surprises:

- `outline` requested but `source_text` empty → 400 (no premise).
- `outline` requested and an outline already exists → 409 `confirm_required`.
- `scenes` requested and scenes exist → 409 (rebuilding destroys panel identity).
- `shots` requested and any target scene already has panels → 409.
- `beats` requested and any target panel's beats have generated images, a
  locked (hand-edited) prompt or a dialogue line the user wrote → 409.
- `dialogue` never asks: it replaces only its own lines.

The dialog answers a 409 with an inline warning banner; **Continue** re-posts
with `confirm=true`, which both bypasses the gate and arms the purge.

The whole run holds `StoryboardRunner._synth_lock` (mutually exclusive with
synthesis and with `generate()`'s VLM-unload path), ensures the VLM subprocess
is started, and sizes an `asyncio.Semaphore` from the active model's
`parallel_slots` so concurrent stage calls match `llama-server`'s `--parallel`.

**Output.** Per-stage `story_progress` (`{stage, done, total}`) and
`story_stage_complete` (`{stage, warnings}`) events on the `storyboard` WS
channel, then exactly one of `story_complete` (`{counts}`) or `story_error`
(`{stage, error}` — stamped with the stage that actually failed).

---

## Shared machinery (applies to every stage)

**Grammar-constrained generation.** Every call passes a GBNF grammar built in
`storyboard_story.py` from the enum constants, so the model *cannot* emit a
malformed shape or an out-of-vocabulary enum token. Grammars live in Python
(not YAML) because they're derived from the same constants the validators use.

**`generate_validated` — the retry ladder.** Each unit of work is:

1. One VLM call → run the stage's **validator**. A `StoryError` (unparseable /
   structurally empty response) gets exactly **one blind retry**.
2. If the stage has a **cinematic lint**, run it. Violations trigger exactly
   **one targeted re-roll**: the violation strings are appended verbatim to the
   user prompt ("Your previous response violated these rules — regenerate the
   full JSON, fixing each: …"). Small models correct well against specific
   complaints.
3. Whatever violations survive the re-roll are returned as **warnings** — style
   rules never hard-fail a stage. They surface in `story_stage_complete`.

**Truncation salvage.** Array-shaped responses parse through `_loads_array`:
if generation was cut off at `max_tokens` mid-element, it walks back to the
last complete element boundary and closes the array — recovering everything the
model finished rather than failing the stage.

**The story context.** Every shots, beats, dialogue and rewrite call is told the
film around the step it writes (`metascan/core/storyboard_context.py`):

| Block | What it holds |
|---|---|
| STORY | The premise (it wins over the outline), logline, tone, and the whole arc with its ending |
| SUBJECTS / CHARACTERS | How each person looks and sounds, their role, what they want, and their manner |
| HOW THIS FILM TALKS | The outline's `speech` |
| STORY SO FAR | One line per earlier shot of the whole film, the lines said in it (beats and dialogue), and how the last one ends |
| NEXT | What comes after this step, "to lead towards, never to show" (a rewrite is not told this) |

The blocks share about 2,500 tokens, since the smaller models serve about 8,000 per
call. On a long film the oldest shots are shortened first, then lose their lines, then
people who are not in the shot get one sentence of looks, then the oldest shots go.
The premise, the arc, the shot before and the shot after are never cut.

**Length.** `storyboards.story_scale`, or an exact `storyboards.shot_count` (2 to 24),
which decides over it:

| | short | standard | extended |
|---|---|---|---|
| **Shots in the film plan** | 4–6 | 8–12 | 16–24 |
| Arc entries (grammar cap) | 2–4 | 2–7 | 2–12 |
| Scenes (grammar cap) | up to 4 | up to 8 | up to 12 |
| max_tokens (outline) | 2800 | 3800 | 5600 |

The plan's shot count is in the grammar, so the model cannot write more or fewer.
Beats do not scale: the clip cap bounds them.

**The pacing table.** `storyboards.pacing` (chosen by the outline stage, one of
`contemplative` / `standard` / `propulsive`) drives ASL-derived numbers for the
shots and beats prompts via `pacing_guidance`:

| pacing | shot duration | shots/scene (pre-scale) | beats/shot | beat ASL |
|---|---|---|---|---|
| contemplative | 10–15 s | 1–3 | 1–3 | ~7 s |
| standard | 8–15 s | 2–4 | 2–4 | ~4.5 s |
| propulsive | 6–12 s | 3–6 | 3–5 | ~2.5 s |

Shot duration is clamped to `shot_cap(video_target)` — 15 s for MiniMax H3 —
the one deliberate coupling between story composition and the video dialect:
compose must not write shots the compiler can't render as a single clip.

---

## Stage 1 — Outline

*One VLM call per storyboard. `temperature=0.7`, `timeout=600 s`.*

### Inputs

| Element | Description |
|---|---|
| `storyboards.source_text` | The premise, verbatim. Setting, named subjects, central action, and stated resolution are declared fixed; the model may invent only where the premise leaves gaps. |
| Subject roster | Existing `storyboard_subjects` rows as `- name: description` lines. The prompt orders names reused **verbatim**, never re-described — so user-authored subjects keep their identity. |
| `story_scale` / `shot_count` | How many shots to plan; also the arc cap, the token budget and an arc-length hint. |
| `STORY_OUTLINE_SYSTEM` | The writer and director who plans the whole film before anything is made. |
| `outline_grammar(scale, count)` | Forces the exact JSON object shape, the number of shots and the `pacing` / arc-stage enums. |

**Pictures first.** A subject with a reference picture and no description is described
from the picture before the outline is written, one call each; without that the story
would be written about a bare name. Only an empty description is filled in, and an empty
voice of a character. A message names who was described and offers **Undo**. A picture
that cannot be described stops nothing.

### What the stage does

A single call plans the whole film: a logline, a tone, a **pacing** choice, a **subject
roster** (each a dense visual description plus an optional voice), the **people** (role,
wants, manner), how the film talks (`speech`), the **arc** (an ordered subset of
`setup → rising → turn → climax → resolution`, each with a summary), and **every shot in
order**: its arc stage, what `happens`, `because` of what, what it `changes`, what any
`talk` is about, and its `seconds`. `speech` names the film's language first. `talk` is only
for words said aloud: a look or a silence belongs in `happens`.

The validator requires logline, tone, and a non-empty arc; it defaults a
missing/invalid duration to 90 s and an invalid pacing to `standard`, and drops
malformed subjects/arc entries rather than failing. `lint_outline` (one targeted
re-roll) looks for open choices in the subjects' descriptions (below) and checks the
plan: every shot after the first has a cause; every shot changes something, and does not
only repeat what happens; no two shots tell the same event; exactly one shot is the turn
when the arc has one; the last shot belongs to the last stage of the arc. Code then keeps
each length between 5 s and the clip cap (`settle_plan`); the film's length is their sum.
When an English premise never names the language in `speech`, code writes English there
(`settle_language`): the model likes to take one from the characters' names.
One of the user's characters who is in no planned shot is named in a message, not
retried.

**Open choices and speech without words.** Two habits of language models give odd
video, so every stage looks for them (`metascan/core/storyboard_wording.py`), and
the video-prompt compiler warns about any that are left or were typed by hand:

- "A couch or a seat": the video model may show both, or something in between. A
  negated "or" ("does not blink or shift") is fine.
- Somebody "speaks", "whispers" or has a voice, but there is no line: the video
  model makes up speech. "Without speaking" and "about to speak" are fine.

### Outputs

| Element | Description |
|---|---|
| `storyboards.outline` | The validated outline as a JSON blob — the **context document every later stage receives**. |
| `storyboards.pacing` | Copied out of the outline for direct DB access. |
| New `storyboard_subjects` rows | Any outline subject whose name isn't already in the roster (case-insensitive) is created with its description and voice. **Existing rows win** — the model never overwrites a user's subject description. |
| `counts.outline = 1` | |

---

## Stage 2 — Scenes

*One VLM call per storyboard. `temperature=0.7`, `timeout=300 s`.*

### Inputs

| Element | Description |
|---|---|
| `storyboards.outline` | The full outline JSON, verbatim in the user prompt. (Stages 2–4 all fail fast with "needs an outline first" if it's missing.) |
| Outline `shots` | The film plan, numbered. The answer says which shot each scene starts with (`first_shot`). |
| Outline `arc` | Drives the charge lint for an outline without a plan. |
| `story_scale` / `shot_count` | Scene-count grammar cap + token budget. |
| `STORY_SCENES_SYSTEM` | Persona: break the outline into scenes with no gaps in arc coverage. |
| `scenes_grammar(scale, planned)` | Object shape, arc-stage enum, charge range `-5..5`. |

### What the stage does

One call emits the scene list. A scene is a single continuous location and
time — moving elsewhere or skipping forward starts a new scene. Each carries a
slate-label **name**, visual **setting** (what a camera would see), optional
`location` / `time_of_day` / `mood` / `lighting`
(genuinely-unknown fields stay null rather than guessed), and its dramatic
bookkeeping: its run of the planned shots (`scenes.story_shots`, which also gives
**`arc_beats`**, the arc stages inside it) and **`charge_in` / `charge_out`** (the story's emotional value from the
protagonist's POV, −5..+5, as the scene opens and closes).

`lint_scene_charges` then enforces the dramatic geometry, with one targeted
re-roll:

- With a plan, the scenes start in order, the first one with shot 1. After the re-roll,
  `assign_shots` settles it in code: every planned shot lands in exactly one scene.
- Without a plan, the scenes' `arc_beats`, concatenated in scene order, must equal the outline
  arc exactly — every arc entry in exactly one scene, in order, no gaps.
- The charge chain must be continuous (each scene's `charge_in` = previous
  scene's `charge_out`) and no scene may have missing charges.
- The scene containing `turn` must have the largest charge swing of any scene.
- The story must not end on the same charge polarity it opened on.
- No open choice in a scene's setting or lighting.

### Outputs

| Element | Description |
|---|---|
| New `scenes` rows | Via `replace_storyboard_scenes` — the **old scene tree is destroyed** (panels, beats, beat images cascade away). On a confirmed recompose the destroyed tree's generated media rows are purged and the files moved to the OS trash; unconfirmed (no gate fired) they're released back into the library. |
| `counts.scenes` | Number of scenes written. |
| Warnings | Any lint violations that survived the re-roll. |

---

## Stage 3 — Shots

*One VLM call per target scene (8 planned shots at most per call), one scene after another
in story order, since each reads how the one before it ends. `temperature=0.6`,
`timeout=300 s`.*

### Inputs (per scene call)

| Element | Description |
|---|---|
| The story context | Story, people, how the film talks, the story so far, what comes after the scene. |
| The scene row | Name, setting/location, mood, lighting, time_of_day, its `arc_beats`, and its charge_in/charge_out. |
| Its planned shots | `scenes.story_shots`: one entry comes back for each. Number, length and the turn are set by the plan; the model writes `action`, `subtext` and `end_state`. |
| `pacing_guidance(pacing, shot_cap, scale)` | Only for a scene without a plan (added by hand, or from an older outline): "Produce between N and M shots, each lasting between X and Y seconds". |
| `is_turn_scene` | Without a plan: exactly one shot must set `is_turn=true` in the turn scene; every shot false otherwise. |
| `STORY_SHOTS_SYSTEM`, `shots_grammar(scale, planned)` | Cinematographer persona; with a plan, exactly that many shots. |

**The plan belongs to the shot.** Each shot keeps the entry it was written for
(`panels.story_shot`), so it survives reordering, moving and merging. It is dropped when
the shot's action changes, by hand or by a rewrite, since its reasons are for the old
text; Undo brings it back. **Rebuild the shots** starts from the shots the scene has now:
their number, order and entries, with an edited shot standing in as its own text.

### What the stage does

The model breaks the scene into shots — each a single continuous camera setup
("one take"). Per shot: **`action`** (one or two sentences of what is *visibly*
happening, exact roster names, no internal narration), **`duration_s`**,
**`subtext`** (one sentence of what the shot *means but does not show* — must
differ from the action), **`end_state`** (who is where, their posture, what they
hold and what still moves as the shot ends; the next shot starts there), and
**`is_turn`**. Framing and who's on screen are
explicitly deferred to the beats stage.

`lint_shots` (one targeted re-roll): the turn scene must mark exactly one shot
`is_turn`; every shot needs a non-empty subtext that doesn't restate its
action, and an `end_state`; no shot may repeat an earlier shot's action or leave
an open choice. After validation the runner zeroes `is_turn` on every shot of
non-turn scenes regardless of what the model said.

### Outputs

| Element | Description |
|---|---|
| New `panels` rows | Via `replace_scene_panels` per scene — the scene's **old panels (and their beats, images, and clips) are destroyed**, with the same confirmed-purge / unconfirmed-release semantics as scenes. `duration_s` falls back to 12 s if missing/invalid. |
| `counts.shots` | Total panels created across target scenes. |
| Warnings | Surviving lint violations, accumulated across scenes. |

---

## Stage 4 — Beats

*One VLM call per target shot — **sequential within a scene** (each call sees
the previous shot's ending for continuity), parallel across scenes.
`temperature=0.6`, `max_tokens=1600`, `timeout=300 s`. Deliberately unscaled.*

### Inputs (per shot call)

| Element | Description |
|---|---|
| The story context | Story, people, how the film talks, every earlier shot with its lines, and the next shot. |
| The plan's reasons | Why the shot happens, what it changes and what any talk is about (`panels.story_shot`). |
| Scene context | Name, setting, time_of_day, lighting, mood. |
| The panel | Its `action`, `subtext`, `end_state` (what the last beat must arrive at), `duration_s` (the target the beats must sum to), and `is_turn` (adds the "reserve the tightest framing for the turn beat" directive). |
| Continuity state | For the scene's first shot: an "establish the space wide (WS/EWS)" directive. For later shots: the previous shot's `action` and `end_state` plus a framing summary of its last beat (`describe_beat_framing` — shot size, angle, lens, composition, light). Skipped panels (when `panel_ids` filters) still contribute their existing beats to this chain. The last two shot sizes also carry into the lint so "same size three beats running" is caught **across shot boundaries**. |
| Subject roster | Assigned per beat by exact name; also the lookup table for dialog speakers. |
| `pacing_guidance` | "Produce N to M beats of roughly K seconds each" — the pacing row's beat numbers, fewer for a short shot (5 s holds 2). |
| `STORY_BEATS_SYSTEM`, `BEATS_GRAMMAR` | Director persona; the largest grammar — a 2–6-element array where every camera field is enum-locked. |

### What the stage does

Each shot is decomposed into beats — sequential moments inside one continuous
take. Downstream, **a beat marked `is_cut` opens a new H3 `[Shot n]` section,
and uncut beats continue the running one** with in-shot times. Per beat the model commits to:

- **`action`** — exactly one concrete visible event, plus **`reveals`** (what
  this beat shows that the previous didn't) and **`emotional_intent`** (visible
  physical evidence, never an emotion label). `reveals` and `movement_motivation` make
  the model justify the beat and the camera move; they are checked, not stored.
- **Framing** — `shot_size` / `angle` / `lens` / `light_quality`, each from a fixed vocabulary or null.
- **`subjects`** — roster names visibly in frame, most important first.
- **Camera** — `camera_motion` (20-value vocabulary) with `camera_amplitude` /
  `camera_speed` / `movement_motivation`; `is_cut` marks an internal setup
  change (never on beat 1).
- **Sound & exchange** — a diegetic `sound` phrase, and, where people talk, an
  `exchange`: who speaks and what each wants. The words come from stage 5.

The validator maps subject names to `subject_ids` (unknown names dropped with a
warning, never invented ids), maps dialog speakers the same way, coerces any
out-of-enum camera value to null, and clears amplitude/speed/motivation when
motion is null or `static`. Then **`rescale_beat_durations`** proportionally
fits the beats' duration sum to the panel's `duration_s` whenever it's off by
more than ±25% — arithmetic is always code-side, never re-prompted.

`lint_beats` (one targeted re-roll): never the same `shot_size` three beats
running; a scene-opening shot's first beat must be WS/EWS; any non-static
motion needs a `movement_motivation`; every beat needs a non-empty `reveals`;
a turn shot's tightest framing must not land on beat 1; no beat may repeat an
action from this shot or the ones before it in the scene; no open choices; a beat
that says someone speaks needs an `exchange`, and so does at least one beat of a shot that
the plan gives `talk`.

### Outputs

| Element | Description |
|---|---|
| New `beats` rows | Via `replace_panel_beats` per shot — beat-scoped: the shot's old beats (and their generated images, on a confirmed purge) are destroyed, but the shot's `panel_videos` clips survive, which is the point of panel scoping. Dialog is stored as a JSON array column; `prompt_locked`/`prompt_source` start clear. |
| `counts.beats` | Total beats across target shots. |
| Warnings | Surviving lint violations, prefixed `panel <id>:`. |

---

## Stage 5 — Dialogue

*One VLM call per scene, one after another in story order, so each call sees the
lines spoken before it. Skipped for template-built scenes, which fill their own
dialogue slots, unless `panel_ids` names their shots.*

### Inputs (per scene call)

| Element | Description |
|---|---|
| The story context | Story, the characters with their wants and manner, how the film talks, every earlier shot with what was said, and what comes after the scene. |
| The scene | Place, mood, function and brief. |
| Every beat of the scene | Label (`B1`, `B2`, …), who is on screen, action, `exchange`, what the shot's talk is about, and how many words fit. |
| Kept lines | Lines the user wrote or edited, and lines from before this stage existed, shown as "Already spoken". |

### What the stage does

The model returns a list of lines, each with a beat label, a speaker (or a voice
description for someone off the roster), delivery, language and text. A beat whose
`exchange` is spoken always gets a line: the grammar does not accept an answer without
one. Everywhere else silence is fine, and so it is in a shot written again with a wish of
yours. One targeted re-roll follows if
a shot has more words than it can hold, a line repeats an earlier one, a beat says
someone speaks but has no line, a shot planned with talk has none, or a line goes to someone whose action says they do
not speak ("no words come"). A line of that last kind that is still there after the
re-roll is dropped.

Code then fits the lines at 2.5 words a second (a Chinese, Japanese or Korean
character counts as half a word), with 0.3 s between lines:

1. A line stays in its beat if there is room.
2. Otherwise it moves to a later beat of the shot where its speaker is on screen
   and there is room beside the lines already meant for that beat.
3. Otherwise the beat gets longer, up to the longest clip the shot may be. That
   limit is lower for a shot that continues the one before it or is continued.
4. Then the shot's silent beats give up time, down to 2.5 s each.
5. Otherwise the line stays and the stage reports how many seconds are missing.

Fitting never cuts or drops a line. Kept lines never move, and no line is written on a beat
that has one. To have an old line rewritten, delete it first.

### Outputs

| Element | Description |
|---|---|
| `beats.dialog` | The lines, each with `source: "llm"`. Editing a line makes it the user's. |
| `beats.duration_s`, `panels.duration_s` | Only where a beat had to be lengthened, or a silent one gave it time. |
| `counts.dialogue` | Lines written. |
| Warnings | Speech that does not fit, repeats, and scenes whose function calls for talk but has none. |

---

## Rewriting after an edit

Change a shot's action, subtext, end or turn, or a scene's description, and the story after it no
longer fits. Metascan works out what is out of date and brings it up to date:

1. **A few seconds after your last edit** one call per scene looks at the shots after the edited one.
   It keeps every shot that still fits word for word and rewrites the others. Fixing a typo changes
   no other shot.
2. **New beats and dialogue** are written for the shots that changed, the edited one included.
3. **Video prompts** that no longer match their shot are compiled again.

A new shot gets its beats and dialogue the same way, once you have written its action.

A message then says what was rewritten and what was kept, with **Undo**.

| Left as it is | What you see |
|---|---|
| Shots you wrote (**Your text is kept**, at the top of the shot; click it to hand the shot back) | "Kept", in the message |
| Shots with takes, or being rendered | "Kept"; **Rewrite them too** rewrites the text of those with takes; the takes stay |
| Beats you edited, and beats with images | Marked as written for an older version; **Rewrite the beats** replaces them |
| Lines you wrote | Always kept |
| Video prompts you wrote | Marked; a render asks first |
| Scenes built from a template | Not rewritten; the scene editor offers **Rebuild the shots** |
| The scenes after this one | **Rewrite the scenes after it**, when the scene ends differently |

The automatic run never takes the GPU from a render or from training: then the shot says
that the shots after it do not follow your change yet, and **Rewrite them** does the same work. Turn it off in Storyboard settings with "Rewrite
later shots automatically".

**Undo** brings back the scene's other shots as they were before the rewrite; your own edit stays.
Undoing again brings the rewrite back. The last 10 versions of each scene are stored.

---

## What consumes the finished tree

Compose ends with a fully specified tree; two separate pipelines read it:

- **`compile_video`** (H3 compiler): deterministic — the beat script *is* the
  shot script. Every beat renders verbatim with its camera spec, dialog, and
  start time, grouped into a `[Shot n]` section per cut; the scene's setting,
  time of day and lighting open the description, and every cut repeats the time and
  the lighting so that the weather holds; subjects/pictures/audio get per-panel
  reference labels; the only VLM call per panel is the grammar-constrained
  sound section. Shots of a scene compile in order: each sound call sees the place,
  the hour and the previous shot's soundscape, and the scene's music is chosen once
  (`scenes.music`). Result → `panels.video_prompt`.
- **`generate_video`**: validates every panel (compiled prompt present,
  references/voices on disk, anchor prerequisites), then submits per-panel
  ComfyUI jobs; clips ingest as hidden `panel_videos` rows.

Which is why compose quality matters where it does: the outline's
plan sets how many clips there are and how long each is (capped at the dialect's 15 s); and
the camera, acting and dialog fields flow into the video prompt **verbatim**,
with no later paraphrase step to clean them up.
