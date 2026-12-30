# Storyboard continuity, rewrite-forward and prompt quality: plan

Status: proposal, 2026-12-29. Phase 0's renders are done (results in section 6) and phases 1, 2 and 3 are built; phases 4 and 5 are not. It follows the comparison of Metascan's
storyboard with ComfyUI-H3-Motion-Context 1.1.0 ("Nexus") and the compiler fixes made the same
week (cuts only at cut beats, scene setting and roster voices in the prompt).

It covers what the comparison left open:

| Gap | Phase |
|---|---|
| Clips do not carry motion or sound into the next one; "continue from previous" is broken | 0, 1 |
| Editing one step leaves later steps and prompts out of date | 2 |
| Dialogue is written blind, with no premise, voices, earlier lines or word budget | 3 |
| Premise and real end states are missing from the shots and beats calls | 3 |
| Prompts are thin; acting, light and composition fields never reach H3 | 4 |
| The next shot is written from the plan, not from what was rendered | 5 |

## 1. What stays

Metascan plans the whole story before rendering; Nexus writes one clip at a time. Keep Metascan's
order: outline, scenes, shots, beats, the strict lints, the confirm gates, and code (not the model)
in charge of labels, timestamps and spoken words. Nexus's ideas are added on top.

**Licence.** Nexus is GPL-3.0 and Metascan is Apache-2.0. Ideas and measured constants are reused.
No Nexus code or prompt text is copied into this repo; every prompt below is written fresh. The
clip-joining nodes are used by *calling the installed pack* from a ComfyUI workflow.

## 2. Carrying motion and sound between clips

### 2.1 How Nexus does it

1. The previous clip's **latent** (picture and sound) is saved, not its decoded frames.
2. Its last 22 frames are written into the start of the next clip's latent and locked with a noise
   mask, so the sampler treats them as finished. The matching sound is locked the same way.
3. After decoding, those 22 frames are trimmed off the new clip.
4. **Geiru drop** (off by default; its README recommends it on): H3's last 17 frames are slightly
   degraded and the motion winds down. The previous clip is treated as ending 17 frames early, so
   the next clip carries on from better frames and makes that stretch again. The held sound still
   runs to the previous clip's real end, then is released over 12 audio steps to avoid a pop.

One consequence matters for the plan: a clip that is continued from loses its last 17 frames in
the finished film.

### 2.2 Design

**Use the installed nodes.** The running ComfyUI already has `MiniMaxH3MotionContext`, `…Trim`,
`…SaveLatent` and `…LoadLatent`. LoadLatent accepts a file from ComfyUI's *input* folder, which is
where `ComfyClient.upload_file` puts files, and with `clip_index` 0 it loads nothing and the graph
runs as a normal clip. So one workflow serves both first and continued clips.

New preset `data/workflows/minimax_ref2va_continue_api.json`, with new optional titles in
`comfy_bindings.py`:

| Title | Node | Widgets written |
|---|---|---|
| `MS_CONTEXT_LATENT` | LoadLatent (`folder` = input) | `latent_path`, `clip_index` (0 or 1) |
| `MS_CONTEXT` | Motion Context | `context_length`, `audio_context_length`, `geiru_drop`, `sound_release` |
| `MS_SAVE_LATENT` | SaveLatent (`clip_index` 0, a new file each run) | `filename_prefix` |

A preset without these titles works as today; a shot set to continue then fails the upfront check
with a clear message.

**A join setting per shot.** `panels.join_mode`:

- `cut` (default): today's behaviour.
- `continue`: starts from the previous shot's chosen take. Allowed when there is a previous shot in
  the same scene; the first shot of a scene is always a cut.

Most storyboard shots are new camera setups, so carry-over must not be applied everywhere. The
Nexus README warns that H3 draws a held framing and a contradicting prompt together; phase 0 did not
show that, but H3 then picked its own moment to cut. When a continued shot opens on a different
framing, the compiler adds a short opening section that holds the previous framing with small
natural movement and no speech (just over a second after the held frames worked in phase 0), then cuts
to the new setup as `[Shot 2]`.

