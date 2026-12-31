<script setup lang="ts">
import { computed, ref } from 'vue'
import { useDraft } from '../../composables/useDraft'
import { useStoryboardStore } from '../../stores/storyboard'
import { VIDEO_ANCHORS, type Panel } from '../../types/storyboard'
import { copyToClipboard } from '../../utils/clipboard'
import ModalShell from './ModalShell.vue'

const props = defineProps<{ panel: Panel; number: number }>()
const emit = defineEmits<{ (e: 'close'): void }>()
const store = useStoryboardStore()

const { text, commit } = useDraft(
  () => props.panel.video_prompt,
  (t) => void store.patchPanelFields(props.panel.id, { video_prompt: t }),
  true,
)
const own = computed(() => props.panel.video_prompt_locked === 1)
const note = computed(() => {
  if (own.value)
    return props.panel.prompt_stale || props.panel.join.stale
      ? 'You wrote this prompt for an older version of the shot. It does not follow the beats.'
      : 'You wrote this prompt. It does not follow the beats.'
  if (!props.panel.video_prompt) return 'Metascan writes it from the beats before it films the shot.'
  return 'Written from the beats and kept in step with them. If you edit it here, it stops following them.'
})

// A first frame, for the video modes that take one.
const anchored = computed(() => ['i2va', 'fl2va'].includes(store.tree?.video_mode ?? ''))
const ANCHORS: Record<string, string> = {
  keeper: 'The chosen picture',
  prev_last: 'The end of the shot before',
}

const copied = ref(false)
async function copy(): Promise<void> {
  await copyToClipboard(text.value)
  copied.value = true
  setTimeout(() => (copied.value = false), 1500)
}
</script>

<template>
  <ModalShell width="760px" @close="emit('close')">
    <h3>Video prompt, shot {{ number }}</h3>
    <p>{{ note }}</p>
    <p v-if="panel.join.first_action && !own">
      To follow on from the end of shot {{ number - 1 }}, it starts with:
      {{ panel.join.first_action }}
    </p>
    <ul v-if="panel.video_prompt_warnings.length">
      <li v-for="(w, i) in panel.video_prompt_warnings" :key="i">{{ w }}</li>
    </ul>
    <label v-if="anchored">
      Starts from
      <select
        :value="panel.video_anchor ?? ''"
        @change="
          store.patchPanelFields(panel.id, {
            video_anchor: ($event.target as HTMLSelectElement).value || null,
          })
        "
      >
        <option value="">Nothing</option>
        <option v-for="a in VIDEO_ANCHORS" :key="a" :value="a">{{ ANCHORS[a] }}</option>
      </select>
    </label>
    <textarea
      v-if="panel.video_prompt || own"
      v-model="text"
      rows="16"
      spellcheck="false"
      aria-label="Video prompt"
      @change="commit"
    />
    <template #actions>
      <button type="button" class="msh-btn msh-btn--primary" @click="emit('close')">Close</button>
      <button
        v-if="own"
        type="button"
        class="msh-btn"
        title="Replace it with one written from the beats"
        @click="store.patchPanelFields(panel.id, { video_prompt_locked: 0 })"
      >
        Follow the beats again
      </button>
      <button type="button" class="msh-btn" :disabled="!text" @click="copy">
        {{ copied ? 'Copied' : 'Copy' }}
      </button>
    </template>
  </ModalShell>
</template>

<style scoped>
h3 {
  margin: 0 0 8px;
  font-size: 18px;
}

p,
label {
  margin: 0 0 10px;
  color: var(--text-color-secondary);
  font-size: 13px;
  line-height: 1.5;
}

ul {
  margin: 0 0 10px;
  padding: 8px 10px 8px 26px;
  border-radius: 6px;
  background: color-mix(in srgb, var(--warn) 14%, transparent);
  color: var(--warn);
  font-size: 12px;
  line-height: 1.5;
}

textarea {
  display: block;
  width: 100%;
  padding: 10px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-ground);
  color: var(--text-color);
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 12px;
  line-height: 1.6;
  resize: vertical;
}

select {
  padding: 5px 8px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-ground);
  color: var(--text-color);
}
</style>
