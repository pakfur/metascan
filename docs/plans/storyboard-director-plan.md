# Storyboard director view: build plan

Status, 2026-12-30: stages 1 to 5 are built; stages 6 and 7 are not. Boards made before this work do
not have to keep working (owner's decision, 2026-12-30), so nothing here handles old data. The approved design is
[prototype.html](../design_storyboard_director/prototype.html): its layout and flow are the
target, and this plan says what the real app needs to get there.

## 1. Goals and what they become

| Goal | Result | Stages |
|---|---|---|
| Move easily between library, storyboard list and storyboard | Library / Storyboards tabs, a board switcher, remembered positions, "Open in storyboard" on clips | 3 |
| No redundant or unused controls | Dead fields removed, duplicates merged, missing controls added (section 3) | 5, 6 |
| Metascan juggles the dependencies | One state per shot, one Update film button, text and prompts kept up to date by the server | 1, 2 |
| A film editor with a timeline | Story list, monitor, takes, timeline, shot editor, Export film | 4, 5 |

### Rules that hold in every stage

- **Filming never starts by itself.** Text and prompts update automatically; clips need a click.
- **The user's own text and existing takes are never replaced without asking.**
- **The camera settings stay visible on every beat:** shot size, angle, lens, light, camera move,
  how far, speed. They are not folded away. Sound, visible acting and "Hard cut" may be.
- The server decides what is out of date; the frontend only shows it.
- Shots are numbered through the whole board. No panel ids, "compile", "beats stale" or other
  internal words in the main flow.
- Desktop only, as today.

## 2. What the prototype shows that the app cannot do yet

| Prototype | Today | Stage |
|---|---|---|
| One state per shot, with a reason such as "You changed the camera" | Three separate flags (`beats_stale`, `prompt_stale`, `videos[].stale`) and single hashes that cannot say what changed | 1 |
| "Keep this clip anyway" | No such action | 1 |
| Update film films everything that needs it | `generate_video` refuses a shot with no prompt ("run Compile first"), and one bad shot stops the whole run | 1 |
| A new shot gets its beats by itself | `_replan` skips shots that have no beats | 1 |
| Drag shots and scenes to reorder | `sort_order` can be patched one row at a time; a shot cannot move to another scene | 2 |
| Export film | Joining works for one scene at a time | 2 |
| Rewrite a shot with "What should be different?" | The rewrite has no field for a wish | 2 |
| Premise change: see what would change, then apply | Rebuilding the outline and scenes deletes the shots | 2 |
| "Open in storyboard" from the library | Nothing maps a clip to its shot | 2, 3 |

## 3. Controls

**Removed** (stage 7 drops the columns as well): Composition,
Reveals, "Move why", scene Subtitle, scene and board Notes. None reaches the video prompt.
Editing the first three also marked the beats as hand-written, which stopped automatic rewrites.

**Merged**

| Today | Becomes |
|---|---|
| Render and Compile in the shot header, prompt dialog, ⋯ and scene menu | Update film, and New take on the shot. Compiling is never a button |
| Story length in Create, Settings and Compose | The Story page |
| Shot template in two places, scene merge in two | The scene editor |
| Shot script dialog | The beats themselves |
| Pop-out text editors on storyboard fields | Fields that grow with their text (`TextEditPopup` stays for T2I and I2V) |
| Primary cast chips plus cast checkboxes | One row of cast chips per beat |
| Nine kinds of notice in the shot header | The state line beside the takes, with one reason and one action |
| "Continue from the end of shot N" checkbox | The circle between two clips on the timeline |

**Added:** visual style (`style_block`), scene Location and Time of day, delete shot, reorder.

**Where the parts the prototype left out go**

| Part | Place |
|---|---|
| Reference pictures, voice file, character sheet and point-of-view flags | Each cast card on the Story page |
| Scene reference picture | Scene editor |
| Import a script | ⋯ menu, and "Start from a script" on an empty Story page |
| Shot template, merge with next scene, rebuild shots | Scene editor |
| Workflow preset, video mode, clip LoRAs, base seed, file names, end-frame drop, automatic rewriting on/off | Advanced |
| Raw video prompt and its warnings | ⋯ on the shot |
| Errors | On the shot when they concern one shot; otherwise a bar under the header with Copy |

## 4. Stages

Each stage ends with a working app and its own commit on a feature branch. The new film view
replaces the old one piece by piece, so there are never two editors to maintain.

### Stage 1: one state per shot, and Update film (backend)

1. **Fingerprint by part.** `storyboard_plan.py` gets `video_parts`: what `video_hash` reads,
   hashed in named parts (look, scene, story, camera, dialogue, sound, length, cast, join).
   `video_hash` is the hash of those parts. A test changes every field in turn and checks that
   both notice it.
2. **`panel_videos.made_from`** (JSON, nullable): the parts, the clip LoRAs, the aspect ratio and
   the take it continues from, recorded when the clip is submitted. A take is out of date when the
   board's parts differ. Undoing an edit makes the clip good again. A take with no `made_from`
   is out of date. Setting the next shot to continue does not outdate a clip.
3. **`panel["film"]`** on `GET /api/storyboard/{id}`: `{state: not_filmed | out_of_date |
   up_to_date, reason}`. "Filming" comes from the live jobs, as today. A shot that continues from
   an out-of-date shot is out of date too.
4. **Keep this clip anyway:** `POST /panels/{id}/keep-take` stamps the chosen take's `made_from`
   with the board as it is. The next edit makes it out of date again.
5. **Update film:** `GET /{id}/film-plan` lists the shots that need filming, why, and what blocks
   any of them (no preset, missing voice file, too many reference pictures).
   `POST /{id}/update-film {panel_ids}` answers 202 and then, on the server: writes missing beats
   and lines, compiles missing and outdated prompts, and calls `generate_video` for the shots that
   can be filmed. A blocked shot is reported and does not stop the others.
6. **New shots:** after the settle pause, a shot with text and no beats gets beats and dialogue
   (`StoryRewriter`), under the same rules as other automatic work: `auto_rewrite` on, not paused,
   GPU free. `create_panel` places the shot last and goes through `_edited`.

*Done when:* tests cover every part and its reason, undo, keep, the cascade through
continued shots, a mixed run with one blocked shot, and a board with no prompts filmed in one call.

### Stage 2: the other server actions

1. **Reorder:** `POST /{id}/order {scenes: [{id, panel_ids}]}`, one transaction, the full order
   each time, refused with 409 if it does not hold exactly the board's scenes and shots. Moves
   between scenes keep beats and takes. Goes through `_edited`.
2. **Export film:** `plan_scene_join` and `join_scene` take the whole board as well as one scene.
   Shots with no take are left out and named. A long export runs as a task with
   `film_export_progress` / `_complete` / `_error` on the `storyboard` channel.
3. **Playback list:** each chosen take gets its length and the frames cut from its end, from the
   same function the export uses, so preview and export agree.
4. **Rewrite with a wish:** `RewriteRequest` gets `only` (this shot: beats and dialogue, or
   dialogue) and `wish` (free text, put first in the prompt). A plan version is saved first, so
   Undo works. Lines the user wrote are kept unless the user says to replace them.
5. **Follow the story:** `POST /{id}/follow-story {scene_ids}` rewrites the chosen scenes in order
   for the changed premise or arc, using the existing replan with rendered shots included. Shots
   keep their ids, order, takes and any text the user wrote. A dry run gives the counts for
   "See what would change".
6. **Clip lookup:** `POST /api/storyboard/clip-owner {file_path}` gives the board, its name and
   the shot.

*Done when:* each route has API and database tests, including a move between scenes, a cut-short
export that leaves no file, and a follow-story run that keeps locked text.

### Stage 3: navigation

1. A shared top bar with Library and Storyboards tabs, All storyboards, the board switcher and the
   activity pill. `ContentSearchBar` drops its storyboard icon.
2. Routes: `/storyboard/:id/:page(story|film)?` with the shot in the query. Reload, Back and
   links return to the same shot. `store.load()` stops forcing shot 1 and keeps the last shot per
   board.
3. The library keeps its place: when the media list is already loaded, `LibraryView` reloads it
   silently and restores scroll and selection. No `KeepAlive`: the library's keyboard shortcuts
   would stay active under the storyboard.
4. "Open in storyboard" in the library's details panel and in the viewer.
5. Storyboard cards show a picture, how much is filmed and how much is out of date.

*Done when:* library → clip → its shot → library returns to the same picture and scroll position,
and browser Back does the same.

### Stage 4: monitor, timeline and story list

1. `FilmView.vue`: list on the left; monitor, takes and timeline on top; editor below; a
   draggable divider whose position is remembered. The current shot editor sits in the bottom
   panel until stage 5.
2. `FilmMonitor.vue`: two video elements, the next clip loaded before the current one ends, frames
   cut as in stage 2. Joins can still show a tiny hitch in the browser; Export film is exact.
   Unfilmed shots are skipped, or shown as cards if the user wants.
3. `FilmTimeline.vue`: one track, shots grouped by scene, width by length, state colours, live
   progress, playhead, scrubbing, and the cut / continue circle between clips.
4. `StoryList.vue` replaces `OutlineRail`: states, add, delete, drag to reorder, also possible
   from the keyboard.
5. One selection shared by list, timeline, monitor and editor. Space plays, arrows change shot,
   and neither acts while typing.
6. Deleting a shot with no takes happens at once with Undo (sent to the server when the Undo
   message closes). A shot with takes asks first what to do with its clips, as today.

*Done when:* a board with filmed, unfilmed, out-of-date and continued shots plays from start to
end, and every change of selection shows in all four places.

### Stage 5: the shot and scene editor

1. `ShotEditor.vue`, `BeatRow.vue` and `SceneEditor.vue` replace `ShotDocument`, `ShotHeader`,
   `BeatCard` and `SceneEditDialog`, laid out as in the prototype. `PacingStrip` and `JobBadge`
   go (the timeline shows both), and `RewriteBanner` becomes the messages in item 5.
2. All seven camera settings on every beat, always visible, with today's choices. How far and
   Speed are off while the camera is still.
3. "Your text is kept" on shots the user wrote, with a click to hand them back to Metascan.
4. Every field keeps the resync rule in `.claude/rules/frontend.md` (local copy plus last value
   from the server), and every edit calls `refreshFlagsSoon()`.
5. The messages after an edit: what was rewritten, with Undo; or that later shots are filmed and
   were kept, with "Rewrite them too".

*Done when:* every field in section 3 can be edited, edits survive a refresh in mid-typing, and
the old components are gone.

### Stage 6: Story page and Advanced

1. `StoryPage.vue`: premise, title, length, aspect ratio, look, arc, cast. An empty board shows
   only the premise and Write the story.
2. A premise or arc change shows the bar "The story changed", then what would change per scene,
   then applies it (stage 2, item 5).
3. A change of length, or a wish for more or fewer scenes, cannot be made in place. It offers
   Rebuild the story, which says what it deletes and asks.
4. `AdvancedDialog.vue` takes the rest of the settings dialog. The settings, Compose and create
   dialogs go away.

*Done when:* a story goes from premise to a filmed, exported result without opening Advanced
(given a registered workflow), and a premise edit deletes no take.

### Stage 7: clean up

Remove unused components, store actions and state; update the two storyboard rules files, the user
guide and the README entry; run `just check` and the frontend build.

## 5. Testing

- **Backend:** pytest with temporary databases and the fake model and ComfyUI clients the
  storyboard tests already use.
- **Frontend:** there is no unit test runner, so `npm run build` for types and the built-in browser
  for behaviour, light and dark, at 1024, 1280 and 1600 pixels wide.
- **Test server:** in a separate git worktree, with its own `METASCAN_HOME` and port. Never start
  one from this checkout with a new `METASCAN_HOME`: a first start with no library registry moves
  library files out of this checkout's `data/`.
- **Data:** an invented story and generated clips only. The owner's library is not used.
- **Not covered:** real H3 renders and the wording of real rewrites. Both need the GPU and the
  local model, so the owner tries them after stages 2 and 6.

## 6. Risks

| Risk | Answer |
|---|---|
| A fingerprint part is forgotten and an edit goes unnoticed | The test in stage 1 changes each field the compiler reads and checks the parts and `video_hash` |
| Update film writes text and films in one go, both on the GPU | It uses the runner's existing locks and model unloading; text is finished before the first submit, except for continued shots, which work as today |
| Following a changed premise in place gives a weaker story than a rebuild | Rebuild stays available, and Undo restores each scene |
| Reordering breaks continued shots | They become out of date with that reason; nothing is refilmed by itself |

## 7. Choices made here

These go beyond the prototype. Each can be changed before its stage starts.

1. **A premise change keeps the number of scenes and shots** and rewrites their text. Changing the
   structure is a separate Rebuild.
2. **Changing clip LoRAs or the aspect ratio marks clips as out of date.** Today
   it goes unnoticed. Changing the workflow preset or seed does not.
3. **The automatic rewrite stays within the edited scene,** as today. When a scene now ends
   differently, the message offers to rewrite the scenes after it.
4. **Undo for deleting covers shots without takes.** With takes, Metascan asks first.
