<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useStoryboardStore } from '../../stores/storyboard'
import { listPresets } from '../../api/comfy'
import { fetchConfig } from '../../api/config'
import { describeSubject, subjectReferences } from '../../api/storyboard'
import type { SubjectDeleteMode, SubjectReferences } from '../../api/storyboard'
import { ApiError, thumbnailUrl } from '../../api/client'
import ReferenceImagePicker from './ReferenceImagePicker.vue'
import TextEditPopup from './TextEditPopup.vue'
import DeleteSubjectDialog from './DeleteSubjectDialog.vue'
import {
  ASPECT_RATIOS,
  VIDEO_TARGETS,
  VIDEO_MODES,
  PACINGS,
  STORY_SCALES,
  STORY_SCALE_LABELS,
  SUBJECT_TYPES,
  presetTag,
} from '../../types/storyboard'
import type { WorkflowPreset } from '../../types/storyboard'

const PACING_LABELS: Record<string, string> = {
  contemplative: 'Contemplative — long held shots, ~6–8s per beat',
  standard: 'Standard — most drama, ~4–5s per beat',
  propulsive: 'Propulsive — chase/argument energy, ~2–3s per beat',
}

const emit = defineEmits<{ close: [] }>()
const store = useStoryboardStore()

// ---- storyboard fields (commit as a batch on Save) ----------------------

const name = ref('')
const aspectRatio = ref('')
const pacing = ref('standard')
const storyScale = ref('standard')
const baseSeed = ref(0)
const notes = ref('')
const videoTarget = ref<string | null>(null)
const videoMode = ref<string | null>(null)
const videoPresetId = ref<number | null>(null)
const videoOutputDir = ref<string | null>(null)
const videoNameTemplate = ref('')
const geiruDrop = ref(true)
const autoRewrite = ref(true)

// Library directories from config.json — the only valid choices for the
// video output directory (the backend 400s anything else).
const libraryDirs = ref<string[]>([])

const presets = ref<WorkflowPreset[]>([])
const presetsLoading = ref(true)
const saving = ref(false)
const fieldsError = ref<string | null>(null)

// Snapshot of the last-saved (or last-loaded) values, used to build a
// changed-fields-only PATCH body. Deliberately a plain object (not a
// ref) -- it's write-only bookkeeping, never rendered.
let original = {
  name: '',
  aspectRatio: '',
  pacing: 'standard',
  storyScale: 'standard',
  baseSeed: 0,
  notesVal: '',
  videoTarget: null as string | null,
  videoMode: null as string | null,
  videoPresetId: null as number | null,
  videoOutputDir: null as string | null,
  videoNameTemplate: '',
  geiruDrop: true,
  autoRewrite: true,
}

function seedFromTree(): void {
  const t = store.tree
  if (!t) return
  name.value = t.name
  aspectRatio.value = t.aspect_ratio
  pacing.value = t.pacing
  storyScale.value = t.story_scale
  baseSeed.value = t.base_seed
  notes.value = t.notes ?? ''
  videoTarget.value = t.video_target
  videoMode.value = t.video_mode
  videoPresetId.value = t.video_preset_id
  videoOutputDir.value = t.video_output_dir
  videoNameTemplate.value = t.video_name_template ?? ''
  geiruDrop.value = t.geiru_drop === 1
  autoRewrite.value = t.auto_rewrite === 1
  original = {
    name: name.value,
    aspectRatio: aspectRatio.value,
    pacing: pacing.value,
    storyScale: storyScale.value,
    baseSeed: baseSeed.value,
    notesVal: notes.value,
    videoTarget: videoTarget.value,
    videoMode: videoMode.value,
    videoPresetId: videoPresetId.value,
    videoOutputDir: videoOutputDir.value,
    videoNameTemplate: videoNameTemplate.value,
    geiruDrop: geiruDrop.value,
    autoRewrite: autoRewrite.value,
  }
}

const ref2vPresets = computed(() => presets.value.filter((p) => p.kind === 'ref2v'))

