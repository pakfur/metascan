import type { Grade } from './judgments'
import type { AdapterWriterId } from './writers'
/**
 * The EDITABLE copy of the dialog's form kept on each clip. Seeded from the
 * request at ingest, loaded when the clip is clicked, autosaved into as the
 * user edits. Deliberately separate from I2vVideo's as-rendered fields
 * (prompt_used, seed, quality, steps, …), which describe what actually
 * produced the video and never change. The server always sends a complete
 * one: for a clip that predates the column it builds it from those facts,
 * which is the only time a value here can be null.
 */
export interface I2vFormState {
  idea: string
  prompt: string
  duration_s: number | null
  quality: 'fast' | 'quality' | null
  megapixels: number | null
  // Native 768p: the render's short edge (MiniMax H3's canvas); null or
  // absent = sized by `megapixels`, which the form keeps either way.
  short_edge?: number | null
  // The form's step selection. Null when the clip was a Fast render, which
  // sends no step count.
  steps: number | null
  seed: number | null
  loras: { name: string; strength: number }[]
  // Découpage cadence the clip was made with; null = single take.
  template_id: string | null
}

/**
 * Select options plus a value that is no longer among them — a clip made
 * with a duration since removed from config must still show what it used,
 * not a blank select that silently saves the first option.
 */
export function withCurrentOption(options: number[], current: number): number[] {
  if (!Number.isFinite(current) || options.includes(current)) return options
  return [...options, current].sort((a, b) => a - b)
}

export interface I2vVideo {
  id: number
  source_path: string
  file_path: string
  prompt_used: string | null
  idea: string | null
  seed: number | null
  duration_s: number | null
  quality: string | null
  width: number | null
  height: number | null
  // Sampler steps actually applied: null for Fast renders and for a High
  // quality preset with no MS_STEPS node (its baked-in count was used).
  steps: number | null
  // Wall-clock render seconds; null for clips ingested before it existed.
  render_s: number | null
  preset_id: number | null
  comfy_prompt_id: string | null
  created_at: string
  is_favorite: boolean
  // ✓ pass / ✗ fail, null when ungraded (independent of is_favorite).
  grade?: Grade | null
  // As-rendered facts, null for clips ingested before they were recorded.
  megapixels: number | null
  loras: { name: string; strength: number }[] | null
  form_state: I2vFormState
}

/** One running batch run, as GET /api/i2v/batches and the i2v channel's batch_* frames carry it. */
export interface I2vBatch {
  batch_id: string
  // POSIX; compare to a Media path through a normaliser.
  source_path: string
  phase: 'writing' | 'rendering'
  batch: number
  total_batches: number
  queued: number
  total_videos: number
}

/** Body of POST /api/i2v/batches: one render's form plus the run's shape. */
export interface I2vBatchBody {
  source_path: string
  // Empty: the run writes batch 1's prompt itself.
  prompt: string
  idea: string
  duration_s: number
  quality: 'fast' | 'quality'
  seed: number
  seed_policy: 'fixed' | 'increment' | 'decrement' | 'random'
  batch_size: number
  count_per_batch: number
  megapixels: number
  short_edge?: number | null
  loras: { name: string; strength: number }[]
  writer?: I2vWriter
  steps?: number
  template_id?: string | null
  category_ids?: number[]
  writer_id?: string
  draft_prompt?: string
  writer_model?: string | null
  // "Add non-diegetic music": false writes the music field of every prompt
  // the run writes as N/A.
  music?: boolean
}

/**
 * GET /api/i2v/jobs/{id}: what a queued / running video was submitted with,
 * for its placeholder tile's read-only view. The caption and the form come
 * from the server's memory, so they are null after a restart.
 */
export interface I2vPendingJob {
  job_id: number
  state: string | null
  source_path: string | null
  created_at: string | null
  started_at: string | null
  caption: string | null
  prompt: string | null
  seed: number | null
  duration_s: number | null
  quality: 'fast' | 'quality' | null
  steps: number | null
  megapixels: number | null
  short_edge?: number | null
  width: number | null
  height: number | null
  loras: { name: string; strength: number }[]
  template_id: string | null
  writer_id: string | null
  writer_model: string | null
}

