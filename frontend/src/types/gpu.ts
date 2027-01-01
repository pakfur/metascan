// Mirrors GpuMonitor in backend/services/gpu_monitor.py.

export type GpuStatus =
  | 'training'
  | 'squeezed'
  | 'loading'
  | 'writing'
  | 'reading'
  | 'rendering'
  | 'idle'
  | 'off'

export interface GpuCard {
  name: string
  total_gb: number
  used_gb: number
  free_gb: number
  load_pct: number | null
  temp_c: number | null
  power_w: number | null
  power_limit_w: number | null
}

export interface GpuLlm {
  state: 'off' | 'loading' | 'idle' | 'reading' | 'writing'
  models: string[]
  requests: number
  tokens_per_s: number | null
  last_tokens_per_s: number | null
  vram_gb: number | null
  /** Pushed out to system memory. null: this OS does not say. */
  spilled_gb: number | null
}

export interface GpuComfy {
  reachable: boolean
  busy: boolean
  queue: number | null
  vram_gb: number | null
}

export interface GpuSample {
  at: number
  status: GpuStatus
  /** Part of the model is in system memory and the GPU is full: it runs slowly. */
  squeezed: boolean
  gpu: GpuCard | null
  llm: GpuLlm
  comfy: GpuComfy
}

export interface GpuPoint {
  at: number
  tokens_per_s: number | null
  squeezed: boolean
}

export interface GpuState {
  interval_s: number
  sample: GpuSample | null
  history: GpuPoint[]
}

export const gb = (n: number) => `${n.toFixed(1)} GB`

export const speed = (n: number) => `${n < 10 ? n.toFixed(1) : Math.round(n)} tok/s`

const modelName = (s: GpuSample) => s.llm.models[0] ?? 'the model'

/** What the header says, in a few words. */
export function pillText(s: GpuSample): string {
  const comfy = s.comfy.busy ? ' · ComfyUI rendering' : ''
  const rate = s.llm.tokens_per_s
  switch (s.status) {
    case 'training':
      return 'Training'
    case 'squeezed':
      return rate !== null
        ? `LLM ${speed(rate)} · short of memory`
        : 'LLM short of memory'
    case 'loading':
      return `Loading ${modelName(s)}`
    case 'writing':
      return (rate !== null ? `LLM ${speed(rate)}` : 'LLM writing') + comfy
    case 'reading':
      return 'LLM reading' + comfy
    case 'rendering':
      return 'ComfyUI rendering'
    case 'idle':
      return 'LLM idle'
    default:
      return 'LLM not loaded'
  }
}

/** The panel's sentence under the title. */
export function statusText(s: GpuSample): string {
  switch (s.status) {
    case 'training':
      return 'Writer training is using the GPU.'
    case 'squeezed': {
      const out = `The GPU is full, so ${gb(s.llm.spilled_gb ?? 0)} of ${modelName(s)} is in system memory. It runs many times slower like this.`
      return s.comfy.busy ? `${out} ComfyUI is rendering.` : out
    }
    case 'loading':
      return `Loading ${modelName(s)}.`
    case 'writing':
    case 'reading':
      return s.comfy.busy
        ? `${modelName(s)} and ComfyUI are sharing the GPU, so both run slower.`
        : `${modelName(s)} is answering.`
    case 'rendering':
      return 'ComfyUI is rendering.'
    case 'idle':
      return `${modelName(s)} is loaded and waiting.`
    default:
      return 'No language model is loaded. It loads when something needs it.'
  }
}
