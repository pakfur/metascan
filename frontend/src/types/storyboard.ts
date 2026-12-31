export interface BeatImage {
  id: number
  beat_id: number
  file_path: string
  seed: number | null
  variant_index: number
  prompt_used: string | null
  preset_id: number | null
  comfy_prompt_id: string | null
  created_at: string
}

// Rendered clips are panel-scoped (one clip covers the whole shot), unlike
// the per-beat keyframe images above.
export interface PanelVideo {
  id: number
  panel_id: number
  file_path: string
  seed: number | null
  variant_index: number
  prompt_used: string | null
  preset_id: number | null
  comfy_prompt_id: string | null
  latent_path: string | null
  continued_from_video_id: number | null
  geiru_drop: 0 | 1
  created_at: string
  /** The board says something else than when it was filmed. */
  stale: boolean
}

/** Whether the shot's chosen take still shows what the board says, worked out by
 * the server on every tree load (metascan/core/storyboard_film.py). */
export interface ShotFilm {
  state: 'not_filmed' | 'out_of_date' | 'up_to_date'
  /** A sentence for the user; null unless out of date. */
  reason: string | null
}

/** A shot that needs filming (`GET /storyboard/{id}/film-plan`). */
export interface FilmPlanShot extends ShotFilm {
  panel_id: number
  number: number
  /** Why it cannot be filmed; empty when it can. */
  blockers: string[]
  /** The user wrote its prompt for an older version: filming needs `confirm`. */
  own_prompt: boolean
}

export interface FilmPlan {
  /** What stops the whole board, such as a missing workflow. */
  problem: string | null
  shots: FilmPlanShot[]
}

/** One clip of the film as Export film cuts it (`GET /storyboard/{id}/playback`). */
export interface PlaybackShot {
  panel_id: number
  video_id: number
  file_path: string
  /** Where it starts in the film, and how long it is shown. */
  start_s: number
  duration_s: number
  /** Where to stop in the clip's own file. */
  end_s: number
  drop_end: number
  /** Carries on from the clip before it, without a cut. */
  continues: boolean
}

export interface Playback {
  shots: PlaybackShot[]
  duration_s: number
  /** Shots left out: without a clip, or with a file that cannot be read. */
  not_filmed: number[]
  unreadable: number[]
}

/** What following a changed story would do to a scene
 * (`GET /storyboard/{id}/follow-story`). */
export interface FollowStoryScene {
  scene_id: number
  name: string
  /** Built from a template, which owns its shots: never rewritten. */
  template: boolean
  /** Shots that may be rewritten, and how many of them are filmed. */
  shots: number
  filmed: number
  kept: { panel_id: number; reason: 'locked' | 'rendering' | 'template' }[]
}

/** The shot a clip was rendered for. */
export interface ClipOwner {
  storyboard_id: number
  name: string
  scene_id: number
  panel_id: number
  video_id: number
  number: number
}

export type JoinMode = 'cut' | 'continue'

/** How a shot joins its neighbours; worked out by the server on every tree
 * load (metascan/core/clip_joins.py). */
export interface PanelJoin {
  continues: boolean
  new_framing: boolean
  /** It continues, but plays in another place or at another time: it cuts. */
  new_place: boolean
  /** The framing the previous shot ends on and this one opens on, in words. */
  previous_framing: string | null
  framing: string | null
  /** Why this shot cannot start from how the previous take really ends. */
  conflict: string | null
  /** How the video prompt tells the first beat, to fit how that take ends. */
  first_action: string | null
  /** A render writes the beats again first: from the previous shot's take, or
   * ('plan') from the one it does not have yet. */
  rebeat: 'take' | 'plan' | null
  max_s: number
  /** The compiled prompt was written for another join. */
  stale: boolean
  /** The user's pick, else the newest take. */
  chosen_video_id: number | null
}

export interface DialogLine {
  subject_id: number | null
  voice: string | null
  delivery: string | null
  language: string
  text: string
  /** Set by the server. Only an 'llm' line is ever rewritten. */
  source?: 'llm' | 'user' | null
}

