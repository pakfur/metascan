<script setup lang="ts">
import { computed, ref } from 'vue'
import { useDraft } from '../../composables/useDraft'
import { useStoryboardStore } from '../../stores/storyboard'
import type { Beat, DialogLine } from '../../types/storyboard'
import { CAMERA_SETTINGS, settingIsOff } from '../../utils/camera'
import DeleteImagesDialog from './DeleteImagesDialog.vue'
import TextField from './TextField.vue'

// One beat of the selected shot. Keyed by the beat's id.
const props = defineProps<{ beat: Beat; index: number; count: number }>()
const store = useStoryboardStore()
const cast = computed(() => store.tree?.subjects ?? [])

function save(fields: Partial<Beat>): void {
  void store.patchBeatFields(props.beat.id, fields)
}

const { text: seconds, commit: saveSeconds } = useDraft(
  () => String(props.beat.duration_s),
  (t) => {
    const n = Math.max(0.5, Number(t) || props.beat.duration_s)
    seconds.value = String(n)
    save({ duration_s: n })
  },
  true,
)

function toggleCast(id: number): void {
  const ids = props.beat.subject_ids
  save({ subject_ids: ids.includes(id) ? ids.filter((x) => x !== id) : [...ids, id] })
}

// ---- lines -----------------------------------------------------------------
const speakers = (line: DialogLine) =>
  cast.value.filter((s) => s.subject_type === 'character' || s.id === line.subject_id)

function saveLine(at: number, fields: Partial<DialogLine>): void {
  save({ dialog: props.beat.dialog.map((l, i) => (i === at ? { ...l, ...fields } : l)) })
}
function addLine(): void {
  const people = cast.value.filter((s) => s.subject_type === 'character')
  const said = props.beat.dialog
  const speaker =
    people.find((s) => props.beat.subject_ids.includes(s.id) && s.id !== said.at(-1)?.subject_id) ??
    people.find((s) => props.beat.subject_ids.includes(s.id))
  save({
    dialog: [
      ...said,
      {
        subject_id: speaker?.id ?? null,
        voice: null,
        delivery: null,
        language: said.at(-1)?.language ?? 'English',
        text: '',
      },
    ],
  })
}
function removeLine(at: number): void {
  save({ dialog: props.beat.dialog.filter((_, i) => i !== at) })
}

const more = computed(() => {
  const b = props.beat
  return [
    `Sound: ${b.sound || 'none'}`,
    b.emotional_intent && `Acting: ${b.emotional_intent}`,
    b.exchange && `They want: ${b.exchange}`,
    b.is_cut && 'Hard cut',
  ]
    .filter(Boolean)
    .join(' · ')
})

// ---- delete ----------------------------------------------------------------
const deleting = ref(false)
function remove(): void {
  const { beat } = props
  if (beat.images.length) deleting.value = true
  else if (
    !(beat.action.trim() || beat.dialog.length) ||
    confirm(`Delete beat ${props.index + 1}?`)
  )
    void store.removeBeat(beat.id)
}
function confirmDelete(purge: boolean): void {
  deleting.value = false
  void store.removeBeat(props.beat.id, purge)
}
</script>