**Choosing a take.** Add `panels.selected_video_id`. The newest take is used until the user picks one.
`panel_videos` gains `latent_path`, `continued_from_video_id`, `context_frames`, `geiru_drop` and
`frame_count`. These record what each clip was really made from.

**Where the 17 frames are cut.** Nexus trims them in the graph, so it must know in advance which clip
is last and the switch must be the same along a chain. Metascan should instead:

- trim the held 22 frames in the graph, always;
- keep each clip's ending in its file (`last_clip` on);
- cut the 17 frames when joining, only where the next chosen take says it was made with the drop.

Re-ordering shots, changing takes or ending a chain then never needs a re-render. The cost is that a
clip dragged into an outside editor has 17 extra frames at its end, so this needs a proper join:

**Join scene.** `POST /api/storyboard/{id}/scenes/{scene_id}/join` builds one video from the chosen
takes with ffmpeg, cutting picture and sound at the exact frame and re-encoding. Metascan has no such
export today. Without it, users would have to cut the joins by hand.

**Render order.** A continued shot needs the previous take's latent. `generate_video` groups targets
into chains: scenes run independently; within a chain the next shot is submitted when the previous
one has been collected. The run is server-owned, like the I2V batch, with `video_chain_progress`
events. A failed or cancelled clip stops only its own chain and names the shots left. A chain
interrupted by a restart is not resumed; "Render remaining" picks it up.

**Collecting the latent.** `collect_outputs` reads only the `MS_SAVE` node. It must also read
`MS_SAVE_LATENT`'s `latents` entry and download that file, without passing it to the library
scanner. Files go to `<library>/clip_latents/<storyboard>/<take>.safetensors` and are deleted with
their take. A copy stays in ComfyUI's output folder, since its API has no delete. Size is measured
in phase 0, before deciding whether to keep latents for every take or only recent ones.

### 2.3 Timing

One pure function, `clip_timing(delivered_s, continues, continued_from)`, becomes the only source of
clip length, prompt timestamps and dialogue room. All lengths are on H3's `17n + 5` frame grid at
24 fps, and the trained range is about 124 to 362 frames.

| Shot | Kept in the film | Longest |
|---|---|---|
| Standalone | all frames | 362 frames, 15.1 s |
| Continues from the previous shot | sampled − 22 | 340 frames, 14.2 s |
| Continues, and is continued from with Geiru drop | sampled − 22 − 17 | 323 frames, 13.5 s |

- Prompt timestamps use the **sampled** clock, so in a continued clip everything shifts 0.92 s later.
- Speech may start after frame 22 and must end before the last 17 frames when the next shot continues.
- `shot_cap()` takes the join into account, and the length sent as `MS_DURATION` is already on the
  grid. Today the workflow rounds up by as much as 16 frames that the prompt knows nothing about.

### 2.4 Fix the broken "previous last frame" anchor

`prev_last` looks for a video among the previous shot's *beat images*, but clips are stored in
`panel_videos`, so it can never succeed. Point it at the chosen take. It remains useful as a
fallback for presets without the Motion Context nodes: picture only, no motion or sound.

## 3. Editing a step rewrites the story from there

### 3.1 What Nexus really does

Worth knowing before copying it, because it is less immediate than it appears:

- Editing a beat **saves and locks** it. Nothing is rewritten at that moment.
- The beats ahead are rewritten just before the **next clip is written**, from what was actually
  made. Locked beats are kept word for word and the others are planned around them.
- Writing clip *k* again drops every later clip from the story. Prompts that were already rendered
  are set aside so they can come back.
- A prompt is rewritten automatically when the take before it changed, the user steers that clip, or
  the idea changed (clip 1). An edited beat alone does **not** rewrite a prompt that already exists,
  and a prompt the user edited is never replaced.

Metascan can do what the user wants from this more directly, because it has the full plan.