export interface Beat {
  id: number
  panel_id: number
  sort_order: number
  duration_s: number
  action: string
  shot_size: string | null
  angle: string | null
  lens: string | null
  subject_ids: number[]
  camera_motion: string | null
  camera_amplitude: string | null
  camera_speed: string | null
  is_cut: 0 | 1
  dialog: DialogLine[]
  /** What people want when they talk here; the dialogue stage writes the words. */
  exchange: string | null
  sound: string | null
  kind: string | null
  brief: string | null
  prompt: string | null
  prompt_locked: number // 0 | 1 from SQLite
  prompt_source: 'llm' | 'brief' | 'user' | null
  selected_image_id: number | null
  images: BeatImage[]
  light_quality: string | null
  emotional_intent: string | null
  created_at: string
  updated_at: string
}

export const LIGHT_QUALITIES = [
  'hard', 'soft', 'dappled', 'practical', 'window', 'firelight', 'ambient',
] as const
export const CAMERA_MOTIONS = [
  'zoom_in', 'zoom_out', 'push_in', 'pull_out', 'pan_left', 'pan_right',
  'truck_left', 'truck_right', 'tilt_up', 'tilt_down', 'pedestal_up',
  'pedestal_down', 'arc', 'tracking', 'static', 'shake_slight',
  'shake_strong', 'pov', 'roll_cw', 'roll_ccw',
] as const
export const CAMERA_AMPLITUDES = ['small', 'large'] as const
export const CAMERA_SPEEDS = ['slow', 'fast'] as const
export const COMPOSE_STAGES = ['outline', 'scenes', 'shots', 'beats', 'dialogue'] as const
export type ComposeStage = (typeof COMPOSE_STAGES)[number]

/** What a finished rewrite did (`rewrite_complete`). */
export interface RewriteResult {
  shots: number
  beats: number
  kept: {
    panel_id: number
    reason: 'locked' | 'rendered' | 'rendering' | 'images' | 'locked prompt' | 'edited'
  }[]
  scene_ids: number[]
  /** The scene whose last shot changed, when scenes follow it. */
  ends_differently: number | null
  warnings: string[]
  from: { scene_id: number; panel_id: number | null }[]
  scenes_after: boolean
  /** One shot was written again: its beats and lines, or its lines. */
  only: 'shot' | 'dialogue' | null
  follow_story: boolean
}

// One entry in a shot's stackable-lora list (panels.image_loras /
// panels.video_loras), injected into the preset's MS_LORA_STACK node.
export interface LoraEntry {
  name: string
  strength: number
}

export interface Panel {
  id: number
  scene_id: number
  sort_order: number
  action: string
  duration_s: number
  is_turn: 0 | 1
  subtext: string | null
  end_state: string | null
  image_loras: LoraEntry[]
  video_loras: LoraEntry[]
  video_prompt: string | null
  video_prompt_locked: 0 | 1
  video_prompt_source: 'compiled' | 'user' | null
  video_prompt_warnings: string[]
  video_anchor: string | null
  video_compiled_anchor: string | null
  video_compiled_at: string | null
  video_compiled_join: string | null
  join_mode: JoinMode
  selected_video_id: number | null
  plan_source: 'llm' | 'user' | null
  /** A rewrite keeps this shot's text word for word. */
  plan_locked: 0 | 1
  beats_source: 'llm' | 'user' | null
  created_at: string
  updated_at: string
  beats: Beat[]
  videos: PanelVideo[]
  join: PanelJoin
  film: ShotFilm
  // Worked out by the server on every tree load (core/storyboard_plan.py).
  beats_stale: boolean
  prompt_stale: boolean
  /** Its text, beats or lines are the user's: a rewrite of the story keeps them. */
  own_text: boolean
  /** This shot was edited and later shots do not follow it yet. */
  rewrite_due: boolean
}