onMounted(async () => {
  seedFromTree()
  presetsLoading.value = true
  try {
    presets.value = await listPresets()
  } catch {
    // Non-fatal: the preset select just falls back to "None" + existing id.
    presets.value = []
  } finally {
    presetsLoading.value = false
  }
  try {
    const config = await fetchConfig()
    // The library root when one is set, else the legacy directory list
    // (backend/config.py::get_directories reads them the same way).
    const root = typeof config.library_root === 'string' ? config.library_root.trim() : ''
    const dirs = (config.directories as { filepath: string }[] | undefined) ?? []
    libraryDirs.value = root ? [root] : dirs.map((d) => d.filepath).filter(Boolean)
  } catch {
    // Non-fatal: the dir select falls back to "Default" + the existing value.
    libraryDirs.value = []
  }
})

async function saveFields(): Promise<void> {
  if (!store.tree) return
  fieldsError.value = null

  const body: Partial<{
    name: string
    aspect_ratio: string
    pacing: string
    story_scale: string
    base_seed: number
    notes: string | null
    video_target: string | null
    video_mode: string | null
    video_preset_id: number | null
    video_output_dir: string | null
    video_name_template: string | null
    geiru_drop: 0 | 1
    auto_rewrite: 0 | 1
  }> = {}

  const trimmedName = name.value.trim()
  if (trimmedName !== original.name) body.name = trimmedName
  if (aspectRatio.value !== original.aspectRatio) body.aspect_ratio = aspectRatio.value
  if (pacing.value !== original.pacing) body.pacing = pacing.value
  if (storyScale.value !== original.storyScale) body.story_scale = storyScale.value
  if (baseSeed.value !== original.baseSeed) body.base_seed = baseSeed.value
  if (notes.value !== original.notesVal) body.notes = notes.value
  // Selecting "None" sends an explicit `null` clear -- the backend honors
  // it (exclude_unset=True) instead of silently dropping it, so it must
  // count as a real changed field too, or "None + nothing else changed"
  // would hit the empty-body early return below and never save.
  if (videoTarget.value !== original.videoTarget) body.video_target = videoTarget.value
  if (videoMode.value !== original.videoMode) body.video_mode = videoMode.value
  // Same "None" -> explicit-clear diff handling as video_target above.
  if (videoPresetId.value !== original.videoPresetId) {
    body.video_preset_id = videoPresetId.value
  }
  if (videoOutputDir.value !== original.videoOutputDir) {
    body.video_output_dir = videoOutputDir.value
  }
  // Blank template -> explicit null clear (nullable column).
  if (videoNameTemplate.value.trim() !== original.videoNameTemplate) {
    body.video_name_template = videoNameTemplate.value.trim() || null
  }

  if (geiruDrop.value !== original.geiruDrop) body.geiru_drop = geiruDrop.value ? 1 : 0
  if (autoRewrite.value !== original.autoRewrite) body.auto_rewrite = autoRewrite.value ? 1 : 0

  if (Object.keys(body).length === 0) return

  saving.value = true
  store.error = null
  try {
    await store.patchStoryboardFields(body)
    // The setting changes how every joined shot is timed.
    if (body.geiru_drop !== undefined && !store.error) await store.refresh()
    if (store.error) {
      fieldsError.value = store.error
      store.error = null
    } else {
      // patchStoryboardFields merges the saved fields onto store.tree in
      // place -- re-seed from it so `original` tracks what's now persisted.
      seedFromTree()
    }
  } finally {
    saving.value = false
  }
}

// ---- subjects (commit per-field on change) -------------------------------

const subjectErrors = ref<Record<number, string | null>>({})

function describeError(e: unknown): string {
  return e instanceof ApiError ? e.message : e instanceof Error ? e.message : String(e)
}

async function commitSubjectField(id: number, body: Record<string, unknown>): Promise<void> {
  subjectErrors.value[id] = null
  try {
    await store.patchSubjectFields(id, body)
  } catch (e) {
    subjectErrors.value[id] = describeError(e)
  }
}

function onSubjectName(id: number, e: Event): void {
  void commitSubjectField(id, { name: (e.target as HTMLInputElement).value })
}

