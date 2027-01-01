<script setup lang="ts">
import { computed } from 'vue'
import type { GpuSample } from '../../types/gpu'

// GPU memory as one bar: the language model, ComfyUI, everything else, free.
const props = defineProps<{ sample: GpuSample }>()

const segments = computed(() => {
  const gpu = props.sample.gpu
  if (!gpu) return []
  const llm = props.sample.llm.vram_gb ?? 0
  const comfy = props.sample.comfy.vram_gb ?? 0
  const other = Math.max(0, gpu.used_gb - llm - comfy)
  // The sources round and lag differently: never draw more than the card.
  const scale = 100 / Math.max(gpu.total_gb, llm + comfy + other)
  return [
    { key: 'llm', width: llm * scale },
    { key: 'comfy', width: comfy * scale },
    { key: 'other', width: other * scale },
  ].filter((s) => s.width >= 1)
})
</script>

<template>
  <span class="bar" aria-hidden="true">
    <span v-for="s in segments" :key="s.key" :class="s.key" :style="{ width: `${s.width}%` }" />
  </span>
</template>

<style scoped>
.bar {
  display: flex;
  gap: 1px;
  overflow: hidden;
  border-radius: 3px;
  background: var(--surface-border);
}
.bar span { transition: width 0.4s; }
.llm { background: var(--gpu-llm); }
.comfy { background: var(--gpu-comfy); }
.other { background: var(--gpu-other); }
@media (prefers-reduced-motion: reduce) {
  .bar span { transition: none; }
}
</style>
