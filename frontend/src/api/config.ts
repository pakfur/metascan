import { get, put } from './client'

export function fetchConfig(): Promise<Record<string, unknown>> {
  return get<Record<string, unknown>>('/config')
}

export function updateConfig(updates: Record<string, unknown>): Promise<Record<string, unknown>> {
  return put<Record<string, unknown>>('/config', updates)
}

export function fetchThemes(): Promise<{ themes: string[] }> {
  return get<{ themes: string[] }>('/config/themes')
}

export interface DirectoryListing {
  path: string
  // null at a filesystem root, or at the top of `within`.
  parent: string | null
  dirs: { name: string; path: string }[]
  // With `within`: `path` written relative to it ('' at its top).
  relative?: string
}

// One level of the SERVER's directory tree (directories only). Omit the
// path to start at the server user's home directory, or at `within`, which
// keeps the walk inside that folder (a relative path is read below it).
export function browseDirectories(path?: string, within?: string): Promise<DirectoryListing> {
  const q = new URLSearchParams()
  if (path) q.set('path', path)
  if (within) q.set('within', within)
  const qs = q.toString()
  return get<DirectoryListing>(`/config/browse${qs ? `?${qs}` : ''}`)
}
