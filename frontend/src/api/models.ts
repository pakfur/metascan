import { del, get, post } from './client'
import type { Gate, HardwarePayload, Tier } from '../types/hardware'

// Re-export under the legacy name `HardwareInfo` for backwards-compat with
// existing callers that imported it from this module.
export type HardwareInfo = HardwarePayload
export type { Gate, Tier }

export type ModelStatus = 'available' | 'missing' | 'downloading' | 'error'
export type ModelGroup = 'Embedding' | 'NLP' | 'Tagging (VLM)' | 'Writer training'

export interface ModelRow {
  id: string
  group: ModelGroup
  name: string
  description: string
  status: ModelStatus
  size_bytes: number | null
  cache_path: string | null
  required_vram_mb: number | null
  embedding_dim?: number
  preload_at_startup: boolean
  /** True for VLM (llama-server) rows — enables Load/Unload controls. */
  is_vlm?: boolean
  /** VLM rows: roles currently pointed at this model, and writer eligibility. */
  roles?: string[]
  writer_allowed?: boolean
  /** VLM rows: a retired model (delete-only; a role still configured with
   *  it moves to its replacement once that is installed). */
  retired?: boolean
  /** VLM rows: system RAM the model needs (Qwen4), or null. */
  min_ram_gb?: number | null
  /** Writer LoRA training assets (`writer-train-base`, `llama-cpp-converter`). */
  writer_training?: boolean
  /** False hides Download (and Delete): the user manages it via config. */
  download_allowed?: boolean
  managed?: boolean
  /** Owner-facing note (config key, build script, interrupted download). */
  hint?: string
  /** Base weights: the HF repo, and whether an incomplete download is on disk. */
  repo?: string
  partial?: boolean
  /** Converter: the extracted llama.cpp tag vs the served llama-server's. */
  release?: string | null
  server_release?: string
  release_mismatch?: boolean
  /** VLM rows: the shared llama.cpp runtime is older than the pinned
   *  release; Download (shown as Update) fetches only the runtime. */
  runtime_update?: boolean
  /** VLM rows: why the runtime needs attention (update, or an old
   *  self-built override); empty when it is current. */
  runtime_warning?: string
}

export interface ModelsStatusResponse {
  models: ModelRow[]
  hf_token_set: boolean
  current_clip_model: string
  current_clip_dim: number
  tier: Tier
  gates: Record<string, Gate>
}

export type InferenceState =
  | 'idle'
  | 'spawning'
  | 'loading'
  | 'ready'
  | 'error'
  | 'stopped'

export interface InferenceStatusPayload {
  state: InferenceState
  model_key: string | null
  device: string | null
  dim: number | null
  progress?: { stage?: string; percent?: number | null }
  error?: string | null
}

export function fetchModelsStatus(): Promise<ModelsStatusResponse> {
  return get<ModelsStatusResponse>('/models/status')
}

export function fetchHardware(): Promise<HardwareInfo> {
  return get<HardwareInfo>('/models/hardware')
}

export function fetchInferenceStatus(): Promise<InferenceStatusPayload> {
  return get<InferenceStatusPayload>('/models/inference-status')
}

export function startInference(): Promise<InferenceStatusPayload> {
  return post<InferenceStatusPayload>('/models/inference/start')
}

export function stopInference(): Promise<InferenceStatusPayload> {
  return post<InferenceStatusPayload>('/models/inference/stop')
}

export function setPreload(id: string, enabled: boolean): Promise<{ preload_at_startup: string[] }> {
  return post('/models/preload', { id, enabled })
}

export interface TagImageSize {
  max_edge: number
  choices: number[]
  default: number
}

/** Longest side (px) of an image sent to the VLM for tagging. */
export function fetchTagImageSize(): Promise<TagImageSize> {
  return get<TagImageSize>('/models/tag-image-size')
}

export function setTagImageSize(maxEdge: number): Promise<TagImageSize> {
  return post<TagImageSize>('/models/tag-image-size', { max_edge: maxEdge })
}

export interface ContextSize {
  model_id: string | null
  tokens: number | null
  default: number | null
  choices: { tokens: number; extra_gb: number }[]
}

/** Tokens of context one language-model request gets. */
export function fetchContextSize(): Promise<ContextSize> {
  return get<ContextSize>('/models/context-size')
}

export function setContextSize(tokens: number): Promise<ContextSize> {
  return post<ContextSize>('/models/context-size', { tokens })
}

export interface LlmProxyStatus {
  enabled: boolean
  path: string
  models: { id: string; context_length: number }[]
}

/** Whether external tools may use the managed llama-server. */
export function fetchLlmProxy(): Promise<LlmProxyStatus> {
  return get<LlmProxyStatus>('/models/llm-proxy')
}

export function setLlmProxy(enabled: boolean): Promise<LlmProxyStatus> {
  return post<LlmProxyStatus>('/models/llm-proxy', { enabled })
}

export function fetchHfTokenStatus(): Promise<{ set: boolean }> {
  return get('/models/hf-token')
}

export function setHfToken(token: string): Promise<{ set: boolean }> {
  return post('/models/hf-token', { token })
}

export function clearHfToken(): Promise<{ set: boolean }> {
  return del('/models/hf-token')
}

export function testHfToken(): Promise<{ ok: boolean; name?: string; error?: string; status?: number }> {
  return post('/models/hf-token/test')
}

export function downloadModel(id: string): Promise<{ status: string; id: string }> {
  return post('/models/download', { id })
}

export function deleteModel(id: string): Promise<{ ok: boolean }> {
  return del(`/models/${encodeURIComponent(id)}`)
}

export function rebuildEmbeddingIndex(): Promise<Record<string, unknown>> {
  return post('/models/rebuild-index')
}