export interface I2vConfig {
  fast_preset_id: number | null
  quality_preset_id: number | null
  durations: number[]
  default_duration: number
  default_quality: 'fast' | 'quality'
  megapixels: number[]
  default_megapixels: number
  /** 768: the dialog starts on Native 768p; null: on default_megapixels. */
  default_short_edge?: number | null
  steps: number[]
  default_steps: number
  // Clip placement: '' root = the default layout under comfy.output_root.
  // A set root is relative to the library root (one saved before that rule
  // may still be absolute).
  output_root: string
  // The library folder, null while none is set.
  library_root: string | null
  // output_root written relative to library_root; null when blank or outside it.
  output_root_relative: string | null
  output_prefix: string
  // Run limits: batches per run, videos per batch, batches in flight.
  max_batch_size: number
  max_count_per_batch: number
  window: number
  // Whether the configured High quality preset binds MS_STEPS.
  quality_steps_supported: boolean
}

// One lint finding the server can rewrite without a model call.
export interface I2vFix {
  code: 'camera_phrase' | 'speech_format'
  message: string
  original: string
  replacement: string
}

export interface I2vLintReport {
  warnings: string[]
  fixes: I2vFix[]
  // The prompt with every fix applied; null when there is nothing to fix.
  fixed_prompt: string | null
}

export interface I2vJobChip {
  state: 'queued' | 'running' | 'failed'
  // A cancel request is in flight; the tile's button is disabled until
  // the job_update → cancelled event (or the request failing) settles it.
  cancelling?: boolean
  value?: number
  max?: number
  error?: string | null
}

export interface I2vTemplateBeat {
  start_s: number
  end_s: number
  transition: 'continuous' | 'cut' | 'j_cut'
  cast: string[]
  speaker: string | null
  camera: {
    shot_size: string
    angle: string
    camera_motion: string
    camera_amplitude: string | null
    camera_speed: string | null
    lens: string | null
  }
  note: string
}

/** One découpage template from data/i2v_templates/, as GET /api/i2v/templates returns it. */
export interface I2vTemplate {
  id: string
  name: string
  description: string
  duration_s: number
  look: string
  soundscape_hint: string
  roles: { id: string; note: string }[]
  beats: I2vTemplateBeat[]
  available: boolean
  unavailable_reason: string | null
}

const MOTION_GLYPH: Record<string, string> = {
  static: '·',
  push_in: '⇢',
  pull_out: '⇠',
  zoom_in: '+',
  zoom_out: '−',
  pan_left: '←',
  pan_right: '→',
  truck_left: '⇐',
  truck_right: '⇒',
  tilt_up: '↑',
  tilt_down: '↓',
  pedestal_up: '⇑',
  pedestal_down: '⇓',
  arc: '↻',
  tracking: '⇶',
  shake_slight: '≈',
  shake_strong: '≋',
  roll_cw: '↷',
  roll_ccw: '↶',
}

/**
 * The read-only cadence strip under the Cadence select: one chip per beat,
 * e.g. "0–4s · OTS MS · ⇒", "4–5s · CU · CUT", "5–10s · MS · J-CUT ⇠".
 * Pure, so it is reviewable by reading (there is no frontend test runner).
 */
export function cadenceChips(t: I2vTemplate): { label: string; kind: I2vTemplateBeat['transition'] }[] {
  return t.beats.map((b) => {
    const size = b.camera.angle === 'ots' ? `OTS ${b.camera.shot_size}` : b.camera.shot_size
    const how = b.transition === 'cut' ? 'CUT ' : b.transition === 'j_cut' ? 'J-CUT ' : ''
    const motion = MOTION_GLYPH[b.camera.camera_motion] ?? b.camera.camera_motion
    const speaker = b.speaker ? ` · ${b.speaker} speaks` : ''
    return {
      label: `${b.start_s}–${b.end_s}s · ${size} · ${how}${motion}${speaker}`,
      kind: b.transition,
    }
  })
}

/**
 * Display-only mirror of metascan/core/i2v_compiler.py::i2v_dims, so the
 * dialog can preview the output size before submitting. The backend stays
 * authoritative — it recomputes from the source's real dimensions. Mirrors
 * the VIDEO_TARGET_CAPS precedent in types/storyboard.ts; keep the two in
 * step if the Python changes.
 */
export const I2V_DIM_MULTIPLE = 32

