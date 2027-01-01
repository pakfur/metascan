<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { useGpuStore } from '../../stores/gpu'
import { pillText } from '../../types/gpu'
import GpuPanel from './GpuPanel.vue'
import MemoryBar from './MemoryBar.vue'

const store = useGpuStore()
const open = ref(false)
const root = ref<HTMLElement | null>(null)
const button = ref<HTMLButtonElement | null>(null)

function onPointer(e: Event) {
  if (!root.value?.contains(e.target as Node)) open.value = false
}
function onKey(e: KeyboardEvent) {
  if (e.key !== 'Escape' || !open.value) return
  open.value = false
  button.value?.focus()
}
onMounted(() => {
  document.addEventListener('pointerdown', onPointer)
  document.addEventListener('keydown', onKey)
})
onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', onPointer)
  document.removeEventListener('keydown', onKey)
})
</script>

<template>
  <div v-if="store.visible && store.sample" ref="root" class="gpu">
    <button
      ref="button"
      type="button"
      class="pill"
      :class="{ short: store.sample.status === 'squeezed' }"
      :aria-expanded="open"
      :aria-label="`GPU: ${pillText(store.sample)}`"
      :title="pillText(store.sample)"
      data-testid="gpu-pill"
      @click="open = !open"
    >
      <i v-if="store.sample.status === 'squeezed'" class="pi pi-exclamation-triangle" />
      <MemoryBar v-if="store.sample.gpu" :sample="store.sample" class="small" />
      <span class="text">{{ pillText(store.sample) }}</span>
    </button>
    <div v-if="open" class="drop" role="region" aria-label="GPU">
      <GpuPanel :sample="store.sample" />
    </div>
  </div>
</template>

<style scoped>
.gpu {
  --gpu-llm: #257de0;
  --gpu-comfy: #f47230;
  --gpu-other: #94a3b8;
  position: relative;
  flex: none;
}
@media (prefers-color-scheme: dark) {
  .gpu { --gpu-llm: #338ced; --gpu-comfy: #e76624; --gpu-other: #7b8aa0; }
}
.pill {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 26px;
  padding: 0 11px;
  border: 1px solid var(--surface-border);
  border-radius: 999px;
  background: var(--surface-hover);
  color: var(--text-color);
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  cursor: pointer;
}
.pill.short { border-color: var(--danger-color); }
.pill .pi { color: var(--danger-color); font-size: 12px; }
.pill:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; }
.small { width: 48px; height: 8px; }
.drop {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 1500;
  width: 352px;
  max-height: calc(100vh - 64px);
  overflow-y: auto;
  padding: 14px;
  border: 1px solid var(--surface-border);
  border-radius: 8px;
  background: var(--surface-section);
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.25);
}
/* The storyboard page's own buttons need the room. */
@media (max-width: 1199px) {
  .text { display: none; }
}
</style>
