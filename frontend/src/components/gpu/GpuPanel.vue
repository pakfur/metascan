<script setup lang="ts">
import { computed } from 'vue'
import { useGpuStore } from '../../stores/gpu'
import { gb, speed, statusText } from '../../types/gpu'
import type { GpuSample } from '../../types/gpu'
import MemoryBar from './MemoryBar.vue'
import SpeedGraph from './SpeedGraph.vue'

const props = defineProps<{ sample: GpuSample }>()
const store = useGpuStore()

const memory = computed(() => {
  const { gpu, llm, comfy } = props.sample
  if (!gpu) return []
  const other = Math.max(0, gpu.used_gb - (llm.vram_gb ?? 0) - (comfy.vram_gb ?? 0))
  return [
    { key: 'llm', label: llm.models.join(', ') || 'Language model', value: llm.vram_gb },
    { key: 'comfy', label: 'ComfyUI', value: comfy.vram_gb },
    { key: 'other', label: 'Everything else', value: other },
    { key: 'free', label: 'Free', value: gpu.free_gb },
  ].filter((r) => r.value !== null)
})

const facts = computed(() => {
  const { gpu, llm } = props.sample
  const out = [{ label: 'Requests', value: String(llm.requests) }]
  if (gpu?.load_pct != null) out.push({ label: 'GPU load', value: `${Math.round(gpu.load_pct)}%` })
  if (gpu?.temp_c != null) out.push({ label: 'Temperature', value: `${Math.round(gpu.temp_c)} °C` })
  if (gpu?.power_w != null) out.push({ label: 'Power', value: `${gpu.power_w} W` })
  return out
})

const spilled = computed(() => props.sample.llm.spilled_gb ?? 0)
const canUnload = computed(
  () => props.sample.comfy.reachable && !props.sample.comfy.busy && !store.unloading,
)
const unloadHint = computed(() => {
  if (!props.sample.comfy.reachable) return 'ComfyUI is not answering'
  if (props.sample.comfy.busy) return 'ComfyUI is rendering'
  return 'Gives the GPU memory back. ComfyUI loads its models again for its next render.'
})
</script>

<template>
  <div class="panel">
    <h3>{{ sample.gpu?.name ?? 'Language model' }}</h3>
    <p class="status" :class="{ short: sample.status === 'squeezed' }" data-testid="gpu-status">
      <i v-if="sample.status === 'squeezed'" class="pi pi-exclamation-triangle" />
      {{ statusText(sample) }}
    </p>

    <section v-if="sample.gpu">
      <div class="head">
        <span>GPU memory</span>
        <span>{{ gb(sample.gpu.used_gb) }} of {{ gb(sample.gpu.total_gb) }}</span>
      </div>
      <MemoryBar :sample="sample" class="big" />
      <dl class="legend">
        <div v-for="r in memory" :key="r.key">
          <dt><span class="key" :class="r.key" />{{ r.label }}</dt>
          <dd>{{ gb(r.value ?? 0) }}</dd>
        </div>
        <div v-if="spilled >= 0.5" data-testid="gpu-spilled">
          <dt>
            <span class="key" />In system memory{{
              sample.squeezed ? '' : ' (parts the model is not using)'
            }}
          </dt>
          <dd>{{ gb(spilled) }}</dd>
        </div>
      </dl>
    </section>

    <section>
      <div class="head">
        <span>LLM speed</span>
        <span v-if="sample.llm.tokens_per_s !== null">{{ speed(sample.llm.tokens_per_s) }}</span>
        <span v-else-if="sample.llm.last_tokens_per_s !== null">
          last {{ speed(sample.llm.last_tokens_per_s) }}
        </span>
        <span v-else>not measured yet</span>
      </div>
      <SpeedGraph />
    </section>

    <dl class="facts">
      <div v-for="f in facts" :key="f.label">
        <dt>{{ f.label }}</dt>
        <dd>{{ f.value }}</dd>
      </div>
    </dl>

    <button
      type="button"
      class="unload"
      :disabled="!canUnload"
      :title="unloadHint"
      data-testid="gpu-unload-comfy"
      @click="store.unloadComfy()"
    >
      {{ store.unloading ? 'Unloading…' : 'Unload ComfyUI models' }}
    </button>
  </div>
</template>

<style scoped>
.panel { display: flex; flex-direction: column; gap: 14px; font-size: 13px; }
h3 { font-size: 14px; }
.status { margin-top: -10px; color: var(--text-color-secondary); line-height: 1.4; }
.status.short { color: var(--text-color); }
.status .pi { color: var(--danger-color); font-size: 12px; }
.head { display: flex; justify-content: space-between; margin-bottom: 6px; font-weight: 600; }
.head span:last-child { font-variant-numeric: tabular-nums; }
.big { height: 10px; }
.legend { margin-top: 8px; display: grid; gap: 4px; }
.legend div { display: flex; justify-content: space-between; gap: 12px; }
.legend dt { display: flex; align-items: center; gap: 7px; color: var(--text-color-secondary); }
.legend dd, .facts dd { font-variant-numeric: tabular-nums; white-space: nowrap; }
.key { width: 9px; height: 9px; flex: none; border-radius: 2px; }
.key.llm { background: var(--gpu-llm); }
.key.comfy { background: var(--gpu-comfy); }
.key.other { background: var(--gpu-other); }
.key.free { background: var(--surface-border); }
.facts { display: flex; justify-content: space-between; gap: 12px; }
.facts dt { color: var(--text-color-secondary); font-size: 11px; }
.facts dd { font-weight: 600; }
.unload {
  padding: 7px 10px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-hover);
  color: var(--text-color);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
}
.unload:hover:not(:disabled) { border-color: var(--primary-color); }
.unload:disabled { opacity: 0.55; cursor: default; }
.unload:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; }
</style>