### 3.2 Design

The plan step is the **shot**: one shot is one clip. New columns: `panels.plan_locked`,
`panels.plan_source` (`llm` / `user`), and the same pair on `scenes` for the brief.

When a shot's `action`, `subtext` or `is_turn` is edited:

1. The edit is saved, marked `user` and locked.
2. After a short pause, a new **replan** stage runs for the shots after it in the scene. One call
   gets the premise, outline, scene brief, all earlier shots, the edited shot, the later shots, and
   the fixed points. It returns new text for the later shots only.
3. Shots whose text came back the same are left alone. Changed ones get new beats.
4. Video prompts whose inputs changed are recompiled.

If the edit changes how the scene ends, the user is offered "Also rewrite the scenes after this one".
That is never automatic, because it can reach the whole film. A scene brief edit works the same way
one level up: it replans that scene's shots.

**The shot rows are updated in place.** `replace_scene_panels` deletes and recreates shots, which
would destroy takes. Replan keeps the ids and the shot count; adding or removing shots stays with
the existing "Rebuild shots" action and its confirm.

**What is protected:**

| Item | Automatic replan |
|---|---|
| Shot the user edited or locked | Kept word for word; the others are planned around it |
| Shot with a rendered take | Kept, and treated as something that already happened |
| Beats with keeper images or a locked prompt | Kept; the shot is flagged instead |
| Edited (`user`) video prompt | Kept and flagged "written for an older plan" |
| Template-built scene | Not replanned; the template owns its structure |

The user can choose "Rewrite rendered shots too". Their takes stay, marked as made from an older
version.

**Undo.** Each replan first stores the affected shots and beats in a `plan_versions` table (last 10
per scene), with a one-click restore. The table must be added to `TRANSFERRED_TABLES` or
`NOT_TRANSFERRED_TABLES`; the second is right, as the other storyboard tables decide.

### 3.3 Knowing what is out of date

Today this is half timestamps on the server and half a list held in the browser, which is lost on
reload. Replace both with input fingerprints stored by the stage that used them:

- `panels.beats_input_hash`: everything the beats call read.
- `panels.video_input_hash`: everything the compiler read: beats, cast, roster text and voices,
  scene fields, join mode, timing, style block and mode.

`GET /api/storyboard/{id}` compares them and returns `beats_stale`, `prompt_stale` and, for a take,
`take_stale` (its prompt, or the take it continued from, has changed). Changing a character's
description then correctly marks every shot that casts them, which is missed today.
`storyboardDeps.ts` shrinks to labels.

**Prompts are refreshed at two moments:** after a beat edit or replan settles, and always as a last
check in `generate_video`. A stale, unlocked prompt is never rendered. A stale locked one asks first.

A per-storyboard switch, "Rewrite later shots automatically", controls step 2 onward (default on).
When it is off, or while another run holds the model, shots are only marked and a "Rewrite from here"
button does the same work.

## 4. Prompts

### 4.1 What the Nexus prompts do better

| Nexus practice | Metascan today | Change |
|---|---|---|
| Names each input section and says which wins when they disagree | Rules in one long paragraph; no order of precedence | Structured sections in every story prompt |
| Dialogue has its own call with the idea, voices, way of speaking and all earlier lines | Written inside each beats call; the roster lines carry no voice | A dialogue stage per scene |
| Lines are fitted at 2.5 words per second; what does not fit moves on | No budget | Fit in code |
| The clip prompt states the lines' time and where the remaining seconds go | Nothing | Pace note from `clip_timing` |
| "Silence is often right" | "Characters talk" pushes a line into most shots | Speak only when the scene needs it |
| Beats are goals; staging is decided when the clip is written | Beats fix framing, lens and motion early | Keep, but let the final pass write the staging prose |
| Each sentence must add something visible or audible | Compiler joins fields; no detail added | Final writing pass |
| Repairs only the faulty part | One whole-response retry | Targeted repair |
| Repeats of earlier clips are detected | Not checked | Lint repeated action between shots |

