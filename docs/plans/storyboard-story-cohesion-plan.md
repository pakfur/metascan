# Storyboard story cohesion: plan the whole film, and tell every step about it

Status, 2026-12-31: phases 1 and 2 are built, with the recommended choices of section 7.
The text comparison (6.1) passed: the owner picked the new version in 5 of 6 pairs. The
dialogue faults it showed are fixed (6.1, "The fix"); the owner has not read those stories. Phases 3 to 6 are outlined and each waits
for the result of the one before.

## 1. The problem

The owner ran one premise through Metascan and through the H3 Motion Context Nexus node:
same local language model, same number of clips, roughly the same length, no guidance
beyond the premise and the reference pictures. The Nexus story had better pacing and flow.

So the model and the number of clips do not explain it. What is left:

| Difference | Explains | Handled in |
|---|---|---|
| Nexus plans all beats in one call. Metascan writes each scene's shots without seeing the others | Flow between scenes, repeated or missing steps | Phase 1 |
| Each Nexus call is told the arc, the people, the story so far and what is next | Flow between shots, voices | Phase 2 |
| Nexus describes undescribed pictures itself. Metascan needs a click for each | A story written about people with no looks | Phase 1 |
| Metascan's checks reward camera variety and set a rhythm | Even, mechanical pacing | Phase 3 |
| Nexus writes the lines, then stages them | Talk that feels squeezed in | Phase 4 |
| Nexus's model writes the final prompt | Action that reads as a list | Phase 5 |
| Nexus plans again from what was filmed | Drift | Phase 6 |
| Nexus joins every clip on held frames. Metascan cuts by default | Smoothness in the finished video | Not a writing fault; measured in 6.2 |

The order is a judgement, not a measurement. Section 6 says how each step is tested.

### Found in the code

Checked at `321741e` by running the prompt builders on an invented story, with no model.

1. **No call sees the film shot by shot.** `build_shots_user_prompt` gets the outline and the
   *names* of the scenes on either side. Scenes run side by side, so none can see another's
   shots.
2. **Beats see one shot back and none ahead.** `build_beats_user_prompt` gets the previous
   shot and only the arc entries of its own scene: not the ending, the next shot or any voice.
3. **The outline has no motives.** `STORY_OUTLINE_SYSTEM` asks for looks, "never narrative or
   backstory". Nobody has a role, a want or a way of speaking.
4. **Length is not planned.** The outline picks `duration_target_s`, but only shot templates
   read it. Every scene gets the same shot range, so a standard story can come out anywhere
   from 32 seconds to 8 minutes. [compose-performance-plan.md](compose-performance-plan.md)
   1.5 already records one that aimed for 120 s and came out at 211 s, and boards with exactly
   two shots in every scene.
5. **A picture alone tells the writer nothing.** A new cast member starts with an empty
   description. "Describe from the picture" is a button, and `compose` never presses it. The
   outline call then reads `- Ines: ` and is told not to describe her. If the pictures in the
   owner's test were not described first, this alone was a large handicap.

## 2. Rules that hold in every phase

- **The user's text wins.** A description, line, shot or scene the user wrote is never
  replaced without asking. Only an empty description may be filled in.
- **The whole film is still planned before anything is filmed.** This is what Metascan does
  better, and it stays.
- **All seven camera settings stay on every beat**, editable and visible.
- **Our own wording.** Nexus is GPL-3.0 and Metascan is Apache-2.0: ideas are reused, prompt
  text and code are not.
- **An edit marks the same shots out of date as today.** More context must not make one edit
  outdate the whole film (4.4).
- Prompts stay in `data/meta_prompt.yml`; grammars stay in Python.

## 3. Phase 1: the whole-film plan

The outline call becomes the film plan. The number of calls and the five stages stay the
same, so progress, cancel, pause and the confirm questions do not change.

### 3.1 Describe what is only a picture

Before the outline call, `_run_stage("outline")` describes each person, place or object on the
cast list that has a picture and an empty description, one call each, using the existing `ref_describe` prompts.
The text is saved, since the field was empty, and an empty voice is filled too. The Story page
says who was described, with Undo. A failed description is a warning and does not stop the run.

The call itself moves from `backend/api/storyboard.py` into the runner, so the button and the
run share it.

### 3.2 What the outline returns

