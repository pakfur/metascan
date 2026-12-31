<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import Menu from 'primevue/menu'
import type { MenuItem } from 'primevue/menuitem'
import { useStoryboardStore } from '../../stores/storyboard'
import type { Panel, Scene } from '../../types/storyboard'
import BeatRow from './BeatRow.vue'
import LoraListEditor from './LoraListEditor.vue'
import ModalShell from './ModalShell.vue'
import RewriteShotDialog from './RewriteShotDialog.vue'
import TextField from './TextField.vue'
import VideoPromptDialog from './VideoPromptDialog.vue'

// The selected shot. Keyed by the shot's id.
const props = defineProps<{ panel: Panel; scene: Scene }>()
const store = useStoryboardStore()
const root = ref<HTMLElement | null>(null)
const number = computed(() => store.shotNumbers.get(props.panel.id) ?? 1)

const round = (n: number) => Math.round(n * 10) / 10
const seconds = computed(() => round(props.panel.beats.reduce((n, b) => n + b.duration_s, 0)))
const tooLong = computed(() => seconds.value > round(props.panel.join.max_s))

function save(fields: Partial<Panel>): void {
  void store.patchPanelFields(props.panel.id, fields)
}

async function addBeat(): Promise<void> {
  const id = await store.addBeat(props.panel.id)
  await nextTick()
  root.value?.querySelector<HTMLElement>(`[data-beat="${id}"] textarea`)?.focus()
}

const open = ref<'rewrite' | 'prompt' | 'loras' | null>(null)
const menu = ref<InstanceType<typeof Menu> | null>(null)
const warnings = computed(() => props.panel.video_prompt_warnings.length)
const menuItems = computed<MenuItem[]>(() => [
  {
    label: warnings.value ? `Video prompt (${warnings.value} to check)` : 'Video prompt',
    icon: 'pi pi-file',
    command: () => (open.value = 'prompt'),
  },
  {
    label: props.panel.video_loras.length ? `LoRAs (${props.panel.video_loras.length})` : 'LoRAs',
    icon: 'pi pi-sliders-h',
    command: () => (open.value = 'loras'),
  },
])
</script>

<template>
  <div ref="root" class="shot-editor" data-testid="shot-editor">
    <header>
      <h3>
        Shot {{ number }}
        <small>
          in {{ scene.name
          }}<template v-if="panel.beats.length"
            >, <span :class="{ long: tooLong }">{{ seconds }} seconds</span></template
          >
          <span v-if="tooLong" class="long"> (a clip holds {{ round(panel.join.max_s) }})</span>
        </small>
      </h3>
      <button
        v-if="panel.own_text"
        type="button"
        class="btn"
        data-testid="own-text"
        title="Metascan does not rewrite this shot when the story around it changes. Click to let it."
        @click="store.handBack(panel.id)"
      >
        🔒 Your text is kept
      </button>
      <button
        type="button"
        class="btn"
        :disabled="store.story.running || !panel.action.trim()"
        @click="open = 'rewrite'"
      >
        {{ panel.beats.length ? 'Rewrite…' : 'Write the beats…' }}
      </button>
      <button
        type="button"
        class="btn"
        aria-label="More shot actions"
        title="More shot actions"
        @click="menu?.toggle($event)"
      >
        ⋯
      </button>
      <Menu ref="menu" :model="menuItems" :popup="true" />
    </header>

    <div data-shot-action>
      <TextField
        :value="panel.action"
        label="What happens"
        placeholder="One or two sentences. Metascan writes the beats."
        required
        @save="save({ action: $event })"
      />
    </div>
    <details>
      <summary>
        Story details{{ panel.end_state ? `: ends with “${panel.end_state}”` : '' }}
      </summary>
      <TextField
        :value="panel.end_state"
        label="How the shot ends (the next shot starts here)"
        @save="save({ end_state: $event || null })"
      />
      <TextField
        :value="panel.subtext"
        label="What it means but does not show"
        @save="save({ subtext: $event || null })"
      />
      <label class="check">
        <input
          type="checkbox"
          :checked="panel.is_turn === 1"
          @change="save({ is_turn: ($event.target as HTMLInputElement).checked ? 1 : 0 })"
        />
        This shot is the turning point of its scene
      </label>
    </details>

    <div class="beats">
      <BeatRow
        v-for="(b, i) in panel.beats"
        :key="b.id"
        :beat="b"
        :index="i"
        :count="panel.beats.length"
      />
    </div>
    <button type="button" class="add" @click="addBeat">+ Beat</button>

    <Teleport to="body">
      <RewriteShotDialog
        v-if="open === 'rewrite'"
        :panel="panel"
        :number="number"
        @close="open = null"
      />
      <VideoPromptDialog
        v-if="open === 'prompt'"
        :panel="panel"
        :number="number"
        @close="open = null"
      />
      <ModalShell v-if="open === 'loras'" @close="open = null">
        <LoraListEditor
          :label="`LoRAs for shot ${number}`"
          :entries="panel.video_loras"
          @change="save({ video_loras: $event })"
        />
        <template #actions>
          <button type="button" class="msh-btn" @click="open = null">Close</button>
        </template>
      </ModalShell>
    </Teleport>
  </div>
</template>

<style scoped>
.shot-editor {
  max-width: 1040px;
}

header {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}

h3 {
  flex: 1;
  min-width: 0;
  margin: 0;
  font-size: 15px;
}

h3 small {
  color: var(--text-color-secondary);
  font-size: 13px;
  font-weight: 400;
}

.long {
  color: var(--danger-color);
}

.btn {
  flex: none;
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

details {
  margin-top: 8px;
}

details > :not(summary) {
  margin-top: 8px;
}

summary {
  color: var(--text-color-secondary);
  font-size: 12px;
  cursor: pointer;
}

summary:hover {
  color: var(--text-color);
}

.check {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  cursor: pointer;
}

.beats {
  margin-top: 14px;
}

.add {
  padding: 4px 8px;
  border: none;
  background: none;
  color: var(--text-color-secondary);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}

.add:hover {
  color: var(--primary-color);
}
</style>