// `db.get_panel` (used by the PATCH /panels/{id} route) returns every
// panels-table column but never attaches `beats` -- that assembly only
// happens in `get_storyboard_tree`. Mirrors the BeatWithoutImages
// merge-caveat above: callers of patchPanel must merge the beats array
// back in from whatever they already have loaded.
export type PanelWithoutBeats = Omit<
  Panel,
  'beats' | 'videos' | 'join' | 'film' | 'beats_stale' | 'prompt_stale' | 'rewrite_due'
>

export const VIDEO_ANCHORS = ['keeper', 'prev_last'] as const

// `db.get_beat` (used by the PATCH /beats/{id} route) returns every beats-table column but never attaches `images` --
// that assembly only happens in `get_storyboard_tree`. Callers of
// patchBeat must merge the images array back in from
// whatever they already have loaded (Object.assign only overwrites keys
// present on the source object, so the local `images` array is left
// untouched by that merge).
export type BeatWithoutImages = Omit<Beat, 'images'>

export interface Scene {
  id: number
  /** Written from an older premise or outline. */
  story_changed: boolean
  storyboard_id: number
  sort_order: number
  name: string
  setting: string | null
  location: string | null
  time_of_day: string | null
  mood: string | null
  lighting: string | null
  reference_path: string | null
  arc_beats: string[]
  charge_in: number | null
  charge_out: number | null
  function: string | null
  brief: string | null
  /** The scene's score; null = the next compile chooses it. */
  music: string | null
  template_id: string | null
  composed_from: {
    stage: string
    template_id?: string | null
    outline_hash: string
    at: string
  } | null
  template_problems: string[]
  template_warnings: string[]
  outline_stale: boolean
  /** The brief is the user's: rewriting the scenes before keeps it. */
  plan_locked: 0 | 1
  rewrite_due: boolean
  /** What an undo brings back: the scene before its last rewrite, or before
   * its last undo. */
  plan_version: { id: number; reason: 'rewrite' | 'undo'; created_at: string } | null
  panels: Panel[]
}

// scenes.function — mirrors SCENE_FUNCTION_VALUES in
// metascan/core/storyboard_story.py.
export const SCENE_FUNCTIONS = [
  'negotiation', 'confession', 'confrontation', 'reveal', 'arrival',
  'physical_action', 'transit', 'contemplation',
] as const

export interface Subject {
  id: number
  storyboard_id: number
  name: string
  description: string
  lora_name: string | null
  lora_strength: number | null
  reference_path: string | null
  reference_path_2: string | null
  sort_order: number
  voice: string | null
  voice_ref_path: string | null
  // 1 when the first reference picture is a three-view character sheet —
  // the H3 compiler emits the sheet boilerplate (with the panel's actual
  // <Subject N>/<Picture N> labels) and appends the description after it.
  sheet_ref: 0 | 1
  // 1 when the reference picture is the shot's first-person camera vantage
  // (usually a partial torso view) — the H3 compiler merges the shot's
  // beats into a single [Shot 1] with in-shot timestamps and locks the
  // camera to that vantage (POV, static, eye height) for the whole clip.
  pov_ref: 0 | 1
  subject_type: 'character' | 'location' | 'prop'
}

export const SUBJECT_TYPES = ['character', 'location', 'prop'] as const

/** A storyboard in the list (`GET /storyboard`). */
export interface StoryboardCard extends StoryboardSummary {
  shots: number
  filmed: number
  out_of_date: number
  /** The first filmed shot's clip. */
  cover: string | null
  edited_at: string
}

export interface StoryboardSummary {
  id: number
  name: string
  aspect_ratio: string
  target_model: string
  architecture: string
  preset_id: number | null
  base_seed: number
  batch_size: number
  pacing: string
  story_scale: string
  /** The user's own number of shots; null: `story_scale` decides. */
  shot_count: number | null
  geiru_drop: 0 | 1
  auto_rewrite: 0 | 1
  folder_id: string | null
  video_target: string | null
  video_mode: string | null
  video_preset_id: number | null
  video_output_dir: string | null
  video_name_template: string | null
  image_name_template: string | null
  created_at: string
  updated_at: string
}