export function i2vDims(
  srcW: number,
  srcH: number,
  megapixels: number,
  multiple: number = I2V_DIM_MULTIPLE,
): { width: number; height: number } | null {
  if (srcW <= 0 || srcH <= 0 || megapixels <= 0) return null
  const aspect = srcW / srcH
  const budget = megapixels * 1_000_000
  const snap = (v: number) => Math.max(multiple, Math.round(v / multiple) * multiple)
  const centre = Math.round(Math.sqrt(budget * aspect) / multiple)
  let best: { score: number; width: number; height: number } | null = null
  for (let step = -2; step <= 2; step++) {
    const width = Math.max(1, centre + step) * multiple
    const height = snap(width / aspect)
    const score =
      10 * Math.abs(Math.log(width / height / aspect)) +
      Math.abs(Math.log((width * height) / budget))
    if (!best || score < best.score) best = { score, width, height }
  }
  return best ? { width: best.width, height: best.height } : null
}

/**
 * Mirror of i2v_compiler.py::i2v_native_dims (Native 768p): the short edge
 * at 768, the long edge by aspect on the grid, at most 1344 (a wider source
 * shortens the short edge instead). Display only; the server recomputes.
 */
export const I2V_NATIVE_SHORT_EDGE = 768
export const I2V_NATIVE_LONG_EDGE_MAX = 1344

export function i2vNativeDims(
  srcW: number,
  srcH: number,
  shortEdge: number = I2V_NATIVE_SHORT_EDGE,
  maxLong: number = I2V_NATIVE_LONG_EDGE_MAX,
  multiple: number = I2V_DIM_MULTIPLE,
): { width: number; height: number } | null {
  if (srcW <= 0 || srcH <= 0) return null
  const ratio = Math.max(srcW, srcH) / Math.min(srcW, srcH)
  const snap = (v: number) => Math.max(multiple, Math.round(v / multiple) * multiple)
  let long = snap(shortEdge * ratio)
  let short = shortEdge
  if (long > maxLong) {
    long = maxLong
    short = Math.min(shortEdge, snap(maxLong / ratio))
  }
  return srcW >= srcH ? { width: long, height: short } : { width: short, height: long }
}

export const I2V_QUALITY_LABEL: Record<string, string> = {
  fast: 'Fast (turbo)',
  quality: 'High quality',
}

/** "47s", "4m 07s", "1h 02m" — compact wall-clock duration. */
export function formatRenderTime(seconds: number): string {
  const total = Math.max(0, Math.round(seconds))
  if (total < 60) return `${total}s`
  const pad = (n: number) => String(n).padStart(2, '0')
  if (total < 3600) return `${Math.floor(total / 60)}m ${pad(total % 60)}s`
  return `${Math.floor(total / 3600)}h ${pad(Math.floor((total % 3600) / 60))}m`
}

/**
 * i2v_videos.created_at is SQLite's datetime('now'): UTC, space-separated,
 * no zone marker. Parsed as-is a browser reads it as LOCAL time, so the
 * marker is added here before formatting into the viewer's locale.
 */
export function formatI2vTimestamp(raw: string | null | undefined): string {
  if (!raw) return ''
  const iso = /([zZ]|[+-]\d\d:?\d\d)$/.test(raw) ? raw : `${raw.replace(' ', 'T')}Z`
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return raw
  return d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

/** The three lines of the per-clip details label under each video tile. */
export function i2vVideoDetails(v: I2vVideo): {
  quality: string
  timing: string
  generated: string
} {
  const name = v.quality ? (I2V_QUALITY_LABEL[v.quality] ?? v.quality) : 'Unknown quality'
  const quality = v.steps ? `${name} · ${v.steps} steps` : name
  const length = v.duration_s != null ? `${v.duration_s}s clip` : 'clip'
  const timing =
    v.render_s != null ? `${length} · rendered in ${formatRenderTime(v.render_s)}` : length
  return { quality, timing, generated: formatI2vTimestamp(v.created_at) }
}

/** The base writer, or an I2V prompt-writer adapter (`adapter:<id>`). */
export type I2vWriter = 'base' | AdapterWriterId

export const I2V_WRITERS: { id: I2vWriter; label: string }[] = [{ id: 'base', label: 'Base' }]

/**
 * What Generate prompt wrote, kept until it no longer describes the form. It is
 * never written into the form: the Prompt box owns the text, this only lets
 * Generate say which writer drafted it and what the draft was.
 */
export interface I2vDraft {
  text: string
  writer_id: string
  /** The VLM model that wrote it (lineage). */
  writer_model: string | null
  /** What the draft was written for; a different one means a different prompt. */
  idea: string
  templateId: string
}
