<script setup lang="ts">
import { computed, ref } from 'vue'
import { WINDOW_S, useGpuStore } from '../../stores/gpu'
import { speed } from '../../types/gpu'
import type { GpuPoint } from '../../types/gpu'

// Tokens per second over the last five minutes. A gap is a time with nothing
// to write; the red strip below marks when the model was short of memory.
const store = useGpuStore()
const W = 320
const H = 64

const now = computed(() => store.sample?.at ?? 0)
const points = computed(() => store.history.filter((p) => p.at > now.value - WINDOW_S))
const top = computed(() => {
  const max = Math.max(0, ...points.value.map((p) => p.tokens_per_s ?? 0))
  const step = max > 100 ? 50 : 10
  return Math.max(step, Math.ceil(max / step) * step)
})
const x = (at: number) => W - ((now.value - at) / WINDOW_S) * W
const y = (v: number) => H - (v / top.value) * (H - 4)

const runs = computed(() => {
  const out: GpuPoint[][] = []
  let last = 0
  for (const p of points.value) {
    if (p.tokens_per_s === null) {
      last = 0
      continue
    }
    if (p.at - last > store.intervalS * 3) out.push([])
    out[out.length - 1].push(p)
    last = p.at
  }
  return out.map((run) => {
    const line = run.map((p) => `${x(p.at).toFixed(1)},${y(p.tokens_per_s ?? 0).toFixed(1)}`)
    // One point alone still shows, as a dot (round line caps).
    return {
      line: `M${line.join('L')}${line.length === 1 ? 'h0.01' : ''}`,
      area: `M${x(run[0].at).toFixed(1)},${H}L${line.join('L')}L${x(run[run.length - 1].at).toFixed(1)},${H}Z`,
    }
  })
})
const squeezed = computed(() => points.value.filter((p) => p.squeezed))
const slotW = computed(() => Math.max(2, (store.intervalS / WINDOW_S) * W + 0.5))

const hover = ref<GpuPoint | null>(null)
function onMove(e: PointerEvent) {
  const box = (e.currentTarget as Element).getBoundingClientRect()
  const at = now.value - WINDOW_S * (1 - (e.clientX - box.left) / box.width)
  let best: GpuPoint | null = null
  for (const p of points.value) {
    if (!best || Math.abs(p.at - at) < Math.abs(best.at - at)) best = p
  }
  hover.value = best
}
const readout = computed(() => {
  const p = hover.value
  if (!p) return 'Last 5 minutes'
  const time = new Date(p.at * 1000).toLocaleTimeString()
  const value = p.tokens_per_s === null ? 'nothing written' : speed(p.tokens_per_s)
  return `${time}: ${value}${p.squeezed ? ', short of memory' : ''}`
})
</script>

<template>
  <div class="graph">
    <div class="caption">
      <span data-testid="gpu-graph-readout">{{ readout }}</span>
      <span>{{ top }} tok/s</span>
    </div>
    <svg
      :viewBox="`0 0 ${W} ${H + 6}`"
      preserveAspectRatio="none"
      role="img"
      aria-label="Tokens per second over the last five minutes"
      @pointermove="onMove"
      @pointerleave="hover = null"
    >
      <line class="grid" x1="0" :x2="W" y1="4" y2="4" />
      <line class="grid" x1="0" :x2="W" :y1="H" :y2="H" />
      <template v-for="(r, i) in runs" :key="i">
        <path class="area" :d="r.area" />
        <path class="line" :d="r.line" />
      </template>
      <rect
        v-for="p in squeezed"
        :key="p.at"
        class="short"
        :x="x(p.at) - slotW"
        :y="H + 2"
        :width="slotW"
        height="4"
      />
      <line v-if="hover" class="cross" :x1="x(hover.at)" :x2="x(hover.at)" y1="0" :y2="H" />
    </svg>
  </div>
</template>

<style scoped>
.caption {
  display: flex;
  justify-content: space-between;
  margin-bottom: 2px;
  color: var(--text-color-secondary);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}
svg { display: block; width: 100%; height: 70px; }
svg * { vector-effect: non-scaling-stroke; }
.grid { stroke: var(--surface-border); stroke-width: 1; }
.cross { stroke: var(--text-color-secondary); stroke-width: 1; }
.line { fill: none; stroke: var(--gpu-llm); stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
.area { fill: var(--gpu-llm); opacity: 0.12; }
.short { fill: var(--danger-color); }
</style>