### 4.2 Faults in Metascan's own prompts

Found while comparing; fixed in phase 3 regardless of the rest.

1. `STORY_BEATS_SYSTEM` asks for three to five beats, while the user message asks for the pacing
   table's numbers, which can be fewer.
2. It defines a cut as a change "inside what's still one continuous take". Those are opposites, and
   the answer now decides whether H3 gets a new `[Shot n]`.
3. It demands `emotional_intent`, `composition` and `light_quality`, but the compiler reads none of
   them.
4. Neither the shots nor the beats call is given the premise. Beats gets only the logline.
5. The sound call sees only the beats' sound events and the mood. It does not know the place, and
   does not see the previous clip's soundscape or music, so both can change at every cut.
6. The previous shot is summarised by its framing, not by where people ended up.

### 4.3 New prompt shapes

- **Shots:** adds the premise and an `end_state` for each shot: who is where, posture, what they
  hold, what is still moving. One or two sentences. Stored in `panels.end_state`, editable.
- **Beats:** receives the premise, the previous shot's `end_state` and its own target `end_state`.
  It writes no dialogue; it marks the beat where an exchange happens and what each person wants.
- **Dialogue (new stage, per scene, after beats):** receives the premise, voices and manner of
  speaking, every earlier line in the story, each beat's action and the seconds available. It
  returns lines by beat id. Code fits them at 2.5 words per second. Overflow first moves to a later
  beat in the shot, then lengthens the shot up to its cap, then is reported. Lines the user wrote
  are fixed input and never changed. Template-built scenes keep their own dialogue slots.
- **Sound:** adds setting, time of day and the previous shot's result, and is told to keep ambience
  and music unless the place or story changes. Music is chosen once per scene.
- **Replan:** as in 3.2.

Prompts stay in `data/meta_prompt.yml`; grammars stay in Python. The dialogue tag stays
`[English]`, as MiniMax's guide has it, not Nexus's `[en]`.

### 4.4 A writing pass over the compiled prompt

An earlier model-written body was removed in `7350b7b` because it paraphrased the shot structure.
This version cannot, because the model never sees or returns the structure:

- The model gets each beat's facts: action, acting, framing, camera, light, composition, sound,
  setting and the join. Spoken lines appear as tokens such as `{LINE_1}`, and people by name.
- It returns a JSON array with exactly one text per beat, enforced by grammar, aiming for a total of
  350 to 500 words as MiniMax's guide does.
- Code adds `[Shot n]`, timestamps, `<Subject N>` labels, speaker ids and the exact dialogue.
- Checks for each beat: every token present once and in order, no label, timestamp or speech
  invented, nobody named who is not in the shot, no camera move that was not asked for.
- A beat that fails is asked for once more, then uses today's fixed wording. One bad beat does not
  lose the rest, and compiling without a model still works.

As a first small step, the compiler itself starts rendering `emotional_intent` and `light_quality`,
so the fallback improves too. `composition` waits for the writing pass: an earlier check found the
model chooses "centered" almost every time.

## 5. Continuing from what was really rendered

With `continue`, the prompt should open on what the last take shows, not on the planned `end_state`.
Before a continued shot is submitted, the vision model reads five frames from the last two seconds
the next clip keeps (before the 17 dropped frames) and reports positions, motion and action in
progress. The result is cached per take.

- Only the prompt's **opening** is rewritten from it, so the prompt the user reviewed stays the same
  otherwise. A locked prompt is not touched.
- If the ending contradicts the next shot, for example someone has left the frame, the shot is
  flagged. An option can replan the shots ahead from what happened, as Nexus does.
- The GPU has to swap between the video model and the language model for every clip. This is
  therefore a setting, and its cost is measured before choosing a default.

## 6. Phases

Each phase can ship alone. Tests use synthetic boards and a stubbed model and ComfyUI.