function onSubjectDescription(id: number, e: Event): void {
  void commitSubjectField(id, { description: (e.target as HTMLInputElement).value })
}

function onSubjectVoice(id: number, e: Event): void {
  const val = (e.target as HTMLInputElement).value.trim()
  void commitSubjectField(id, { voice: val || null })
}

function onSubjectVoiceRefPath(id: number, e: Event): void {
  const val = (e.target as HTMLInputElement).value.trim()
  void commitSubjectField(id, { voice_ref_path: val || null })
}

function referenceField(slot: 1 | 2): 'reference_path' | 'reference_path_2' {
  return slot === 1 ? 'reference_path' : 'reference_path_2'
}

function onSubjectReferencePath(id: number, e: Event, slot: 1 | 2 = 1): void {
  const val = (e.target as HTMLInputElement).value.trim()
  void commitSubjectField(id, { [referenceField(slot)]: val || null })
}

// ---- reference image picker ---------------------------------------------

// Subject + slot the picker is currently open for, or null when closed.
// A single picker instance serves both reference rows.
const picker = ref<{ id: number; slot: 1 | 2 } | null>(null)

// Per-subject record of the reference_path whose thumbnail failed to load.
// Keyed by the path itself so a subsequent path change retries naturally.
// Slot 1 and slot 2 track separately since a subject can have both set.
const refThumbFailed = ref<Record<number, string>>({})
const refThumbFailed2 = ref<Record<number, string>>({})

function onRefThumbError(id: number, path: string, slot: 1 | 2 = 1): void {
  if (slot === 1) refThumbFailed.value[id] = path
  else refThumbFailed2.value[id] = path
}

function onPickReference(path: string): void {
  const target = picker.value
  picker.value = null
  if (target != null) void commitSubjectField(target.id, { [referenceField(target.slot)]: path })
}

function onClearReference(id: number, slot: 1 | 2 = 1): void {
  void commitSubjectField(id, { [referenceField(slot)]: null })
}

// ---- describe from refs --------------------------------------------------

// storyboard_subjects.sheet_ref: the first reference picture is a
// three-view character sheet. The H3 compiler emits the sheet boilerplate
// with the panel's ACTUAL <Subject N>/<Picture N> labels and appends the
// description after it — so the description holds only the extra identity
// detail (clothing, props, ...), never the boilerplate itself.
function onSheetRefChange(id: number, e: Event): void {
  const checked = (e.target as HTMLInputElement).checked
  void commitSubjectField(id, { sheet_ref: checked ? 1 : 0 })
}

// storyboard_subjects.pov_ref: the reference picture is the shot's
// first-person camera vantage (usually a partial torso view). Any shot
// containing this subject compiles as a single merged [Shot 1] with
// in-shot beat timestamps and an eye-height POV camera lock.
function onPovRefChange(id: number, e: Event): void {
  const checked = (e.target as HTMLInputElement).checked
  void commitSubjectField(id, { pov_ref: checked ? 1 : 0 })
}

// storyboard_subjects.subject_type: character | location | prop. Drives the
// beats-stage roster (characters only) and the shot-template role binder.
function onSubjectTypeChange(id: number, e: Event): void {
  void commitSubjectField(id, { subject_type: (e.target as HTMLSelectElement).value })
}

const describing = ref<Record<number, boolean>>({})
const describeResult = ref<Record<number, { description: string; voice: string | null }>>({})
const describeErrors = ref<Record<number, string>>({})

async function onDescribeSubject(id: number): Promise<void> {
  describing.value[id] = true
  delete describeErrors.value[id]
  try {
    describeResult.value[id] = await describeSubject(id)
  } catch (e) {
    describeErrors.value[id] = describeError(e)
  } finally {
    describing.value[id] = false
  }
}

async function onApplyDescribe(id: number): Promise<void> {
  const result = describeResult.value[id]
  if (!result) return
  const subject = store.tree?.subjects.find((s) => s.id === id)
  const body: Record<string, unknown> = { description: result.description }
  if (result.voice && !(subject?.voice ?? '').trim()) {
    body.voice = result.voice
  }
  await commitSubjectField(id, body)
  delete describeResult.value[id]
}

