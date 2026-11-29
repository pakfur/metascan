import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import {
  activateLibrary,
  createLibrary,
  fetchLibraries,
  removeLibrary,
  renameLibrary,
  type LibraryRecord,
} from '../api/libraries'

/** Libraries (backend/api/libraries.py). Switching reloads the page: every
 *  store holds the old library's data, and the server restarted its services. */
export const useLibrariesStore = defineStore('libraries', () => {
  const libraries = ref<LibraryRecord[]>([])
  const activeId = ref<string | null>(null)
  const librariesDir = ref('')
  const busy = ref<string[]>([])
  const switching = ref(false)
  const loaded = ref(false)

  const active = computed(
    () => libraries.value.find((l) => l.id === activeId.value) ?? null,
  )

  async function load() {
    const listing = await fetchLibraries()
    libraries.value = listing.libraries
    activeId.value = listing.active_id
    librariesDir.value = listing.libraries_dir
    busy.value = listing.busy
    loaded.value = true
  }

  function reloadPage() {
    window.location.reload()
  }

  async function switchTo(id: string) {
    if (id === activeId.value) return
    switching.value = true
    try {
      await activateLibrary(id)
      reloadPage()
    } finally {
      switching.value = false
    }
  }

  async function create(name: string, switchTo: boolean) {
    if (switchTo) switching.value = true
    try {
      const res = await createLibrary(name, switchTo)
      if (res.switched) {
        reloadPage()
        return res.library
      }
      await load()
      return res.library
    } finally {
      switching.value = false
    }
  }

  async function rename(id: string, name: string) {
    const isActive = id === activeId.value
    if (isActive) switching.value = true
    try {
      await renameLibrary(id, name)
      if (isActive) reloadPage()
      else await load()
    } finally {
      switching.value = false
    }
  }

  async function remove(id: string) {
    const res = await removeLibrary(id)
    await load()
    return res.kept
  }

  /** `libraries` channel: another tab changed the list, or the open library. */
  function handleEvent(event: string) {
    if (event === 'library_switched') {
      // The tab that asked reloads itself once its request returns.
      if (!switching.value) reloadPage()
    } else if (event === 'libraries_changed') {
      void load().catch((e) => console.warn('Failed to load libraries', e))
    }
  }

  return {
    libraries,
    activeId,
    active,
    librariesDir,
    busy,
    switching,
    loaded,
    load,
    switchTo,
    create,
    rename,
    remove,
    handleEvent,
  }
})