export interface StoryboardTree extends StoryboardSummary {
  source_text: string | null
  /** The change to the premise or the outline can still be taken back. */
  story_undo: boolean
  style_block: string | null
  negative: string | null
  outline: string | null
  subjects: Subject[]
  scenes: Scene[]
  /** Shots waiting for the clip they continue from. */
  video_waiting: number[]
  /** Update film is running. */
  film_updating: boolean
  /** How many clips a running Export film has joined; null when none runs. */
  film_export: { done: number; total: number } | null
}

export const SHOT_SIZES = ['ECU', 'CU', 'MCU', 'MS', 'MLS', 'WS', 'EWS'] as const
export const ANGLES = ['eye', 'low', 'high', 'overhead', 'dutch', 'ots', 'pov'] as const
export const LENSES = ['wide', 'normal', 'tele', 'macro'] as const
export const ASPECT_RATIOS = ['1:1', '4:3', '16:9', '2.39:1', '9:16'] as const
export const TARGET_MODELS = ['sd', 'pony', 'flux1', 'flux2', 'zimage', 'chroma', 'qwen'] as const
export const PACINGS = ['contemplative', 'standard', 'propulsive'] as const

// storyboards.story_scale — mirrors STORY_SCALES in
// metascan/core/storyboard_story.py, whose plan_lo..plan_hi the labels name.
export const STORY_SCALES = ['short', 'standard', 'extended'] as const
export const STORY_SCALE_LABELS: Record<string, string> = {
  short: 'Short: 4 to 6 shots',
  standard: 'Standard: 8 to 12 shots',
  extended: 'Long: 16 to 24 shots',
}
export const MIN_SHOTS = 2
export const MAX_SHOTS = 24

export interface OutlinePerson {
  name: string
  role?: string | null
  wants?: string | null
  manner?: string | null
}

/** `storyboards.outline`, as far as the UI reads it. */
export interface Outline {
  logline?: string
  tone?: string
  speech?: string | null
  people?: OutlinePerson[]
  arc?: { beat: string; summary: string }[]
}

// ---- H3 video prompt compiler ----

// GET /storyboard/templates — summary shape for the shot-template picker.
export interface ShotTemplateSummary {
  id: string
  function: string
  roles: { id: string; screen_side: string; note: string }[]
  sections: { panel_index: number; duration_s: number; label: string; slot_count: number }[]
  slot_count: number
  duration_s: number
}

export const VIDEO_MODES = ['t2va', 'i2va', 'fl2va', 'ref2va'] as const

// ---- comfy ----

// `db.list_workflow_presets` (backing GET /comfy/presets) always selects
// id, name, kind, bindings, created_at, updated_at -- none of these are
// optional on the wire. `workflow_json` is deliberately omitted from the
// list query (graphs are large); it's only present on the single-preset
// row shape, which no current endpoint exposes.
export type PresetKind = 't2i' | 'ref' | 'ref2v' | 'upscale_image' | 'upscale_video'

export interface WorkflowPreset {
  id: number
  name: string
  kind: PresetKind
  bindings: string
  // Optional dialect association (metascan/core/workflow_validation.py):
  // drives target-specific validation at registration and the mismatch
  // guard in generate_video. Null on legacy/untagged presets.
  video_target: string | null
  video_mode: string | null
  created_at: string
  updated_at: string
}

// A preset row's dialect tag for list/picker labels, e.g. " (minimax·ref2va)".
export function presetTag(p: WorkflowPreset): string {
  if (!p.video_target && !p.video_mode) return ''
  return ` (${[p.video_target, p.video_mode].filter(Boolean).join('·')})`
}

export type JobState = 'queued' | 'running' | 'done' | 'failed' | 'cancelled'

export interface GenerationJob {
  id: number
  preset_id: number
  panel_id: number | null
  beat_id: number | null
  state: JobState
  comfy_prompt_id: string | null
  params: string
  error: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  output_dir: string | null
  i2v_source_path: string | null
  t2i_batch_id: string | null
  upscale_source_path?: string | null
}