<template>
  <article class="beat" :data-beat="beat.id" :aria-label="`Beat ${index + 1}`">
    <span class="number">{{ index + 1 }}</span>

    <div class="body">
      <TextField
        :value="beat.action"
        name="What we see"
        placeholder="What we see"
        @save="save({ action: $event })"
      />

      <div
        v-for="(line, i) in beat.dialog"
        :key="i"
        class="line"
        :class="{ other: line.subject_id === null }"
      >
        <select
          :value="line.subject_id ?? ''"
          aria-label="Speaker"
          @change="
            saveLine(i, {
              subject_id: Number(($event.target as HTMLSelectElement).value) || null,
            })
          "
        >
          <option v-for="s in speakers(line)" :key="s.id" :value="s.id">{{ s.name }}</option>
          <option value="">Other voice</option>
        </select>
        <TextField
          v-if="line.subject_id === null"
          :value="line.voice"
          name="Whose voice"
          placeholder="Whose voice"
          line
          @save="saveLine(i, { voice: $event || null })"
        />
        <TextField
          class="say"
          :value="line.text"
          name="What they say"
          placeholder="What they say"
          @save="saveLine(i, { text: $event })"
        />
        <TextField
          :value="line.delivery"
          name="How they say it"
          placeholder="How they say it"
          line
          @save="saveLine(i, { delivery: $event || null })"
        />
        <button
          type="button"
          class="quiet"
          title="Remove line"
          :aria-label="`Remove line ${i + 1}`"
          @click="removeLine(i)"
        >
          ×
        </button>
      </div>

      <div class="chips" role="group" aria-label="In this beat">
        <button
          v-for="s in cast"
          :key="s.id"
          type="button"
          class="chip"
          :class="{ on: beat.subject_ids.includes(s.id) }"
          :aria-pressed="beat.subject_ids.includes(s.id)"
          @click="toggleCast(s.id)"
        >
          {{ s.name }}
        </button>
        <button type="button" class="quiet" @click="addLine">+ Line</button>
      </div>

      <div class="camera">
        <label v-for="c in CAMERA_SETTINGS" :key="c.field">
          <span>{{ c.label }}</span>
          <select
            :value="settingIsOff(beat, c.field) ? '' : (beat[c.field] ?? '')"
            :disabled="settingIsOff(beat, c.field)"
            :title="settingIsOff(beat, c.field) ? 'The camera is still' : undefined"
            @change="save({ [c.field]: ($event.target as HTMLSelectElement).value || null })"
          >
            <option value="">Not set</option>
            <option v-for="o in c.options" :key="o.value" :value="o.value">{{ o.name }}</option>
          </select>
        </label>
      </div>

      <details>
        <summary>{{ more }}</summary>
        <div class="more">
          <TextField
            :value="beat.sound"
            label="Sound"
            placeholder="What we hear besides speech"
            @save="save({ sound: $event || null })"
          />
          <TextField
            :value="beat.emotional_intent"
            label="Visible acting"
            placeholder="What their face and body show"
            @save="save({ emotional_intent: $event || null })"
          />
          <TextField
            :value="beat.exchange"
            label="What they want when they talk (not spoken)"
            placeholder="Anna wants Tom to stay; he avoids answering"
            @save="save({ exchange: $event || null })"
          />
          <TextField
            v-for="(line, i) in beat.dialog"
            :key="i"
            :value="line.language"
            :label="beat.dialog.length > 1 ? `Language of line ${i + 1}` : 'Language of the line'"
            line
            required
            @save="saveLine(i, { language: $event })"
          />
        </div>
        <label class="check">
          <input
            type="checkbox"
            :checked="beat.is_cut === 1"
            @change="save({ is_cut: ($event.target as HTMLInputElement).checked ? 1 : 0 })"
          />
          Hard cut into this beat
        </label>
      </details>
    </div>

    <div class="side">
      <label class="seconds">
        <input
          :value="seconds"
          type="number"
          min="0.5"
          step="0.5"
          aria-label="Seconds"
          @input="seconds = ($event.target as HTMLInputElement).value"
          @change="saveSeconds"
        />
        s
      </label>
      <div>
        <button
          type="button"
          class="quiet"
          title="Move up"
          :aria-label="`Move beat ${index + 1} up`"
          :disabled="index === 0"
          @click="store.moveBeat(beat.panel_id, beat.id, -1)"
        >
          ↑
        </button>
        <button
          type="button"
          class="quiet"
          title="Move down"
          :aria-label="`Move beat ${index + 1} down`"
          :disabled="index === count - 1"
          @click="store.moveBeat(beat.panel_id, beat.id, 1)"
        >
          ↓
        </button>
      </div>
      <button
        type="button"
        class="quiet"
        :disabled="count === 1"
        :title="count === 1 ? 'A shot needs at least one beat' : undefined"
        @click="remove"
      >
        Delete
      </button>
    </div>

    <Teleport to="body">
      <DeleteImagesDialog
        v-if="deleting"
        :title="`Delete beat ${index + 1}?`"
        message="It has generated pictures. Delete them permanently, or keep them in the library?"
        noun="picture"
        :image-count="beat.images.length"
        @purge="confirmDelete(true)"
        @keep="confirmDelete(false)"
        @cancel="deleting = false"
      />
    </Teleport>
  </article>
</template>

<style scoped>
.beat {
  display: grid;
  grid-template-columns: 22px minmax(0, 1fr) 74px;
  gap: 4px 10px;
  padding: 12px 0;
  border-top: 1px solid var(--surface-border);
}

.number {
  padding-top: 7px;
  color: var(--text-color-secondary);
  font-weight: 700;
}

.line {
  display: grid;
  grid-template-columns: 124px minmax(0, 1fr) 160px 24px;
  gap: 6px;
  align-items: start;
  margin-top: 6px;
}

.line.other {
  grid-template-columns: 124px 150px minmax(0, 1fr) 160px 24px;
}

.chips {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
  margin-top: 8px;
}

.chip {
  padding: 2px 9px;
  border: 1px solid var(--surface-border);
  border-radius: 999px;
  background: none;
  color: var(--text-color-secondary);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}

.chip:hover {
  border-color: var(--primary-color);
}

.chip.on {
  border-color: var(--primary-color);
  background: color-mix(in srgb, var(--primary-color) 14%, transparent);
  color: var(--text-color);
}

.camera {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(104px, 1fr));
  gap: 6px;
  margin-top: 9px;
}

.camera span {
  display: block;
  margin-bottom: 2px;
  color: var(--text-color-secondary);
  font-size: 11px;
}

select,
.seconds input {
  width: 100%;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font: inherit;
}

select {
  height: 32px;
  padding: 4px 5px;
  font-size: 13px;
}

.camera select {
  height: 28px;
  font-size: 12px;
}

select:disabled {
  opacity: 0.5;
}

details {
  margin-top: 8px;
}

summary {
  padding: 3px 0;
  color: var(--text-color-secondary);
  font-size: 12px;
  cursor: pointer;
}

summary:hover {
  color: var(--text-color);
}

.more {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 8px;
  margin-top: 6px;
}

.check {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 8px;
  font-size: 13px;
  cursor: pointer;
}

.side {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
}

.seconds {
  display: flex;
  align-items: center;
  gap: 4px;
  color: var(--text-color-secondary);
}

.seconds input {
  padding: 6px 4px;
  text-align: right;
}

.quiet {
  padding: 4px 6px;
  border: none;
  border-radius: 5px;
  background: none;
  color: var(--text-color-secondary);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}

.quiet:hover:not(:disabled) {
  color: var(--primary-color);
}

.quiet:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
</style>
