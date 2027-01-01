import { defineStore } from 'pinia'
import { computed, ref, shallowRef } from 'vue'
import { ApiError } from '../api/client'
import { fetchGpu, unloadComfyModels } from '../api/gpu'
import { useToast } from '../composables/useToast'
import type { GpuPoint, GpuSample } from '../types/gpu'

/** How far back the graph goes. */
export const WINDOW_S = 300

const REFUSALS: Record<string, string> = {
  comfy_busy: 'ComfyUI is rendering. Try again when it is done.',
  comfy_unreachable: 'ComfyUI is not answering.',
}

export const useGpuStore = defineStore('gpu', () => {
  const sample = shallowRef<GpuSample | null>(null)
  const history = shallowRef<GpuPoint[]>([])
  const intervalS = ref(2)
  const unloading = ref(false)
  const toast = useToast()

  // Nothing to show on a machine with no NVIDIA GPU and no language model.
  const visible = computed(
    () => sample.value !== null && (sample.value.gpu !== null || sample.value.llm.state !== 'off'),
  )

  async function load() {
    const res = await fetchGpu()
    intervalS.value = res.interval_s
    // Events that came in meanwhile are newer.
    const last = res.history[res.history.length - 1]?.at ?? 0
    history.value = [...res.history, ...history.value.filter((p) => p.at > last)]
    if (res.sample && (!sample.value || sample.value.at < res.sample.at)) sample.value = res.sample
  }

  function handleEvent(event: string, data: unknown) {
    if (event !== 'sample') return
    const s = data as GpuSample
    sample.value = s
    history.value = [
      ...history.value.filter((p) => p.at > s.at - WINDOW_S && p.at < s.at),
      { at: s.at, tokens_per_s: s.llm.tokens_per_s, squeezed: s.squeezed },
    ]
  }

  async function unloadComfy() {
    unloading.value = true
    try {
      await unloadComfyModels()
      toast.show('ComfyUI unloaded its models.', 'info', 3000)
    } catch (e) {
      const code = e instanceof ApiError ? (e.detail as { code?: string } | undefined)?.code : undefined
      toast.show(REFUSALS[code ?? ''] ?? (e instanceof Error ? e.message : String(e)), 'warn', 4000)
    } finally {
      unloading.value = false
    }
  }

  return { sample, history, intervalS, unloading, visible, load, handleEvent, unloadComfy }
})
