<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { thumbnailUrl } from '../../api/client'
import { describeScene } from '../../api/storyboard'
import { useToast } from '../../composables/useToast'
import { useStoryboardStore } from '../../stores/storyboard'
import { SCENE_FUNCTIONS, type Scene, type ShotTemplateSummary } from '../../types/storyboard'
import { errorText } from '../../utils/gpuBusy'
import DeleteImagesDialog from './DeleteImagesDialog.vue'
import ReferenceImagePicker from './ReferenceImagePicker.vue'
import TextField from './TextField.vue'

// The scene opened from the list. Keyed by the scene's id.
const props = defineProps<{ scene: Scene }>()
const store = useStoryboardStore()
const scenes = computed(() => store.tree?.scenes ?? [])
const at = computed(() => scenes.value.findIndex((s) => s.id === props.scene.id))
const next = computed(() => scenes.value[at.value + 1] ?? null)

function save(fields: Partial<Scene>): Promise<void> {
  return store.patchSceneFields(props.scene.id, fields)
}
const words = (value: string) => {
  const text = value.replace(/_/g, ' ')
  return text[0].toUpperCase() + text.slice(1)
}

// ---- reference picture -----------------------------------------------------
const picking = ref(false)
const failedThumb = ref<string | null>(null)
const describing = ref(false)

function pick(path: string): void {
  picking.value = false
  failedThumb.value = null // try it again
  void save({ reference_path: path })
}

async function describe(): Promise<void> {
  const { scene } = props
  const before = { setting: scene.setting, lighting: scene.lighting, mood: scene.mood }
  describing.value = true
  try {
    const seen = await describeScene(scene.id)
    await store.patchSceneFields(scene.id, {
      setting: seen.setting,
      lighting: before.lighting || seen.lighting,
      mood: before.mood || seen.mood,
    })
    useToast().show('Described the scene from its picture.', 'success', 10000, {
      action: { label: 'Undo', run: () => void store.patchSceneFields(scene.id, before) },
    })
  } catch (e) {
    store.error = errorText(e)
  } finally {
    describing.value = false
  }
}

// ---- shots -----------------------------------------------------------------
onMounted(() => void store.loadTemplates())
const fits = (t: ShotTemplateSummary) => t.function === props.scene.function
const templates = computed(() =>
  [...store.templates].sort((a, b) => Number(fits(b)) - Number(fits(a))),
)
const templateName = (t: ShotTemplateSummary) =>
  `${fits(t) ? '✓ ' : ''}${words(t.id)} (${t.slot_count} beats, ${t.duration_s} seconds)`

const rebuildDue = computed(() => store.downstreamPromptsFor('shots', props.scene.id)[0] ?? null)

// ---- delete ----------------------------------------------------------------
const deleting = ref(false)
const generated = computed(() =>
  props.scene.panels.reduce(
    (n, p) => n + p.videos.length + p.beats.reduce((m, b) => m + b.images.length, 0),
    0,
  ),
)
function remove(): void {
  const { scene } = props
  if (generated.value) deleting.value = true
  else if (!scene.panels.length || confirm(`Delete scene "${scene.name}" and its shots?`))
    void store.removeScene(scene.id)
}
function confirmDelete(purge: boolean): void {
  deleting.value = false
  void store.removeScene(props.scene.id, purge)
}
async function merge(): Promise<void> {
  if (!next.value) return
  const id = await store.mergeScenes([props.scene.id, next.value.id])
  if (id !== null) store.showScene(id)
}
</script>