function onDismissDescribe(id: number): void {
  delete describeResult.value[id]
}

// A subject referenced by any beat (cast or dialog line) gets the
// three-way prompt (DeleteSubjectDialog); an unreferenced one just
// confirms. Either way the server strips every non-text reference.
const deleteSubjectPending = ref<{ id: number; refs: SubjectReferences } | null>(null)

async function onDeleteSubject(id: number): Promise<void> {
  let refs: SubjectReferences
  try {
    refs = await subjectReferences(id)
  } catch (e) {
    subjectErrors.value[id] = describeError(e)
    return
  }
  if (refs.beat_ids.length === 0) {
    if (!confirm('Delete this subject?')) return
    await runDeleteSubject(id, 'unlink')
    return
  }
  deleteSubjectPending.value = { id, refs }
}

async function runDeleteSubject(id: number, mode: SubjectDeleteMode): Promise<void> {
  deleteSubjectPending.value = null
  try {
    await store.removeSubject(id, mode)
    delete subjectErrors.value[id]
  } catch (e) {
    subjectErrors.value[id] = describeError(e)
  }
}

const newSubjectName = ref('')
const newSubjectDescription = ref('')
const addSubjectError = ref<string | null>(null)

async function onAddSubject(): Promise<void> {
  const nm = newSubjectName.value.trim()
  if (!nm) return
  addSubjectError.value = null
  try {
    await store.addSubject({ name: nm, description: newSubjectDescription.value.trim() })
    newSubjectName.value = ''
    newSubjectDescription.value = ''
  } catch (e) {
    addSubjectError.value = describeError(e)
  }
}

function close(): void {
  emit('close')
}
</script>

