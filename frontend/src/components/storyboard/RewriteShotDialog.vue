<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useStoryboardStore } from '../../stores/storyboard'
import type { Panel } from '../../types/storyboard'
import ModalShell from './ModalShell.vue'

const props = defineProps<{ panel: Panel; number: number }>()
const emit = defineEmits<{ (e: 'close'): void }>()
const store = useStoryboardStore()

const wish = ref('')
const only = ref<'shot' | 'dialogue'>('shot')
const replaceLines = ref(false)
const written = computed(() => props.panel.beats.length > 0)
const ownLines = computed(() =>
  props.panel.beats.some((b) => b.dialog.some((l) => l.source !== 'llm' && l.text.trim())),
)
const field = ref<HTMLTextAreaElement | null>(null)
onMounted(() => field.value?.focus())

function run(): void {
  emit('close')
  void store.rewriteShot(props.panel.id, {
    only: only.value,
    wish: wish.value.trim() || undefined,
    replace_lines: ownLines.value && replaceLines.value,
  })
}
</script>

<template>
  <ModalShell width="480px" @close="emit('close')">
    <h3>{{ written ? `Rewrite shot ${number}` : `Write the beats of shot ${number}` }}</h3>
    <label class="wish">
      <span>{{ written ? 'What should be different?' : 'Anything to keep in mind?' }} (optional)</span>
      <textarea
        ref="field"
        v-model="wish"
        rows="3"
        maxlength="2000"
        placeholder="Make her more nervous"
      />
    </label>
    <template v-if="written">
      <label><input v-model="only" type="radio" value="shot" /> Beats and dialogue</label>
      <label><input v-model="only" type="radio" value="dialogue" /> Dialogue only</label>
      <label v-if="ownLines">
        <input v-model="replaceLines" type="checkbox" /> Replace the lines I wrote too
      </label>
    </template>
    <template #actions>
      <button type="button" class="msh-btn msh-btn--primary" @click="run">
        {{ written ? 'Rewrite' : 'Write' }}
      </button>
      <button type="button" class="msh-btn" @click="emit('close')">Cancel</button>
    </template>
  </ModalShell>
</template>

<style scoped>
h3 {
  margin: 0 0 12px;
  font-size: 18px;
}

label {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 8px;
  font-size: 13px;
}

.wish {
  display: block;
}

.wish span {
  display: block;
  margin-bottom: 4px;
  color: var(--text-color-secondary);
  font-size: 12px;
}

textarea {
  width: 100%;
  padding: 6px 8px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-ground);
  color: var(--text-color);
  font: inherit;
  resize: vertical;
}
</style>
