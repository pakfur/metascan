<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { listPresets } from '../../api/comfy'
import { fetchConfig } from '../../api/config'
import { useStoryboardStore } from '../../stores/storyboard'
import { PACINGS, VIDEO_MODES, type WorkflowPreset } from '../../types/storyboard'
import { errorText } from '../../utils/gpuBusy'
import ModalShell from './ModalShell.vue'
import TextField from './TextField.vue'

// The settings most stories never need. Each is saved when it changes.
const emit = defineEmits<{ close: [] }>()
const store = useStoryboardStore()
const board = computed(() => store.tree!)

const MODES: Record<string, string> = {
  ref2va: 'From reference pictures',
  t2va: 'From text only',
  i2va: 'From a first frame',
  fl2va: 'From a first and a last frame',
}
const PACE: Record<string, string> = {
  contemplative: 'Calm: 6 to 8 seconds per beat',
  standard: 'Standard: 4 to 5 seconds per beat',
  propulsive: 'Fast: 2 to 3 seconds per beat',
}

const workflows = ref<WorkflowPreset[]>([])
const folders = ref<string[]>([])
const failure = ref<string | null>(null)
onMounted(async () => {
  try {
    workflows.value = (await listPresets()).filter((p) => p.kind === 'ref2v')
    // The one library folder, or the folders of an older config.
    const config = await fetchConfig()
    const root = typeof config.library_root === 'string' ? config.library_root.trim() : ''
    const dirs = (config.directories as { filepath: string }[] | undefined) ?? []
    folders.value = root ? [root] : dirs.map((d) => d.filepath).filter(Boolean)
  } catch (e) {
    failure.value = errorText(e)
  }
})
const workflow = computed(
  () => workflows.value.find((p) => p.id === board.value.video_preset_id) ?? null,
)

async function save(fields: Parameters<typeof store.patchStoryboardFields>[0]): Promise<void> {
  store.error = null
  await store.patchStoryboardFields(fields)
  // Shown here: the page's bar is under this dialog.
  failure.value = store.error
  store.error = null
}

function chooseWorkflow(id: number): void {
  const mode = workflows.value.find((p) => p.id === id)?.video_mode
  void save({
    video_preset_id: id || null,
    video_target: 'minimax',
    ...(mode ? { video_mode: mode } : {}),
  })
}
function saveSeed(text: string): void {
  if (/^\d{1,10}$/.test(text)) void save({ base_seed: Number(text) })
  else failure.value = 'The base seed is a whole number.'
}
const value = (e: Event) => (e.target as HTMLSelectElement).value
const ticked = (e: Event) => ((e.target as HTMLInputElement).checked ? 1 : 0)
</script>

<template>
  <ModalShell width="560px" @close="emit('close')">
    <h3>Advanced settings</h3>
    <p class="muted">Set once. Most stories never need these.</p>
    <p v-if="failure" class="bad" role="alert">{{ failure }}</p>
    <div class="fields" data-testid="advanced">
      <label>
        <span>Video workflow</span>
        <select
          :value="board.video_preset_id ?? 0"
          @change="chooseWorkflow(Number(value($event)))"
        >
          <option :value="0">None: nothing can be filmed</option>
          <option v-for="p in workflows" :key="p.id" :value="p.id">{{ p.name }}</option>
        </select>
      </label>
      <label>
        <span>Video mode</span>
        <select
          :value="board.video_mode ?? ''"
          :disabled="!!workflow?.video_mode"
          :title="workflow?.video_mode ? 'The workflow is made for this mode' : undefined"
          @change="save({ video_mode: value($event) })"
        >
          <option v-if="!board.video_mode" value="">Not set</option>
          <option v-for="m in VIDEO_MODES" :key="m" :value="m">{{ MODES[m] ?? m }}</option>
        </select>
      </label>
      <label>
        <span>Pace of shots written from now on</span>
        <select :value="board.pacing" @change="save({ pacing: value($event) })">
          <option v-for="p in PACINGS" :key="p" :value="p">{{ PACE[p] }}</option>
        </select>
      </label>
      <TextField :value="String(board.base_seed)" label="Base seed" line required @save="saveSeed" />
      <TextField
        :value="board.video_name_template"
        label="File name prefix (%m-%d is the date)"
        placeholder="%m-%d-%y_"
        line
        @save="save({ video_name_template: $event || null })"
      />
      <label>
        <span>Output folder</span>
        <select
          :value="board.video_output_dir ?? ''"
          @change="save({ video_output_dir: value($event) || null })"
        >
          <option value="">Default</option>
          <option v-for="d in folders" :key="d" :value="d">{{ d }}</option>
          <option
            v-if="board.video_output_dir && !folders.includes(board.video_output_dir)"
            :value="board.video_output_dir"
          >
            {{ board.video_output_dir }} (no longer in the library)
          </option>
        </select>
      </label>
    </div>
    <label class="check">
      <input
        type="checkbox"
        :checked="board.geiru_drop === 1"
        @change="save({ geiru_drop: ticked($event) })"
      />
      <span>
        Hide weak last frames where shots continue
        <small>The next clip starts 0.7 seconds earlier and covers them.</small>
      </span>
    </label>
    <label class="check">
      <input
        type="checkbox"
        :checked="board.auto_rewrite === 1"
        @change="save({ auto_rewrite: ticked($event) })"
      />
      <span>
        Rewrite later shots when I change one
        <small>
          Only shots in the same scene that are not filmed and that you did not write. Off: they are
          marked, and you decide.
        </small>
      </span>
    </label>
    <template #actions>
      <button type="button" class="msh-btn msh-btn--primary" @click="emit('close')">Done</button>
    </template>
  </ModalShell>
</template>

<style scoped>
h3 {
  margin: 0 0 4px;
  font-size: 18px;
}

p {
  margin: 0 0 14px;
  font-size: 13px;
}

.muted,
small {
  color: var(--text-color-secondary);
}

.bad {
  color: var(--danger-color);
}

.fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.fields label > span {
  display: block;
  margin-bottom: 3px;
  color: var(--text-color-secondary);
  font-size: 12px;
}

select {
  width: 100%;
  height: 32px;
  padding: 0 6px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font: inherit;
  font-size: 13px;
}

.check {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin-top: 14px;
  font-size: 13px;
  line-height: 1.4;
}

.check input {
  margin-top: 2px;
}

small {
  display: block;
  font-size: 12px;
}
</style>