<template>
  <div class="dialog-overlay" @click.self="close">
    <div class="dialog-card">
      <h3>Storyboard settings</h3>

      <section class="section">
        <h4>Fields</h4>

        <div class="field">
          <label for="ss-name">Name</label>
          <TextEditPopup title="Name" :value="name" @save="name = $event">
            <InputText id="ss-name" v-model="name" />
          </TextEditPopup>
        </div>

        <div class="field-row">
          <div class="field">
            <label for="ss-ar">Aspect ratio</label>
            <select id="ss-ar" v-model="aspectRatio">
              <option v-for="ar in ASPECT_RATIOS" :key="ar" :value="ar">{{ ar }}</option>
            </select>
          </div>
          <div class="field">
            <label for="ss-seed">Base seed</label>
            <input id="ss-seed" v-model.number="baseSeed" type="number" />
          </div>
        </div>

        <div class="field">
          <label for="ss-pacing">Pacing</label>
          <select id="ss-pacing" v-model="pacing">
            <option v-for="p in PACINGS" :key="p" :value="p">{{ PACING_LABELS[p] }}</option>
          </select>
        </div>

        <div class="field">
          <label for="ss-scale">Story length</label>
          <select id="ss-scale" v-model="storyScale">
            <option v-for="s in STORY_SCALES" :key="s" :value="s">
              {{ STORY_SCALE_LABELS[s] }}
            </option>
          </select>
          <span class="hint">
            Applies on the next Compose run — re-run outline/scenes/shots to regenerate the arc
            at the new length.
          </span>
        </div>

        <div class="field">
          <label for="ss-notes">Notes</label>
          <textarea id="ss-notes" v-model="notes" rows="2" />
        </div>

        <div class="field-row">
          <div class="field">
            <label for="ss-video-target">Video target</label>
            <select id="ss-video-target" v-model="videoTarget">
              <option :value="null">None</option>
              <option v-for="t in VIDEO_TARGETS" :key="t" :value="t">MiniMax H3</option>
            </select>
          </div>
          <div class="field">
            <label for="ss-video-mode">Video mode</label>
            <select id="ss-video-mode" v-model="videoMode">
              <option :value="null">None</option>
              <option v-for="m in VIDEO_MODES" :key="m" :value="m">{{ m.toUpperCase() }}</option>
            </select>
          </div>
        </div>

        <div class="field">
          <label for="ss-video-preset">Video workflow preset</label>
          <select id="ss-video-preset" v-model="videoPresetId" :disabled="presetsLoading">
            <option :value="null">None</option>
            <option v-for="p in ref2vPresets" :key="p.id" :value="p.id">
              {{ p.name }}{{ presetTag(p) }}
            </option>
          </select>
        </div>

        <div class="field">
          <label for="ss-video-dir">Video output directory</label>
          <select id="ss-video-dir" v-model="videoOutputDir">
            <option :value="null">Default (metascan data directory)</option>
            <option v-for="d in libraryDirs" :key="d" :value="d">{{ d }}</option>
            <option
              v-if="videoOutputDir && !libraryDirs.includes(videoOutputDir)"
              :value="videoOutputDir"
            >
              {{ videoOutputDir }} (no longer configured)
            </option>
          </select>
        </div>

        <div class="field">
          <label for="ss-video-name">Video name prefix</label>
          <TextEditPopup
            title="Video name prefix"
            :value="videoNameTemplate"
            @save="videoNameTemplate = $event"
          >
            <input
              id="ss-video-name"
              v-model="videoNameTemplate"
              type="text"
              placeholder="e.g. %m-%d-%y_"
            />
          </TextEditPopup>
        </div>
        <span class="hint">
          The prefix is prepended to rendered clip filenames and expands strftime
          date tokens (%m, %d, %y, %Y, %H, %M) at generation time.
        </span>
        <label class="geiru-row">
          <input v-model="geiruDrop" type="checkbox" />
          Remake the end of a clip when the next shot continues from it (Geiru drop)
        </label>
        <span class="hint">
          Hides H3's weak last frames at the join: the next clip starts 0.7 seconds earlier and the
          joined scene leaves that much out of the clip before it.
        </span>
        <label class="geiru-row">
          <input v-model="autoRewrite" type="checkbox" />
          Rewrite later shots automatically
        </label>
        <span class="hint">
          A few seconds after you edit a shot, the shots after it that you did not write, lock or
          render are brought in line with it, and video prompts that are out of date are compiled
          again. Off: they are only marked, and "Rewrite from here" does it.
        </span>

        <p v-if="fieldsError" class="error">{{ fieldsError }}</p>

        <div class="section-actions">
          <button class="btn-primary" :disabled="saving" @click="saveFields">
            {{ saving ? 'Saving…' : 'Save' }}
          </button>
        </div>
      </section>

      <section class="section">
        <h4>Subjects</h4>

        <div v-for="s in store.tree?.subjects ?? []" :key="s.id" class="subject-row">
          <div class="subject-row-fields">
            <TextEditPopup
              class="subject-name"
              title="Subject name"
              :value="s.name"
              @save="commitSubjectField(s.id, { name: $event })"
            >
              <input
                type="text"
                :value="s.name"
                placeholder="Name"
                @change="onSubjectName(s.id, $event)"
              />
            </TextEditPopup>
            <TextEditPopup
              class="subject-desc"
              title="Subject description"
              :value="s.description"
              @save="commitSubjectField(s.id, { description: $event })"
            >
              <input
                type="text"
                :value="s.description"
                placeholder="Description"
                @change="onSubjectDescription(s.id, $event)"
              />
            </TextEditPopup>
            <button
              type="button"
              class="remove-btn"
              title="Delete subject"
              @click="onDeleteSubject(s.id)"
            >
              &times;
            </button>
          </div>
          <div class="subject-row-fields">
            <TextEditPopup
              class="subject-voice"
              title="Voice"
              :value="s.voice"
              @save="commitSubjectField(s.id, { voice: $event.trim() || null })"
            >
              <input
                type="text"
                :value="s.voice ?? ''"
                placeholder="Voice (e.g. narrator, husky alto)"
                @change="onSubjectVoice(s.id, $event)"
              />
            </TextEditPopup>
            <TextEditPopup
              class="subject-voice"
              title="Voice ref (audio path)"
              :value="s.voice_ref_path"
              @save="commitSubjectField(s.id, { voice_ref_path: $event.trim() || null })"
            >
              <input
                type="text"
                :value="s.voice_ref_path ?? ''"
                placeholder="Voice ref (audio path)"
                @change="onSubjectVoiceRefPath(s.id, $event)"
              />
            </TextEditPopup>
          </div>
          <div class="subject-ref-row">
            <img
              v-if="s.reference_path && refThumbFailed[s.id] !== s.reference_path"
              :src="thumbnailUrl(s.reference_path)"
              alt=""
              class="ref-thumb"
              @error="onRefThumbError(s.id, s.reference_path)"
            />
            <div v-else class="ref-thumb ref-thumb-empty" title="No reference image">
              <span>—</span>
            </div>
            <TextEditPopup
              class="subject-ref"
              title="Reference image path"
              :value="s.reference_path"
              @save="commitSubjectField(s.id, { reference_path: $event.trim() || null })"
            >
              <input
                type="text"
                :value="s.reference_path ?? ''"
                placeholder="Reference image path"
                @change="onSubjectReferencePath(s.id, $event)"
              />
            </TextEditPopup>
            <button type="button" class="browse-btn" @click="picker = { id: s.id, slot: 1 }">
              Browse…
            </button>
            <button
              v-if="s.reference_path"
              type="button"
              class="remove-btn"
              title="Clear reference image"
              @click="onClearReference(s.id)"
            >
              &times;
            </button>
          </div>
          <div class="subject-ref-row">
            <img
              v-if="s.reference_path_2 && refThumbFailed2[s.id] !== s.reference_path_2"
              :src="thumbnailUrl(s.reference_path_2)"
              alt=""
              class="ref-thumb"
              @error="onRefThumbError(s.id, s.reference_path_2, 2)"
            />
            <div v-else class="ref-thumb ref-thumb-empty" title="No second reference image">
              <span>—</span>
            </div>
            <TextEditPopup
              class="subject-ref"
              title="Second reference image path"
              :value="s.reference_path_2"
              @save="commitSubjectField(s.id, { reference_path_2: $event.trim() || null })"
            >
              <input
                type="text"
                :value="s.reference_path_2 ?? ''"
                placeholder="Second reference image path"
                @change="onSubjectReferencePath(s.id, $event, 2)"
              />
            </TextEditPopup>
            <button type="button" class="browse-btn" @click="picker = { id: s.id, slot: 2 }">
              Browse…
            </button>
            <button
              v-if="s.reference_path_2"
              type="button"
              class="remove-btn"
              title="Clear second reference image"
              @click="onClearReference(s.id, 2)"
            >
              &times;
            </button>
          </div>

          <div class="describe-row">
            <button
              type="button"
              class="describe-btn"
              :disabled="(!s.reference_path && !s.reference_path_2) || describing[s.id]"
              @click="onDescribeSubject(s.id)"
            >
              {{ describing[s.id] ? 'Describing…' : 'Describe from refs' }}
            </button>
            <span class="hint">First call may take up to a minute while the model loads.</span>
          </div>
          <div class="describe-row">
            <label :for="`s-type-${s.id}`" class="hint">Type</label>
            <select
              :id="`s-type-${s.id}`"
              class="subject-type-select"
              :value="s.subject_type"
              @change="onSubjectTypeChange(s.id, $event)"
            >
              <option v-for="t in SUBJECT_TYPES" :key="t" :value="t">{{ t }}</option>
            </select>
          </div>
          <div class="describe-row">
            <label class="sheet-check">
              <input
                type="checkbox"
                :checked="s.sheet_ref === 1"
                @change="onSheetRefChange(s.id, $event)"
              />
              Reference is a 3-view character sheet (full front, full back, face)
            </label>
            <span class="hint">
              The video prompt describes the sheet itself; use Description for extra
              identity detail (clothing, props).
            </span>
          </div>
          <div class="describe-row">
            <label class="sheet-check">
              <input
                type="checkbox"
                :checked="s.pov_ref === 1"
                @change="onPovRefChange(s.id, $event)"
              />
              Reference is the POV camera vantage (viewer's own body, e.g. torso)
            </label>
            <span class="hint">
              Shots with this subject compile as one continuous eye-height POV
              shot with timed beats.
            </span>
          </div>
          <p v-if="describeErrors[s.id]" class="error inline">{{ describeErrors[s.id] }}</p>

          <div v-if="describeResult[s.id]" class="describe-card">
            <label>Description</label>
            <textarea readonly rows="3" :value="describeResult[s.id]!.description" />
            <template v-if="describeResult[s.id]!.voice">
              <label>Voice</label>
              <div class="describe-voice">{{ describeResult[s.id]!.voice }}</div>
            </template>
            <div class="describe-actions">
              <button type="button" class="btn-secondary" @click="onApplyDescribe(s.id)">
                Apply
              </button>
              <button type="button" class="btn-secondary" @click="onDismissDescribe(s.id)">
                Dismiss
              </button>
            </div>
          </div>

          <p v-if="subjectErrors[s.id]" class="error inline">{{ subjectErrors[s.id] }}</p>
        </div>

        <div v-if="(store.tree?.subjects.length ?? 0) === 0" class="empty-msg">
          No subjects yet.
        </div>

        <div class="add-subject-row">
          <TextEditPopup
            class="add-subject-grow"
            title="Name"
            :value="newSubjectName"
            @save="newSubjectName = $event"
          >
            <input v-model="newSubjectName" type="text" placeholder="Name" />
          </TextEditPopup>
          <TextEditPopup
            class="add-subject-grow"
            title="Description"
            :value="newSubjectDescription"
            @save="newSubjectDescription = $event"
          >
            <input v-model="newSubjectDescription" type="text" placeholder="Description" />
          </TextEditPopup>
          <button
            type="button"
            class="add-btn"
            :disabled="!newSubjectName.trim()"
            @click="onAddSubject"
          >
            Add subject
          </button>
        </div>
        <p v-if="addSubjectError" class="error inline">{{ addSubjectError }}</p>
      </section>

      <div class="dialog-actions">
        <button class="btn-secondary" @click="close">Close</button>
      </div>
    </div>

    <ReferenceImagePicker
      v-if="picker !== null"
      @select="onPickReference"
      @close="picker = null"
    />
    <DeleteSubjectDialog
      v-if="deleteSubjectPending"
      :subject-name="store.tree?.subjects.find((s) => s.id === deleteSubjectPending!.id)?.name ?? ''"
      :beat-count="deleteSubjectPending.refs.beat_ids.length"
      :image-count="deleteSubjectPending.refs.image_count"
      @choose="runDeleteSubject(deleteSubjectPending!.id, $event)"
      @cancel="deleteSubjectPending = null"
    />
  </div>
</template>

<style scoped>
.geiru-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  cursor: pointer;
}

