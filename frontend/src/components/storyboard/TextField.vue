<script setup lang="ts">
import { useDraft } from '../../composables/useDraft'

// A text field that grows with its text and saves when the user leaves it. Give it
// a `:key` with the id of what it edits.
const props = defineProps<{
  value: string | null | undefined
  label?: string
  /** For a field without a visible label. */
  name?: string
  placeholder?: string
  required?: boolean
  /** One paragraph: Enter saves. */
  line?: boolean
}>()
const emit = defineEmits<{ (e: 'save', text: string): void }>()

const { text, commit } = useDraft(
  () => props.value,
  (t) => emit('save', t),
  props.required,
)
function onEnter(e: KeyboardEvent): void {
  if (!props.line || e.isComposing) return
  e.preventDefault()
  ;(e.target as HTMLElement).blur()
}
</script>

<template>
  <label class="tf">
    <span v-if="label">{{ label }}</span>
    <textarea
      v-model="text"
      rows="1"
      :aria-label="name"
      :placeholder="placeholder"
      @change="commit"
      @blur="commit"
      @keydown.enter="onEnter"
    />
  </label>
</template>

<style scoped>
.tf {
  display: block;
  min-width: 0;
}

.tf span {
  display: block;
  margin-bottom: 3px;
  color: var(--text-color-secondary);
  font-size: 12px;
}

.tf textarea {
  display: block;
  width: 100%;
  min-height: 32px;
  max-height: 60vh;
  padding: 6px 8px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font: inherit;
  font-size: 13px;
  line-height: 1.4;
  resize: none;
  field-sizing: content;
}

/* No field-sizing (Firefox): two lines, and the user can drag it larger. */
@supports not (field-sizing: content) {
  .tf textarea {
    min-height: 48px;
    resize: vertical;
  }
}

.tf textarea:focus-visible {
  outline: 2px solid var(--primary-color);
  outline-offset: -1px;
}
</style>
