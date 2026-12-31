import { defineStore } from 'pinia'
import { ref, computed } from 'vue'
import type { Media } from '../types/media'
import type { Grade } from '../types/judgments'
import type { ActiveFilters } from '../types/filters'
import {
  fetchAllMedia,
  fetchMediaDetails,
  updateMedia,
  deleteMedia,
  deleteMediaBatch,
} from '../api/media'
import { applyFilters } from '../api/filters'
import { useFoldersStore } from './folders'
import { useSearchStore } from './search'
import { useTasteStore } from './taste'

export const useMediaStore = defineStore('media', () => {
  // Summary records only. Heavy AI-generation fields are absent from these
  // objects by design — MetadataPanel reads them off `selectedMedia`, which
  // is fetched per-selection below.
  const allMedia = ref<Media[]>([])
  const filteredPaths = ref<Set<string> | null>(null)
  const favoritePaths = ref<Set<string>>(new Set())
  const selectedMedia = ref<Media | null>(null)
  // Select mode (desktop grid). `selectedMedia` above is the FOCUS (one
  // item, highlighted, what the details panel shows); `selectedPaths` is
  // the Select-mode selection, any number of items. Filters and folder
  // scope never change it: an item scoped out of view stays selected.
  const selectMode = ref(false)
  const selectedPaths = ref<Set<string>>(new Set())
  const sortOrder = ref('date_added')
  const favoritesOnly = ref(false)
  const showHidden = ref(false)
  const loading = ref(false)
  const detailLoading = ref(false)

  const displayedMedia = computed(() => {
    let items = allMedia.value

    // allMedia is always fetched with include_hidden=true; visibility is a
    // client-side rule so folder scope can make exceptions. Hidden media
    // stay out of the grid, except storyboard video clips (hidden at
    // ingest, panel_videos rows) which surface inside the manual folder
    // that contains them — i.e. the storyboard's own folder view.
    if (!showHidden.value) {
      const folderSet = useFoldersStore().activeManualItemSet
      items = items.filter(
        (m) =>
          !m.hidden ||
          (m.is_video && folderSet !== null && folderSet.has(m.file_path)),
      )
    }

    if (favoritesOnly.value) {
      items = items.filter((m) => m.is_favorite)
    }

    if (filteredPaths.value) {
      const paths = filteredPaths.value
      items = items.filter((m) => paths.has(m.file_path))
    }

    // Content search + tag-AND search are two more path-set layers, composed
    // like filteredPaths. Stale index paths (deleted files) drop out here
    // naturally because they no longer appear in allMedia.
    const search = useSearchStore()
    if (search.scores) {
      const s = search.scores
      items = items.filter((m) => s.has(m.file_path))
    }
    if (search.tagPaths) {
      const t = search.tagPaths
      items = items.filter((m) => t.has(m.file_path))
    }

    if (sortOrder.value === 'relevance' && search.scores) {
      const s = search.scores
      items = [...items].sort(
        (a, b) => (s.get(b.file_path) ?? 0) - (s.get(a.file_path) ?? 0),
      )
    }

    if (sortOrder.value === 'taste') {
      // Highest taste score first; unscored items last. Array.sort is stable,
      // so ties and the unscored tail keep the server's date-added order.
      const taste = useTasteStore()
      items = [...items].sort((a, b) => {
        const sa = taste.scoreOf(a.file_path)
        const sb = taste.scoreOf(b.file_path)
        if (sa === null) return sb === null ? 0 : 1
        if (sb === null) return -1
        return sb - sa
      })
    }

    return items
  })

  // scopedMedia narrows displayedMedia to the active folder/smart-folder
  // scope. Grid, breadcrumb, and viewer all read this — any new surface
  // that should respect the folder scope should use scopedMedia, not
  // displayedMedia.
  const scopedMedia = computed(() => {
    const folders = useFoldersStore()
    return folders.scopeMedia(displayedMedia.value)
  })

  // Relevance and Taste sort client-side; the server fetch stays in
  // date-added order, which is also the Taste sort's order for unscored items.
  function serverSort(order: string): string {
    return order === 'relevance' || order === 'taste' ? 'date_added' : order
  }

  // `silent` is for background refreshes that must not raise `loading`, the
  // flag behind the dimmed "Loading media..." overlay (the T2I image bridge
  // reloads every few seconds while a batch runs). Only a literal `true` is
  // silent: a caller that passes anything else, say an Event from a handler
  // bound straight to this function, gets the overlay as before.
  async function loadAllMedia(options?: { silent?: boolean }) {
    const silent = options?.silent === true
    if (!silent) loading.value = true
    try {
      const data = await fetchAllMedia(serverSort(sortOrder.value), false, true)
      allMedia.value = data
      pruneSelection()
      favoritePaths.value = new Set(
        data.filter((m) => m.is_favorite).map((m) => m.file_path),
      )
    } finally {
      if (!silent) loading.value = false
    }
  }

  // Hidden media (unpicked storyboard variants + rendered clips) are always
  // fetched; visibility is the client-side rule in displayedMedia above, so
  // toggling needs no refetch.
  function toggleShowHidden() {
    showHidden.value = !showHidden.value
  }

  async function applyActiveFilters(filters: ActiveFilters) {
    const hasFilters = Object.values(filters).some((v) => v.length > 0)
    if (!hasFilters) {
      filteredPaths.value = null
      return
    }
    const result = await applyFilters(filters)
    filteredPaths.value = new Set(result.paths)
  }

  function clearFilters() {
    filteredPaths.value = null
  }

  // Fetch-on-select. Heavy fields (prompt, model, loras, tags, ...) are not
  // in the summary list, so every selection hits GET /api/media/{path}. We
  // deliberately don't cache the previous detail object — a fresh fetch on
  // each click keeps the panel in sync with any CLIP tag writes or other
  // background updates.
  //
  // Returns the detail object so callers awaiting selection can use it.
  let selectionToken = 0
  async function selectMedia(summary: Media | null): Promise<Media | null> {
    if (summary === null) {
      selectedMedia.value = null
      return null
    }
    // Guard against races: if the user clicks B while A is still fetching,
    // A's response must not overwrite B's selection.
    const token = ++selectionToken
    // Show the summary immediately so the panel has width/name/etc., then
    // upgrade to the full record when it arrives.
    selectedMedia.value = summary
    detailLoading.value = true
    try {
      const detail = await fetchMediaDetails(summary.file_path)
      if (token === selectionToken) {
        selectedMedia.value = detail
      }
      return detail
    } catch (e) {
      console.error('Failed to fetch media details', e)
      return null
    } finally {
      if (token === selectionToken) {
        detailLoading.value = false
      }
    }
  }

  // ★ only: the legacy media PATCH never touches the grade or its reasons.
  async function toggleFavorite(media: Media) {
    const updated = await updateMedia(media.file_path, { is_favorite: !media.is_favorite })
    const idx = allMedia.value.findIndex((m) => m.file_path === media.file_path)
    // Merged over the row, not swapped in: the PATCH answer is a summary row
    // (grade included) but carries no `hidden`, which the grid filters on.
    if (idx >= 0) allMedia.value[idx] = { ...allMedia.value[idx], ...updated }
    // `updated` is a summary — it lacks prompt/tags/etc. Only mirror the
    // flipped flag onto the current detail record so we don't blow away the
    // AI fields we just loaded for the panel.
    if (selectedMedia.value?.file_path === media.file_path) {
      selectedMedia.value.is_favorite = updated.is_favorite
      selectedMedia.value.playback_speed = updated.playback_speed
    }
  }

  // Mirror a favorite flag the server already holds (e.g. from a judgments
  // response) onto the local records. In-place, like the T2I store's
  // mirror, so the viewer's current item keeps its identity.
  function applyFavoriteFlag(filePath: string, isFavorite: boolean): void {
    const entry = allMedia.value.find((m) => m.file_path === filePath)
    if (entry && entry.is_favorite !== isFavorite) entry.is_favorite = isFavorite
    if (
      selectedMedia.value?.file_path === filePath &&
      selectedMedia.value.is_favorite !== isFavorite
    ) {
      selectedMedia.value.is_favorite = isFavorite
    }
    if (favoritePaths.value.has(filePath) !== isFavorite) {
      const next = new Set(favoritePaths.value)
      if (isFavorite) next.add(filePath)
      else next.delete(filePath)
      favoritePaths.value = next
    }
  }

  // Mirror a grade the server already holds (a judgments response) onto
  // the local record: tile badges and the `grade` smart-folder rule read it.
  // In place, like applyFavoriteFlag. MediaViewer sends every answer at once:
  // it navigates its own copy of the list, so a grade that takes the image
  // out of a grade-filtered folder never moves another image under it.
  function applyGrade(filePath: string, grade: Grade | null): void {
    const entry = allMedia.value.find((m) => m.file_path === filePath)
    if (entry && (entry.grade ?? null) !== grade) entry.grade = grade
  }

  function setSelectMode(on: boolean) {
    selectMode.value = on
  }

  function isPathSelected(path: string): boolean {
    return selectedPaths.value.has(path)
  }

  // Every write replaces the Set, so computeds over it re-run.
  function setPathsSelected(paths: Iterable<string>, on: boolean) {
    const next = new Set(selectedPaths.value)
    let changed = false
    for (const p of paths) {
      if (on && !next.has(p)) {
        next.add(p)
        changed = true
      } else if (!on && next.delete(p)) {
        changed = true
      }
    }
    if (changed) selectedPaths.value = next
  }

  function togglePathSelected(path: string): boolean {
    const on = !selectedPaths.value.has(path)
    setPathsSelected([path], on)
    return on
  }

  // Select All / Clear act on the items in view (the filtered, scoped list).
  function selectAllInView() {
    setPathsSelected(
      scopedMedia.value.map((m) => m.file_path),
      true,
    )
  }

  function clearSelectionInView() {
    setPathsSelected(
      scopedMedia.value.map((m) => m.file_path),
      false,
    )
  }

  // Drop selected paths whose row is gone (deleted here, in another tab, or
  // by library hygiene), so Delete's count is never inflated by ghosts.
  function pruneSelection() {
    if (selectedPaths.value.size === 0) return
    const live = new Set(allMedia.value.map((m) => m.file_path))
    const next = new Set([...selectedPaths.value].filter((p) => live.has(p)))
    if (next.size !== selectedPaths.value.size) selectedPaths.value = next
  }

  // Deletes every selected item, in view or not. Returns the counts; the
  // ones that failed stay selected.
  async function deleteSelected(): Promise<{ deleted: number; failed: number }> {
    const paths = [...selectedPaths.value]
    if (paths.length === 0) return { deleted: 0, failed: 0 }
    const result = await deleteMediaBatch(paths)
    const gone = new Set(result.deleted)
    allMedia.value = allMedia.value.filter((m) => !gone.has(m.file_path))
    if (selectedMedia.value && gone.has(selectedMedia.value.file_path)) {
      selectedMedia.value = null
    }
    const folders = useFoldersStore()
    for (const p of gone) folders.purgePath(p)
    setPathsSelected(gone, false)
    return { deleted: result.deleted.length, failed: result.failed.length }
  }

  async function removeMedia(media: Media) {
    await deleteMedia(media.file_path)
    allMedia.value = allMedia.value.filter((m) => m.file_path !== media.file_path)
    if (selectedMedia.value?.file_path === media.file_path) {
      selectedMedia.value = null
    }
    setPathsSelected([media.file_path], false)
    // Keep manual folders consistent — a path that's been deleted from
    // disk shouldn't linger as a dangling member.
    useFoldersStore().purgePath(media.file_path)
  }

  function setSortOrder(order: string) {
    if (order === sortOrder.value) return
    const prev = sortOrder.value
    sortOrder.value = order
    // Relevance and Taste sort client-side; the server fetch is identical to
    // date-added for them, so a switch between orders that map to the same
    // server sort needs no refetch.
    if (serverSort(prev) === serverSort(order)) return
    loadAllMedia()
  }

  return {
    allMedia,
    displayedMedia,
    scopedMedia,
    filteredPaths,
    selectedMedia,
    selectedPaths,
    selectMode,
    setSelectMode,
    isPathSelected,
    setPathsSelected,
    togglePathSelected,
    selectAllInView,
    clearSelectionInView,
    deleteSelected,
    sortOrder,
    favoritesOnly,
    showHidden,
    loading,
    detailLoading,
    loadAllMedia,
    applyActiveFilters,
    clearFilters,
    selectMedia,
    toggleFavorite,
    applyFavoriteFlag,
    applyGrade,
    removeMedia,
    setSortOrder,
    toggleShowHidden,
  }
})