`logline`, `tone`, `pacing`, `subjects` and `arc` stay. New:

| Field | Content |
|---|---|
| `people[]` | `name`, `role` in the story, `wants`, `manner` (how they talk and behave). Everyone who acts, including cast the user made |
| `speech` | How this film talks: who to whom, how much, or not at all |
| `shots[]` | Every clip of the film, in order (below) |

Each entry of `shots[]`:

| Field | Content |
|---|---|
| `stage` | The arc stage it belongs to |
| `happens` | One or two plain sentences: what happens |
| `because` | The earlier event that makes it happen. Empty only for the first shot |
| `changes` | What is different afterwards, and for whom |
| `talk` | Who wants what from whom in words, or null. Never the words themselves |
| `seconds` | 5 to the video target's cap. A turn may take its time; a transition is short |

`because` and `changes` are the core of this phase. A shot that has neither is filler, and
the prompt says so. The prompt keeps cameras, framing and poses out of the plan.

`people` lives in the outline rather than on the cast rows, so the user's own descriptions are
not touched and no column is needed. It is matched by name; after a rename that person falls
back to the description until the next rebuild.

### 3.3 Length

The range below, or the exact number the user set, is enforced by the grammar.

| Story length | Shots | About |
|---|---|---|
| Short | 4 to 6 | 40 to 60 s |
| Standard | 8 to 12 | 80 to 120 s |
| Long | 16 to 24 | 160 to 240 s |

A new optional **Number of shots** field on the Story page sets it exactly
(`storyboards.shot_count`, NULL = by length). Code clamps `seconds` and stores the sum as
`duration_target_s`, so shot templates keep working. The "one- to two-minute" wording leaves
the prompt, since it contradicts the other two lengths.

### 3.4 Scenes and shots follow the plan

- **Scenes** group consecutive shots. The model returns `first_shot` for each scene; code turns
  that into ranges, so every shot lands in exactly one scene and none can be lost. `arc_beats`
  is then read from the plan, not asked for. A new scene starts only when place or time changes.
- Each scene keeps a copy of its plan entries in a new column, `scenes.story_shots` (JSON). It
  goes with the scene when scenes are reordered and is joined in `merge_scenes`.
- Each shot also keeps the entry it was written for (`panels.story_shot`), so moving a shot
  keeps it. Changing the shot's action clears it, and Undo restores it (`_VERSION_PANEL`;
  nothing versioned changes the scene's copy).
- **Shots** writes `action`, `subtext` and `end_state` for exactly the planned entries. Count,
  length and `is_turn` come from the plan. Scenes run in story order, because each needs the
  real end of the one before.
- A scene without `story_shots` (added by hand, or from an older board) works as it does today,
  with phase 2's context.

### 3.5 Checks on the plan

Deterministic, with the one targeted retry that already exists:

- `because` is missing after the first shot.
- `changes` is missing, or only repeats `happens`.
- Two shots say nearly the same (`_lint_repeats`).
- The arc has a turn, but the plan does not have exactly one turn shot.
- The last shot is not in the arc's last stage, so the story stops instead of ending.
- A user's cast member never appears. This one is a warning, not a retry.

### 3.6 In the app

The Story page shows people (role, wants, manner) and the speech note under the arc, as text
fields like the logline. The list of planned shots is not shown: the film view already shows
the real shots. `StoryPage.saveOutline` clones and changes the whole outline, so it already
keeps fields it does not know.

## 4. Phase 2: one shared story context

### 4.1 One builder

A new pure module, `metascan/core/storyboard_context.py`, builds the blocks below from the
board. Every story call uses it, so no prompt can miss one by accident. The system prompts
explain each label in one line and say which wins when two disagree.

| Block | Content |
|---|---|
| STORY | Premise, logline, tone, the whole arc with its ending |
| PEOPLE | Name, looks, role, wants, manner, voice |
| HOW THIS FILM TALKS | `speech` |
| STORY SO FAR | One line for each earlier shot in the whole film, with the lines spoken in it once they exist |
| NOW | This scene and shot, with its `because`, `changes` and `talk` |
| NEXT | The next shot, "to lead towards, not to show" |

### 4.2 Who gets what