.dialog-overlay {
  position: fixed;
  inset: 0;
  z-index: 900;
  background: rgba(0, 0, 0, 0.5);
  display: flex;
  align-items: center;
  justify-content: center;
}

.dialog-card {
  background: var(--surface-section);
  border-radius: 12px;
  padding: 22px 28px 24px;
  width: 640px;
  max-width: 92vw;
  max-height: 88vh;
  overflow-y: auto;
  box-shadow: 0 20px 60px rgba(0, 0, 0, 0.3);
}

h3 {
  margin: 0 0 14px;
  font-size: 18px;
  color: var(--text-color);
}

.section {
  padding: 14px 0;
  border-top: 1px solid var(--surface-border);
}

.section:first-of-type {
  padding-top: 0;
  border-top: none;
}

h4 {
  margin: 0 0 12px;
  font-size: 14px;
  color: var(--text-color);
}

.field {
  margin-bottom: 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.field-row {
  display: flex;
  gap: 12px;
}

.field-row .field {
  flex: 1;
}

label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-color-secondary);
}

select,
input[type='number'],
input[type='text'],
textarea {
  padding: 6px 10px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font-size: 13px;
  font-family: inherit;
  width: 100%;
  box-sizing: border-box;
}

select:focus,
input:focus,
textarea:focus {
  outline: none;
  border-color: var(--primary-color);
}