<template>
  <div class="scene-editor" data-testid="scene-editor">
    <header>
      <h3>Scene {{ at + 1 }}</h3>
      <button
        v-if="scene.plan_locked"
        type="button"
        class="btn"
        title="Metascan does not change what this scene must do when the story before it changes. Click to let it."
        @click="save({ plan_locked: 0 })"
      >
        🔒 Your text is kept
      </button>
    </header>

    <div class="cells wide">
      <TextField
        :value="scene.name"
        label="Name"
        line
        required
        data-scene-name
        @save="save({ name: $event })"
      />
      <TextField
        :value="scene.music"
        label="Music for the whole scene (N/A for none)"
        placeholder="Metascan chooses"
        line
        @save="save({ music: $event || null })"
      />
    </div>
    <TextField
      :value="scene.brief"
      label="What this scene must do"
      @save="save({ brief: $event || null })"
    />
    <p v-if="scene.arc_beats.length" class="muted">
      Its part in the story: {{ scene.arc_beats.map(words).join(', ') }}
    </p>
    <div class="cells">
      <TextField
        :value="scene.location"
        label="Location"
        line
        @save="save({ location: $event || null })"
      />
      <TextField
        :value="scene.time_of_day"
        label="Time of day"
        line
        @save="save({ time_of_day: $event || null })"
      />
      <TextField
        :value="scene.lighting"
        label="Lighting"
        line
        @save="save({ lighting: $event || null })"
      />
      <TextField :value="scene.mood" label="Mood" line @save="save({ mood: $event || null })" />
    </div>
    <TextField
      :value="scene.setting"
      label="Setting"
      placeholder="What is seen in every shot of this scene"
      @save="save({ setting: $event || null })"
    />

    <div class="reference">
      <img
        v-if="scene.reference_path && failedThumb !== scene.reference_path"
        :src="thumbnailUrl(scene.reference_path)"
        alt="Reference picture of the setting"
        @error="failedThumb = scene.reference_path"
      />
      <span v-else class="muted">
        {{ scene.reference_path ? 'The reference picture is missing.' : 'No reference picture' }}
      </span>
      <button type="button" class="btn" @click="picking = true">
        {{ scene.reference_path ? 'Change picture…' : 'Choose picture…' }}
      </button>
      <template v-if="scene.reference_path">
        <button type="button" class="btn" @click="save({ reference_path: null })">Remove</button>
        <button
          type="button"
          class="btn"
          title="Write the setting from this picture"
          :disabled="describing"
          @click="describe"
        >
          {{ describing ? 'Describing…' : 'Describe it' }}
        </button>
      </template>
    </div>

    <div class="cells wide">
      <label>
        <span>Kind of scene</span>
        <select
          :value="scene.function ?? ''"
          @change="save({ function: ($event.target as HTMLSelectElement).value || null })"
        >
          <option value="">Not set</option>
          <option v-for="f in SCENE_FUNCTIONS" :key="f" :value="f">{{ words(f) }}</option>
        </select>
      </label>
      <label>
        <span>Shot template</span>
        <select
          :value="scene.template_id ?? ''"
          @change="save({ template_id: ($event.target as HTMLSelectElement).value || null })"
        >
          <option value="">None: Metascan decides the shots</option>
          <option v-for="t in templates" :key="t.id" :value="t.id">{{ templateName(t) }}</option>
        </select>
      </label>
    </div>
    <p v-for="m in scene.template_problems" :key="m" class="bad">{{ m }}</p>
    <p v-for="m in scene.template_warnings" :key="m" class="warn">{{ m }}</p>

    <p v-if="rebuildDue" class="due" role="status">
      The shots still follow the old version of this scene. Rebuilding replaces them.
      <button
        type="button"
        class="btn"
        :disabled="store.story.running"
        @click="store.rebuildShots(scene.id)"
      >
        Rebuild the shots
      </button>
      <button type="button" class="btn" @click="store.dismissDownstream(rebuildDue.key)">
        Not now
      </button>
    </p>

    <footer>
      <button
        v-if="!rebuildDue"
        type="button"
        class="btn"
        title="Throw this scene's shots away and write new ones"
        :disabled="store.story.running"
        @click="store.rebuildShots(scene.id)"
      >
        {{ scene.panels.length ? 'Rebuild the shots…' : 'Write the shots' }}
      </button>
      <button
        v-if="next"
        type="button"
        class="btn"
        :title="`Join it with scene ${at + 2}, ${next.name}. All shots stay.`"
        :disabled="store.story.running"
        @click="merge"
      >
        Merge with the next scene
      </button>
      <button type="button" class="btn danger" @click="remove">Delete scene</button>
    </footer>

    <Teleport to="body">
      <ReferenceImagePicker v-if="picking" @select="pick" @close="picking = false" />
      <DeleteImagesDialog
        v-if="deleting"
        :title="`Delete scene &quot;${scene.name}&quot;?`"
        message="It has generated clips or pictures. Delete them permanently, or keep them in the library?"
        noun="file"
        :image-count="generated"
        @purge="confirmDelete(true)"
        @keep="confirmDelete(false)"
        @cancel="deleting = false"
      />
    </Teleport>
  </div>
</template>

<style scoped>
.scene-editor {
  display: flex;
  flex-direction: column;
  gap: 12px;
  max-width: 1040px;
}

header {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 26px;
}

h3 {
  flex: 1;
  margin: 0;
  font-size: 15px;
}

p {
  margin: 0;
  font-size: 13px;
}

.muted {
  color: var(--text-color-secondary);
  font-size: 12px;
}

.bad {
  color: var(--danger-color);
}

.warn {
  color: var(--warn);
}

.cells {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 8px;
}

.cells.wide {
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
}

.cells span {
  display: block;
  margin-bottom: 3px;
  color: var(--text-color-secondary);
  font-size: 12px;
}

select {
  width: 100%;
  height: 32px;
  padding: 4px 6px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font: inherit;
  font-size: 13px;
}

.reference,
.due,
footer {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.reference img {
  height: 64px;
  border-radius: 6px;
}

.due {
  padding: 8px 10px;
  border-radius: 6px;
  background: color-mix(in srgb, var(--warn) 14%, transparent);
}

footer {
  margin-top: 6px;
}

.btn {
  padding: 4px 10px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}

.btn:hover:not(:disabled) {
  background: var(--surface-hover);
}

.btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.danger {
  color: var(--danger-color);
}
</style>