| Call | Today | Added |
|---|---|---|
| Shots | Outline, neighbouring scene names | People, speech, all earlier shots as written, the last one's end state, the plan of the next scene's first shot |
| Beats | Premise, own arc entries, previous shot | Whole arc, people, speech, story so far, next shot |
| Dialogue | Logline, scene brief, last 40 lines | Whole arc, people's wants and manner, speech, what happened in earlier scenes, the next scene |
| Rewrite after an edit | Outline, last shot before, next brief | People, speech, story so far |
| Sound | Place, beats, previous soundscape | Nothing |

### 4.3 Size

Smaller models serve about 8,000 tokens a call, so the context has a budget of 2,500 tokens.
When it is over, the oldest shots shrink to their `happens` line first, then looks are cut to
one sentence for people who are not in the shot. Premise, ending, the previous shot and the
next shot are never cut.

### 4.4 What counts as out of date

`beats_hash` keeps its present inputs. The next shot, the rest of the film, `people` and
`speech` are left out on purpose, the way premise and outline are today: they improve a new
text, but do not make an existing one wrong. `people` and `speech` join
`story_of` instead, so editing them shows the existing "the story changed" offer, and nothing is
rewritten without asking.

### 4.5 Cost

No extra calls, apart from one for each undescribed picture. Shots lose their parallel scenes,
so that stage takes longer on stories with several scenes. Beats still run side by side,
because by then every shot is known. The real times are measured in 6.1.

## 5. Later phases, in outline

**Phase 3: form rules become advice.** Shot-size runs, a wide opening for every scene, the
tightest frame on the turn, a reason for each camera move, `reveals`, the 40 % dialogue share
and the `charge_in` / `charge_out` arithmetic no longer cause a retry. The first three stay as
advice in the prompt. A quiet shot may be one beat, and the fixed average beat length goes.
Checks on repeats, open choices, speech without words and continuing a clip stay strict. After
the December blind render, camera advice was put back because removing it hurt: the advice
stays, only the retries go.

**Phase 4: dialogue before beats.** Lines are written for each scene from `talk`, then beats
are staged around them, told how long the lines take and how much time is left for action. The
stage order in `storyboard_story.STAGES` changes, and so does where a line is attached.
"Rewrite the dialogue" must still work on existing beats.

**Phase 5: written prompts.** As designed in section 4.4 of
[storyboard-continuity-and-prompts-plan.md](storyboard-continuity-and-prompts-plan.md)
(its phase 4, never built): the model writes one text for each beat, and code keeps labels,
times and lines. It should also get this plan's context, so the prose can carry cause and effect.

**Phase 6: follow what was filmed, optional.** Today only a shot set to continue is rewritten
from the take before it. A board setting would let the later unfilmed shots be replanned too,
with the existing rewrite and its protections. Off by default, since it gives up seeing the
whole film before rendering.

## 6. How we will know it works

### 6.1 Text first

Six invented premises: two people talking, one person alone, a chase, a comedy, a story over
several places, and one with cast pictures only. The pictures are generated for the test. Each
is composed by `321741e` and by the new version, with the same model and number of shots. Seeds are
not fixed (`VlmClient` has no seed option, and different prompts would not share one anyway), so
one result is partly luck.

- The owner reads the pairs without knowing which is which, and picks the one with the better
  flow.
- **Phases 1 and 2 pass when the new one wins at least 5 of 6.** With 4, compose
  all six again and read those too. With 3 or fewer, stop: the diagnosis is wrong.
- Phase 1 alone is also kept, so we can see what the context adds.
- Reported beside it: shots and seconds against the plan, repeats, warnings, retries, time taken.

This needs the GPU for the language model. **Ask the owner before each run.**

**Result, 2026-12-31: passed, 5 of 6.** The old version won only the story with cast pictures.
Phase 1 alone was not run. The reading was not fully blind: notes in the chat had named the
version of three stories (the two people talking, the chase, the comedy) before the owner
picked. Without those three it is 2 of 3.

| All six stories | Old | New |
|---|---|---|
| Spoken lines | 52 | 18 |
| Warnings | 10 | 20 |
| Writing time, rough: the runs shared the model | 930 s | 1330 s |

Shot counts matched the plan in every new story, and 60 of 61 shots kept their planned seconds.

Dialogue faults it showed:

1. *Planned talk with no line.* 3 of the 11 shots planned with talk came out silent, the
   confession among them. The model sometimes answers with an empty list, and the second try
   can be empty too: in a replay of that call after an empty first answer, 4 of 10 were.
   The old version has the same fault (its comedy confrontation).
2. *The plan asks for little talk.* In 5 of 6 stories the new `speech` field asks for very little
   talk or none, and the later calls follow it. Two stories have no line at all.
3. *Another language.* Both versions gave the courier lines in a Slavic language, though the
   premise is in English and names no language.

**The fix, 2026-12-31.** (1) The dialogue grammar demands a line for every beat whose exchange
is spoken (`is_spoken`, `SceneTalk.owed`), except when the author asks for something in the
shot, which may be silence. A shot planned with talk needs a beat in which somebody speaks, or
it goes back once. (2) The outline says aloud what the premise has people tell, ask, admit or
refuse, and `talk` is only for spoken words. (3) The language rule stands beside the request in
the outline and dialogue prompts, and `settle_language` corrects a language that an English
premise never names. A voice the user gives an accent can still bring a stray foreign curse.

Checked with the final code on five stories of 6.1 (all but the one with cast pictures): 17 of
17 spoken beats and 14 of 14 shots planned with talk have a line, all in English. Those five
have 33 lines (46 in the old version, 17 in the one the owner read), and the man alone
says one. An earlier step of the fix gave the story with cast pictures 10 lines (6 and 1).

### 6.2 Then one film

One premise, rendered as old text, new text, and new text with every shot set to continue. The
third version shows how much of Nexus's smoothness comes from its joins. Rendering is slow, so
this happens once, after 6.1 passes, and also only after asking.

### 6.3 Tests without a model

- A story whose texts are unique markers, and a table of which marker each call must contain.
  This is the check that found the faults in section 1, made permanent.
- The plan: exact shot count, scene ranges that cover every shot once, clamped seconds.
- Descriptions: filled only when empty, undone, and a failure that does not stop the run.
- `story_shots` through reorder, merge, Undo and a board without it.
- The context budget: what is cut first, and what never is.
- An edit marks exactly the same shots as before phase 2.

## 7. Decisions for the owner

| Question | Recommended |
|---|---|
| Fill in empty descriptions from pictures automatically? | Yes, with Undo |
| Add an exact "Number of shots"? | Yes: it also makes fair comparisons easy |
| Are the shot counts for Short, Standard and Long right? | As in 3.3 |
| Show people's role, wants and manner on the Story page? | Yes, editable |

## 8. Order of work

| Step | Content | Main files |
|---|---|---|
| 1 | Save the baseline texts for 6.1 from `321741e` (GPU, ask first) | test harness |
| 2 | Marker test, failing where section 1 says | `tests/test_storyboard_context.py` |
| 3 | Describe undescribed pictures | `storyboard_runner.py`, `backend/api/storyboard.py`, `StoryPage.vue` |
| 4 | Film plan: prompt, grammar, validator, checks, shot count | `storyboard_story.py`, `meta_prompt.yml`, `database_sqlite.py` |
| 5 | Scenes and shots from the plan | `storyboard_runner.py`, `storyboard_story.py`, `database_sqlite.py` |
| 6 | Shared context in all four calls | `storyboard_context.py`, `storyboard_dialogue.py`, `storyboard_plan.py` |
| 7 | Story page fields | `StoryPage.vue`, `types/storyboard.ts` |
| 8 | The `storyboard` skill, which uses the same validators, and the docs | `.claude/skills/storyboard/`, `docs/storyboard-compose-pipeline.md`, `.claude/rules/storyboard-backend.md` |
| 9 | Compare (GPU, ask first) | none |

Steps 2 to 8 need no GPU. If the GPU is busy, step 1 can wait: the old version stays in git.

## 9. Risks

- **One bigger call.** A long story's plan holds up to 24 shots. If a small model loses the
  thread, the plan is written in two calls: people and arc, then shots.
- **Vague causes.** A model can fill `because` with empty words. The checks catch a missing one,
  not a weak one; reading in 6.1 does.
- **More context can distract.** A model may start showing the next shot early. NEXT is labelled
  for that, and the repeat check covers shots already written.
- **Strict JSON may itself flatten the writing.** Nexus answers in plain text. If 6.1 fails, try
  the plan call as labelled plain text before anything else.
