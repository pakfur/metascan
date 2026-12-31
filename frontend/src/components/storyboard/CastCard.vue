<script setup lang="ts">
import { computed, ref } from 'vue'
import { thumbnailUrl } from '../../api/client'
import { describeSubject, subjectReferences } from '../../api/storyboard'
import type { SubjectDeleteMode, SubjectReferences } from '../../api/storyboard'
import { useToast } from '../../composables/useToast'
import { useStoryboardStore } from '../../stores/storyboard'
import { SUBJECT_TYPES, type Subject } from '../../types/storyboard'
import { errorText } from '../../utils/gpuBusy'
import DeleteSubjectDialog from './DeleteSubjectDialog.vue'
import ReferenceImagePicker from './ReferenceImagePicker.vue'
import TextField from './TextField.vue'

// One person, place or thing of the story. Keyed by its id.
const props = defineProps<{ subject: Subject }>()
const store = useStoryboardStore()

const TYPES: Record<Subject['subject_type'], string> = {
  character: 'Character',
  location: 'Place',
  prop: 'Object',
}
type Slot = 'reference_path' | 'reference_path_2'

async function save(fields: Partial<Subject>): Promise<void> {
  try {
    await store.patchSubjectFields(props.subject.id, fields)
  } catch (e) {
    store.error = errorText(e)
  }
}

// ---- pictures --------------------------------------------------------------
const picking = ref<Slot | null>(null)
const failed = ref<string[]>([])
const shown = (path: string | null): path is string => !!path && !failed.value.includes(path)

function pick(path: string): void {
  const slot = picking.value
  picking.value = null
  failed.value = failed.value.filter((p) => p !== path) // try it again
  if (slot) void save({ [slot]: path })
}

const describing = ref(false)
async function describe(): Promise<void> {
  const { subject } = props
  const before = { description: subject.description, voice: subject.voice }
  describing.value = true
  try {
    const seen = await describeSubject(subject.id)
    await store.patchSubjectFields(subject.id, {
      description: seen.description,
      voice: before.voice || seen.voice,
    })
    useToast().show(`Described ${subject.name} from the picture.`, 'success', 10000, {
      action: {
        label: 'Undo',
        run: () =>
          void store
            .patchSubjectFields(subject.id, before)
            .catch((e) => (store.error = errorText(e))),
      },
    })
  } catch (e) {
    store.error = errorText(e)
  } finally {
    describing.value = false
  }
}

// ---- more ------------------------------------------------------------------
const extras = computed(() => {
  const s = props.subject
  return [
    s.reference_path_2 && 'second picture',
    s.voice_ref_path && 'voice file',
    s.sheet_ref && 'character sheet',
    s.pov_ref && 'point of view',
  ].filter(Boolean)
})

// ---- delete ----------------------------------------------------------------
const used = ref<SubjectReferences | null>(null)
async function askDelete(): Promise<void> {
  try {
    const refs = await subjectReferences(props.subject.id)
    if (refs.beat_ids.length) used.value = refs
    else if (confirm(`Delete ${props.subject.name}?`)) await remove('unlink')
  } catch (e) {
    store.error = errorText(e)
  }
}
async function remove(mode: SubjectDeleteMode): Promise<void> {
  used.value = null
  try {
    await store.removeSubject(props.subject.id, mode)
  } catch (e) {
    store.error = errorText(e)
  }
}
</script>

