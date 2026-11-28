import { del, get, patch, post } from './client'

export interface LibraryRecord {
  id: string
  name: string
  created_at: string
  /** The library's data folder ($METASCAN_LIBRARY_HOME). */
  path: string
}

export interface LibraryListing {
  active_id: string | null
  libraries: LibraryRecord[]
  libraries_dir: string
  /** Why a switch would be refused now ([] when it would not). */
  busy: string[]
}

export const fetchLibraries = () => get<LibraryListing>('/libraries')

export const createLibrary = (name: string, switchTo: boolean) =>
  post<{ library: LibraryRecord; switched: boolean }>('/libraries', {
    name,
    switch: switchTo,
  })

export const activateLibrary = (id: string) =>
  post<{ library: LibraryRecord }>(`/libraries/${encodeURIComponent(id)}/activate`)

export const renameLibrary = (id: string, name: string) =>
  patch<{ library: LibraryRecord }>(`/libraries/${encodeURIComponent(id)}`, { name })

export const removeLibrary = (id: string) =>
  del<{ status: string; kept: string[] }>(`/libraries/${encodeURIComponent(id)}`)