**Phase 0: prove the joins (GPU, no app code).** Build the workflow by hand and render an invented
two-character scene of three clips: unconnected; with the hold; with the hold and Geiru drop. Repeat
with a changed opening framing, with and without the held opening. Measure picture change across the
join against ordinary neighbouring frames, sound alignment at the join, render time and latent size;
the owner judges the videos. *Stop or go:* phase 1 goes ahead only if the hold is clearly better.
This also sets the default for Geiru drop.

*Results (2026-12-29).* One invented scene, one seed, nine clips of 175 frames at 864x480, all later
clips given the same reference frame from clip 1. "Change" is the picture difference across the join
divided by the median between neighbouring frames, so 1.0 means the join is no different.

| Version | Change, join 1-2 | Change, join 2-3 | Held sound offset |
|---|---|---|---|
| A: not connected | 10.0 | 9.7 | none held |
| B: hold | 1.23 | 1.20 | 0 ms |
| C: hold + Geiru drop | 1.00 | 1.00 | 8.3 ms |

- **The hold works**, for picture, action and camera. A visibly jumps at both joins. Phase 1 is a go,
  subject to the owner watching and listening to the clips.
- **Geiru drop is slightly better here, not proven.** In B the camera stalls after the first join; in C
  it keeps moving. H3's endings did not consistently slow down or lose sharpness in these clips, so
  the default needs more scenes or the owner's eye.
- **The held sound can sit 8.3 ms off the picture.** H3's sound runs at 40 steps a second, so the hold
  is exact only when its first frame in the previous clip divides by 3. No join measured as an
  obvious click, but `clip_timing` should record this offset and the scene join should allow for it.
- **A new framing does not blend.** Asked for a close-up at once, H3 kept the held shot and made its
  own cut at 1.62 s. With the held opening written into the prompt it cut at 2.12 s, against 2.22 s
  asked for. The held opening is therefore for controlling *when* the cut comes, not for preventing
  a fault, so a short one is enough and the short-shot warning can go.
- **Latents are 8 MB** for 7.3 s at this size: keep one per take. Loading an uploaded latent from
  ComfyUI's input folder works.
- **Time:** 142 to 232 s per clip after the first (408 s), with another model holding much of the GPU.
  The hold added no clear cost.
- **Not checked:** whether the spoken lines are right, and how a chain longer than three clips drifts.

**Phase 1: carry-over.** Bindings, workflow, latent collection, `clip_timing`, join mode, chosen
take, chained rendering, scene join, and the `prev_last` fix.
Files: `comfy_bindings.py`, `comfy_client.py`, `storyboard_runner.py`, `h3_compiler.py`,
`video_targets.py`, `database_sqlite.py`, `ffmpeg_utils.py`, `backend/api/storyboard.py`,
`ShotHeader.vue`, `stores/storyboard.ts`.
Tests: the timing table and grid; `clip_index` 0 for a first clip; a chain waits, stops on failure
and leaves other scenes running; join cuts at the exact frame on generated clips; deleting a take
deletes its latent.

Built differently from section 2: `clip_timing` lives in the new `clip_joins.py`; latents sit in one
flat folder per library and are swept when no take names them; `context_frames` and `frame_count`
are not stored, since nothing reads them.

**Phase 2: rewrite forward.** Fingerprints first, then automatic recompile, then replan and undo.
Tests: each field marks exactly the right things stale; shot ids and takes survive a replan; every
row of the protection table; an edit during a run is not lost; restore.

*Built 2026-12-29* (`storyboard_plan.py`, `storyboard_rewrite.py`). Tried with Qwen4 35B-A3B on the
invented ferry story, three edits, one run each:

- Mara throws the ignition key overboard. The next shot, which restarted the engine, became one
  where it does not start; the scene after, which docked under power, became one where the ferry
  drifts in.
- Mara breaks her wrist. The next shot has her work the throttle with the other hand.
- A wording change only. No other shot changed.