textarea {
  resize: vertical;
}

.section-actions {
  display: flex;
  margin-top: 6px;
}

.subject-row {
  padding: 10px;
  border: 1px solid var(--surface-border);
  border-radius: 8px;
  margin-bottom: 10px;
}

.subject-row-fields {
  display: flex;
  gap: 8px;
  align-items: center;
}

.subject-name {
  flex: 1;
  min-width: 0;
}

.subject-desc {
  flex: 2;
  min-width: 0;
}

.subject-voice {
  flex: 1;
  min-width: 0;
}

.subject-ref-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
}

.describe-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 8px;
}

.subject-type-select {
  padding: 4px 8px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font-size: 13px;
  font-family: inherit;
}

.sheet-check {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 400;
  color: var(--text-color);
  cursor: pointer;
  flex-shrink: 0;
  text-transform: none;
}

.describe-btn {
  padding: 6px 12px;
  background: var(--surface-ground);
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  color: var(--text-color);
  font-size: 13px;
  cursor: pointer;
  flex-shrink: 0;
  white-space: nowrap;
}

.describe-btn:hover:not(:disabled) {
  background: var(--surface-hover);
}

.describe-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.hint {
  font-size: 11px;
  color: var(--text-color-secondary);
}

.describe-card {
  margin-top: 8px;
  padding: 10px;
  border: 1px solid var(--surface-border);
  border-radius: 8px;
  background: var(--surface-ground);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.describe-card label {
  font-size: 11px;
}

.describe-card textarea {
  resize: vertical;
}

.describe-voice {
  padding: 6px 10px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font-size: 13px;
}

.describe-actions {
  display: flex;
  gap: 8px;
}

.subject-ref {
  flex: 1;
  min-width: 0;
}

.ref-thumb {
  width: 44px;
  height: 44px;
  object-fit: cover;
  border-radius: 6px;
  border: 1px solid var(--surface-border);
  flex-shrink: 0;
  display: block;
}

.ref-thumb-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--surface-card);
  color: var(--text-color-secondary);
  font-size: 14px;
}

