<script setup lang="ts">
import { ref } from 'vue'
import DirectoryPicker from './DirectoryPicker.vue'

// A folder inside the library, written relative to the library root: the
// T2I and I2V output roots. The text box takes only a relative path (the
// server refuses anything else on save and in the preview) and Browse
// walks the library alone. Empty means the default location.
const props = defineProps<{
  modelValue: string
  // The library folder; null while none is set (the field is then locked).
  libraryRoot: string | null
  pickerTitle: string
  placeholder: string
}>()
const emit = defineEmits<{ 'update:modelValue': [value: string] }>()

const showPicker = ref(false)

function onPick(path: string) {
  emit('update:modelValue', path)
  showPicker.value = false
}
</script>

<template>
  <span class="root-row">
    <span class="scope" :title="libraryRoot ?? ''">Library /</span>
    <input
      :value="props.modelValue"
      spellcheck="false"
      :disabled="!libraryRoot"
      :placeholder="libraryRoot ? placeholder : '(set the library folder first)'"
      @input="emit('update:modelValue', ($event.target as HTMLInputElement).value)"
    />
    <button
      type="button"
      class="btn"
      :disabled="!libraryRoot"
      @click="showPicker = true"
    >Browse…</button>
    <button
      type="button"
      class="btn"
      title="Back to the default location"
      :disabled="!modelValue"
      @click="emit('update:modelValue', '')"
    >Clear</button>
  </span>

  <DirectoryPicker
    v-if="showPicker && libraryRoot"
    :title="pickerTitle"
    :within="libraryRoot"
    :initial-path="modelValue"
    :allow-root="false"
    @select="onPick"
    @close="showPicker = false"
  />
</template>

<style scoped>
.root-row { flex: 1; display: flex; gap: 6px; min-width: 0; align-items: center; }
.scope {
  font-family: monospace;
  font-size: 12px;
  color: var(--text-color-secondary, #888);
  white-space: nowrap;
}
.root-row input {
  flex: 1;
  min-width: 0;
  font-family: monospace;
  font-size: 12px;
  color: var(--text-color);
  background: var(--surface-ground);
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  padding: 6px 8px;
  box-sizing: border-box;
}
.root-row input:disabled { opacity: 0.55; }
.btn {
  padding: 6px 14px;
  border-radius: 6px;
  border: 1px solid var(--surface-border);
  background: var(--surface-card, var(--surface-ground));
  color: var(--text-color);
  cursor: pointer;
  font-size: 13px;
  white-space: nowrap;
}
.btn:disabled { opacity: 0.55; cursor: not-allowed; }
</style>