<template>
  <article class="card" data-testid="cast-card">
    <button
      type="button"
      class="picture"
      :title="subject.reference_path ? 'Change the picture' : 'Choose a picture'"
      :aria-label="`Picture of ${subject.name}`"
      @click="picking = 'reference_path'"
    >
      <img
        v-if="shown(subject.reference_path)"
        :src="thumbnailUrl(subject.reference_path)"
        alt=""
        @error="failed.push(subject.reference_path)"
      />
      <span v-else>{{ subject.reference_path ? 'Missing' : 'Add picture' }}</span>
    </button>
    <div class="text">
      <div class="top">
        <TextField
          class="name"
          :value="subject.name"
          name="Name"
          line
          required
          @save="save({ name: $event })"
        />
        <select
          :value="subject.subject_type"
          aria-label="Kind"
          @change="
            save({
              subject_type: ($event.target as HTMLSelectElement).value as Subject['subject_type'],
            })
          "
        >
          <option v-for="t in SUBJECT_TYPES" :key="t" :value="t">{{ TYPES[t] }}</option>
        </select>
        <button
          type="button"
          class="icon"
          title="Delete"
          :aria-label="`Delete ${subject.name}`"
          @click="askDelete"
        >
          <i class="pi pi-trash" />
        </button>
      </div>
      <TextField
        :value="subject.description"
        label="Looks like"
        @save="save({ description: $event })"
      />
      <TextField
        v-if="subject.subject_type === 'character' || subject.voice"
        :value="subject.voice"
        label="Sounds like"
        line
        @save="save({ voice: $event || null })"
      />
      <div v-if="subject.reference_path || subject.reference_path_2" class="row">
        <button
          type="button"
          class="link"
          title="Write how it looks from the picture"
          :disabled="describing"
          @click="describe"
        >
          {{ describing ? 'Describing…' : 'Describe from the picture' }}
        </button>
        <button
          v-if="subject.reference_path"
          type="button"
          class="link"
          @click="save({ reference_path: null })"
        >
          Remove picture
        </button>
      </div>
      <details>
        <summary>More{{ extras.length ? `: ${extras.join(', ')}` : '' }}</summary>
        <div class="row">
          <img
            v-if="shown(subject.reference_path_2)"
            class="second"
            :src="thumbnailUrl(subject.reference_path_2)"
            alt="Second picture"
            @error="failed.push(subject.reference_path_2)"
          />
          <button type="button" class="link" @click="picking = 'reference_path_2'">
            {{ subject.reference_path_2 ? 'Change second picture…' : 'Add a second picture…' }}
          </button>
          <button
            v-if="subject.reference_path_2"
            type="button"
            class="link"
            @click="save({ reference_path_2: null })"
          >
            Remove
          </button>
        </div>
        <TextField
          :value="subject.voice_ref_path"
          label="Voice file (path of a sound file)"
          line
          @save="save({ voice_ref_path: $event || null })"
        />
        <label class="check">
          <input
            type="checkbox"
            :checked="subject.sheet_ref === 1"
            @change="save({ sheet_ref: ($event.target as HTMLInputElement).checked ? 1 : 0 })"
          />
          The picture is a character sheet: front, back and face
        </label>
        <label class="check">
          <input
            type="checkbox"
            :checked="subject.pov_ref === 1"
            @change="save({ pov_ref: ($event.target as HTMLInputElement).checked ? 1 : 0 })"
          />
          The picture is what the camera sees of its own body. Shots with it are one take from
          these eyes.
        </label>
      </details>
    </div>

    <Teleport to="body">
      <ReferenceImagePicker v-if="picking" @select="pick" @close="picking = null" />
      <DeleteSubjectDialog
        v-if="used"
        :subject-name="subject.name"
        :beat-count="used.beat_ids.length"
        :image-count="used.image_count"
        @choose="remove"
        @cancel="used = null"
      />
    </Teleport>
  </article>
</template>

<style scoped>
.card {
  display: flex;
  gap: 12px;
  min-width: 0;
  padding: 12px;
  border: 1px solid var(--surface-border);
  border-radius: 8px;
  background: var(--surface-card);
}

.picture {
  flex: none;
  width: 72px;
  height: 96px;
  padding: 0;
  overflow: hidden;
  border: 1px dashed var(--surface-border);
  border-radius: 6px;
  background: var(--surface-ground);
  color: var(--text-color-secondary);
  font-size: 11px;
  cursor: pointer;
}

.picture img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.text {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.top,
.row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 12px;
}

.top {
  flex-wrap: nowrap;
  gap: 6px;
}

.name {
  flex: 1;
  font-weight: 600;
}

select {
  height: 32px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font: inherit;
  font-size: 12px;
}

.icon {
  padding: 6px;
  border: none;
  background: none;
  color: var(--text-color-secondary);
  cursor: pointer;
}

.icon:hover {
  color: var(--danger-color);
}

.link {
  padding: 0;
  border: none;
  background: none;
  color: var(--primary-color);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}

.link:disabled {
  opacity: 0.6;
  cursor: default;
}

summary {
  color: var(--text-color-secondary);
  font-size: 12px;
  cursor: pointer;
}

details > :not(summary) {
  margin-top: 8px;
}

.second {
  width: 36px;
  height: 48px;
  border-radius: 4px;
  object-fit: cover;
}

.check {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  font-size: 12px;
  line-height: 1.4;
}
</style>