.browse-btn {
  padding: 6px 12px;
  background: var(--surface-ground);
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  color: var(--text-color);
  font-size: 13px;
  cursor: pointer;
  flex-shrink: 0;
  white-space: nowrap;
}

.browse-btn:hover {
  background: var(--surface-hover);
}

.remove-btn {
  background: none;
  border: none;
  color: var(--text-color-secondary);
  font-size: 18px;
  cursor: pointer;
  padding: 0 4px;
  line-height: 1;
  flex-shrink: 0;
}

.remove-btn:hover {
  color: var(--danger-color, #e53e3e);
}

.empty-msg {
  padding: 12px;
  text-align: center;
  color: var(--text-color-secondary);
  font-size: 13px;
}

.add-subject-row {
  display: flex;
  gap: 8px;
  margin-top: 4px;
}

/* TextEditPopup roots take over the inputs' old flex-item role. */
.add-subject-grow {
  flex: 1;
  min-width: 0;
}

.add-btn {
  padding: 6px 16px;
  background: var(--primary-color);
  border: none;
  border-radius: 6px;
  color: #fff;
  font-size: 13px;
  cursor: pointer;
  flex-shrink: 0;
}

.add-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.error {
  color: var(--danger-color, #e53e3e);
  font-size: 13px;
  margin: 4px 0 0;
}

.error.inline {
  margin-top: 6px;
}

.dialog-actions {
  display: flex;
  gap: 10px;
  margin-top: 16px;
}

.btn-primary {
  padding: 8px 20px;
  background: var(--primary-color);
  border: none;
  border-radius: 6px;
  color: #fff;
  font-size: 14px;
  font-weight: 600;
  cursor: pointer;
}
.btn-primary:hover:not(:disabled) {
  opacity: 0.9;
}
.btn-primary:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.btn-secondary {
  padding: 8px 20px;
  background: var(--surface-ground);
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  color: var(--text-color);
  font-size: 14px;
  cursor: pointer;
}
.btn-secondary:hover {
  background: var(--surface-hover);
}
</style>
