import { get, post } from './client'
import type { GpuState } from '../types/gpu'

export const fetchGpu = () => get<GpuState>('/gpu')

export const unloadComfyModels = () => post<{ status: string }>('/gpu/unload-comfy')