A scene took about 12 to 15 seconds with the model loaded, and about 100 in the two runs right after
video memory was freed. The page was checked with the same story; no clip was rendered.

**Phase 3: story prompts and dialogue.** The faults in 4.2, sectioned prompts, `end_state`, the
dialogue stage and sound continuity.
Tests: speech budget with a hold and a drop; overflow order; user lines unchanged; repeat lint.

*Built 2026-12-29.* Six invented premises, short length, the same outlines and scenes for both
versions, Qwen4 35B-A3B. Seeds were not fixed, so small differences mean little.
The two length rows compile the old stories with the current compiler minus acting and light, so
the earlier setting and lighting fix is not credited to this phase. Not rendered yet:
at over 2 minutes for a 4 s clip, all six both ways would take hours.

| | Before | After |
|---|---|---|
| Spoken lines (words) | 25 (167) | 44 (230) |
| Beats with more speech than time | 7 (11.5 s over) | 2 (3.0 s over, both reported) |
| Repeated lines | 5 | 0 |
| Story warnings | 17 | 3 |
| `detailed_description`, mean words | 329 | 440 |
| Within MiniMax's 350 to 500 words | 23 of 55 shots | 37 of 52 |

*Blind render, 2026-12-29:* the ferry confession, one seed, old and new. The owner preferred the
**old** one for pacing and shots; the new one had odd pacing and acting. Cause: the rewritten beats
prompt lost the directing advice. Across the six stories, moving beats fell from 23% to 3% and
close-ups from 38% to 24%, and the acting notes repeated or contradicted the action. After the fix:
31%, 33%, and notes of 12 words instead of 27. The table was measured before the fix.

*Wording checks, same day:* the owner noticed that "a couch or seat" and "she speaks" with no line
give odd video. Both are now checked at every stage and in the compiled prompt. Beats that say
someone speaks but have no line: 4 of 180 in the old stories, 3 of 173 before the check, 0 of 174
with it. None of the beats had an open choice, so that check is proven only by its tests.

*Third render, same day:* the ferry scene again, same seed, with the directing fix and the wording
checks. The owner judged it **better than the old one** (not blind this time). One scene and one
seed, so this is encouraging, not proof. Phase 3 is done.

The test also found faults that are now fixed: objects on the roster got lines (a check told the
model to give "the brooch" one), silent beats got placeholder lines, and an accent changed the
language. Still open: the beats stage fills in `exchange` on few beats (6 of 169), so the dialogue
stage mostly works from the actions.

**Phase 4: the writing pass.** (The two dropped fields are already rendered, in phase 3.) The pass with its checks and
fallback. Tests: one for every check, and that dialogue and timestamps match the fixed version
exactly.

**Phase 5: read the ending.** After phases 1 and 4.

Phases 3 and 4 are judged by a comparison: the same six invented premises composed before and after
with the same model and seeds, compiled, rendered, and shown to the owner without saying which is
which. Lint counts, words per prompt and speech over budget are reported beside it.

Order: 0 and 1 first, since nothing in Metascan covers them today. Phase 2 does not depend on phase
1 and can run beside it. Phase 3 comes before 4, because better facts matter more than better
wording.

## 7. Risks

- **The nodes are someone else's.** They check ComfyUI's internals and refuse to run when those
  change. Pin the tested version, check for the nodes before a run, and fall back to `cut` only if
  the user agrees. If this becomes a burden, writing our own nodes is possible, but it is a separate
  project and must be written without copying.
- **Drift.** Faults can build up over a long chain. A cut resets it, so warn above a length that
  phase 0 helps choose.
- **Automatic rewriting can surprise.** Hence the locks, the undo, the scene limit and the switch.
- **Longer compose runs.** One extra call per scene for dialogue and one per shot for writing.
- **Existing boards** keep working: new columns are empty, shots stay `cut`, and a missing
  fingerprint means "unknown", not "stale", so nothing is rewritten on upgrade.

Not included: Chain Upscale, song mode, open-ended films, and changing story length during a replan.
