<script lang="ts">
// Where the grid was when it was last taken down (a visit to a storyboard).
let lastPlace: { path: string; offset: number } | null = null
</script>

<script setup lang="ts">
import { GPU_BUSY_TEXT, isGpuBusyTraining } from '../../utils/gpuBusy'
import { ref, computed, onMounted, onBeforeUnmount, onUnmounted, watch, nextTick } from 'vue'
import type { Media } from '../../types/media'
import { useMediaStore } from '../../stores/media'
import { useSettingsStore } from '../../stores/settings'
import { useSearchStore } from '../../stores/search'
import ThumbnailCard from './ThumbnailCard.vue'
import { fileName } from '../../utils/path'
import { useFoldersStore } from '../../stores/folders'
import { useFoldersUi } from '../../composables/useFoldersUi'
import { useToast } from '../../composables/useToast'
import { useModelsStore } from '../../stores/models'
import { tagOne } from '../../api/vlm'

const emit = defineEmits<{
  open: [media: Media]
  upscale: [media: Media]
  playground: [media: Media]
  imageToVideo: [media: Media]
}>()

const props = withDefaults(
  defineProps<{
    mobile?: boolean
  }>(),
  { mobile: false },
)

const mediaStore = useMediaStore()
const settingsStore = useSettingsStore()
const searchStore = useSearchStore()
const foldersStore = useFoldersStore()
const foldersUi = useFoldersUi()
const toast = useToast()
const modelsStore = useModelsStore()

const container = ref<HTMLElement | null>(null)
const scrollTop = ref(0)
const containerHeight = ref(600)

// Scroll-velocity gate: suppress thumbnail src assignment while actively
// scrolling. When scroll stops for SCROLL_SETTLE_MS, visible cards load.
// Prevents the HTTP/1.1 connection pool from filling with stale requests
// for rows the user has already scrolled past.
const isScrolling = ref(false)
const SCROLL_SETTLE_MS = 150
let scrollSettleId: ReturnType<typeof setTimeout> | null = null

// Select mode is desktop-only: the mobile grid never enters it.
const selectMode = computed(() => mediaStore.selectMode && !props.mobile)

// Context menu state
const contextMenu = ref<{ x: number; y: number; media: Media } | null>(null)

const gap = 8
const padding = 12

const cellSize = computed(() => settingsStore.thumbnailSize[0] + gap)

// Search is now one of the standard path-set layers inside displayedMedia,
// so the grid always renders the folder-scoped view.
const displayList = computed(() => mediaStore.scopedMedia)

// Set of file paths that belong to any manual folder — used to show the
// little blue dot on thumbs that are members (when not already inside
// that folder's scope).
const manualMemberPaths = computed(() => {
  const set = new Set<string>()
  for (const f of foldersStore.manualFolders) {
    for (const p of f.items) set.add(p)
  }
  return set
})

const columns = computed(() => {
  if (!container.value) return 4
  const w = container.value.clientWidth - padding * 2
  return Math.max(1, Math.floor(w / cellSize.value))
})

const rowCount = computed(() =>
  Math.ceil(displayList.value.length / columns.value)
)

const totalHeight = computed(() => rowCount.value * cellSize.value + padding * 2)

const startRow = computed(() =>
  Math.max(0, Math.floor((scrollTop.value - padding) / cellSize.value) - 1)
)

const visibleRows = computed(() =>
  Math.ceil(containerHeight.value / cellSize.value) + 3
)

const endRow = computed(() =>
  Math.min(rowCount.value, startRow.value + visibleRows.value)
)

const visibleItems = computed(() => {
  const items: { media: Media; row: number; col: number }[] = []
  const cols = columns.value
  const displayed = displayList.value
  for (let row = startRow.value; row < endRow.value; row++) {
    for (let col = 0; col < cols; col++) {
      const idx = row * cols + col
      if (idx < displayed.length) {
        items.push({ media: displayed[idx], row, col })
      }
    }
  }
  return items
})

function onScroll() {
  if (container.value) {
    scrollTop.value = container.value.scrollTop
  }
  isScrolling.value = true
  if (scrollSettleId) clearTimeout(scrollSettleId)
  scrollSettleId = setTimeout(() => {
    isScrolling.value = false
    scrollSettleId = null
  }, SCROLL_SETTLE_MS)
}

function updateSize() {
  if (container.value) {
    containerHeight.value = container.value.clientHeight
  }
}

let resizeObserver: ResizeObserver | null = null

onMounted(() => {
  updateSize()
  if (container.value) {
    resizeObserver = new ResizeObserver(updateSize)
    resizeObserver.observe(container.value)
  }
  const back = lastPlace
  if (back) {
    // The spacer gets its real height once the columns are known.
    void nextTick(() => {
      const idx = displayList.value.findIndex((m) => m.file_path === back.path)
      if (idx >= 0) scrollTo(rowTopOf(idx) + back.offset)
    })
  }
  document.addEventListener('click', closeContextMenu)
  window.addEventListener('keydown', onGridKeyDown)
  window.addEventListener('mousemove', onDragSelectMove)
  window.addEventListener('mouseup', endDragSelect)
})

onBeforeUnmount(() => {
  const idx = topIndex()
  const top = displayList.value[idx]
  lastPlace =
    scrollTop.value > 0 && top
      ? { path: top.file_path, offset: scrollTop.value - rowTopOf(idx) }
      : null
})

onUnmounted(() => {
  resizeObserver?.disconnect()
  if (scrollSettleId) clearTimeout(scrollSettleId)
  document.removeEventListener('click', closeContextMenu)
  window.removeEventListener('keydown', onGridKeyDown)
  window.removeEventListener('mousemove', onDragSelectMove)
  window.removeEventListener('mouseup', endDragSelect)
  stopAutoScroll()
})

// Arrow-key navigation over the grid. Suppressed while any overlay/dialog
// is mounted — those own their own keyboard shortcuts.
function onGridKeyDown(e: KeyboardEvent) {
  if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(e.key)) {
    return
  }
  const tag = (e.target as HTMLElement | null)?.tagName
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return
  if (
    document.querySelector(
      '.media-viewer-overlay, .slideshow-overlay, .dialog-overlay',
    )
  ) {
    return
  }
  const list = displayList.value
  if (list.length === 0) return

  e.preventDefault()

  const curPath = mediaStore.selectedMedia?.file_path
  let idx = curPath ? list.findIndex((m) => m.file_path === curPath) : -1

  if (idx < 0) {
    idx = 0
  } else {
    const cols = columns.value
    switch (e.key) {
      case 'ArrowLeft':
        idx = Math.max(0, idx - 1)
        break
      case 'ArrowRight':
        idx = Math.min(list.length - 1, idx + 1)
        break
      case 'ArrowUp':
        idx = Math.max(0, idx - cols)
        break
      case 'ArrowDown':
        idx = Math.min(list.length - 1, idx + cols)
        break
    }
  }

  const prevPath = curPath
  mediaStore.selectMedia(list[idx])
  // Select mode: the arrows move the focus only; with Shift held, the item
  // the focus lands on toggles its select state.
  if (selectMode.value && e.shiftKey && prevPath && list[idx].file_path !== prevPath) {
    mediaStore.togglePathSelected(list[idx].file_path)
  }
  scrollIndexIntoView(idx)
}

// --- Select mode: press, drag-select ---------------------------------
//
// A press on the round mark toggles that item at once. A press elsewhere
// on an item only focuses it (the click does that), unless the pointer
// then moves onto another item while the button is still down: then the
// pressed item is focused and toggled, and every item the pointer passes
// over takes that same state. With Shift held, each item passed over
// carries its whole row. Hit-testing is by pointer position (the grid is
// virtualised), interpolated between mouse events so a fast drag skips no
// item, and the grid scrolls when the pointer nears its top or bottom.

interface DragSelect {
  startIdx: number
  // The state painted; null until the drag has begun (a plain press).
  state: boolean | null
  lastX: number
  lastY: number
  painted: Set<number>
  shift: boolean
}

let dragSelect: DragSelect | null = null
let autoScrollId: number | null = null
const AUTO_SCROLL_EDGE = 40
const AUTO_SCROLL_MAX = 24

function indexAt(clientX: number, clientY: number): number {
  const el = container.value
  if (!el) return -1
  const rect = el.getBoundingClientRect()
  const x = clientX - rect.left - padding
  const y = clientY - rect.top + el.scrollTop - padding
  if (x < 0 || y < 0) return -1
  const size = cellSize.value
  const col = Math.floor(x / size)
  const row = Math.floor(y / size)
  // The gap between cells belongs to no item.
  if (x - col * size > settingsStore.thumbnailSize[0]) return -1
  if (y - row * size > settingsStore.thumbnailSize[1]) return -1
  if (col >= columns.value) return -1
  const idx = row * columns.value + col
  return idx < displayList.value.length ? idx : -1
}

function paintIndex(idx: number) {
  const d = dragSelect
  if (!d || d.state === null || idx < 0) return
  const list = displayList.value
  let targets: number[]
  if (d.shift) {
    const cols = columns.value
    const rowStart = Math.floor(idx / cols) * cols
    targets = []
    for (let i = rowStart; i < Math.min(rowStart + cols, list.length); i++) {
      targets.push(i)
    }
  } else {
    targets = [idx]
  }
  const fresh = targets.filter((i) => !d.painted.has(i))
  if (fresh.length === 0) return
  for (const i of fresh) d.painted.add(i)
  mediaStore.setPathsSelected(
    fresh.map((i) => list[i].file_path),
    d.state,
  )
}

function beginDragSelect(d: DragSelect) {
  const start = displayList.value[d.startIdx]
  if (!start) return
  void mediaStore.selectMedia(start)
  d.state = mediaStore.togglePathSelected(start.file_path)
  d.painted.add(d.startIdx)
  // The pressed item's own row too, when Shift is held.
  if (d.shift) paintIndex(d.startIdx)
}

function onCellMouseDown(e: MouseEvent, idx: number) {
  if (!selectMode.value || e.button !== 0) return
  const target = e.target as HTMLElement | null
  if (target?.closest('.fav-btn')) return
  // No text selection or native drag while painting.
  e.preventDefault()
  dragSelect = {
    startIdx: idx,
    state: null,
    lastX: e.clientX,
    lastY: e.clientY,
    painted: new Set(),
    shift: e.shiftKey,
  }
  if (target?.closest('.select-mark')) {
    const media = displayList.value[idx]
    dragSelect.state = mediaStore.togglePathSelected(media.file_path)
    dragSelect.painted.add(idx)
    if (e.shiftKey) paintIndex(idx)
  }
}

function sweep(fromX: number, fromY: number, toX: number, toY: number) {
  const d = dragSelect
  if (!d) return
  const dist = Math.hypot(toX - fromX, toY - fromY)
  const step = Math.max(4, cellSize.value / 3)
  const n = Math.max(1, Math.ceil(dist / step))
  for (let i = 1; i <= n; i++) {
    const x = fromX + ((toX - fromX) * i) / n
    const y = fromY + ((toY - fromY) * i) / n
    const idx = indexAt(x, y)
    if (idx < 0) continue
    if (d.state === null) {
      if (idx === d.startIdx) continue
      beginDragSelect(d)
    }
    paintIndex(idx)
  }
}

function onDragSelectMove(e: MouseEvent) {
  const d = dragSelect
  if (!d) return
  if ((e.buttons & 1) === 0) {
    // The button came up outside the window.
    endDragSelect()
    return
  }
  d.shift = e.shiftKey
  sweep(d.lastX, d.lastY, e.clientX, e.clientY)
  d.lastX = e.clientX
  d.lastY = e.clientY
  if (d.state !== null) startAutoScroll()
}

function autoScrollTick() {
  autoScrollId = null
  const d = dragSelect
  const el = container.value
  if (!d || d.state === null || !el) return
  const rect = el.getBoundingClientRect()
  let delta = 0
  if (d.lastY < rect.top + AUTO_SCROLL_EDGE) {
    delta = -Math.ceil(((rect.top + AUTO_SCROLL_EDGE - d.lastY) / AUTO_SCROLL_EDGE) * AUTO_SCROLL_MAX)
  } else if (d.lastY > rect.bottom - AUTO_SCROLL_EDGE) {
    delta = Math.ceil(((d.lastY - (rect.bottom - AUTO_SCROLL_EDGE)) / AUTO_SCROLL_EDGE) * AUTO_SCROLL_MAX)
  }
  if (delta === 0) return
  delta = Math.max(-AUTO_SCROLL_MAX * 2, Math.min(AUTO_SCROLL_MAX * 2, delta))
  const before = el.scrollTop
  el.scrollTop = before + delta
  if (el.scrollTop === before) return
  // Paint what scrolled under the (still) pointer, clamped into the grid.
  const y = Math.min(rect.bottom - 1, Math.max(rect.top + 1, d.lastY))
  sweep(d.lastX, y - (el.scrollTop - before), d.lastX, y)
  autoScrollId = requestAnimationFrame(autoScrollTick)
}

function startAutoScroll() {
  if (autoScrollId === null) autoScrollId = requestAnimationFrame(autoScrollTick)
}

function stopAutoScroll() {
  if (autoScrollId !== null) cancelAnimationFrame(autoScrollId)
  autoScrollId = null
}

function endDragSelect() {
  dragSelect = null
  stopAutoScroll()
}

function scrollIndexIntoView(idx: number) {
  if (!container.value) return
  const row = Math.floor(idx / columns.value)
  const rowTop = padding + row * cellSize.value
  const rowBottom = rowTop + cellSize.value
  const viewTop = container.value.scrollTop
  const viewBottom = viewTop + containerHeight.value
  if (rowTop < viewTop) {
    container.value.scrollTop = rowTop - padding
  } else if (rowBottom > viewBottom) {
    container.value.scrollTop = rowBottom - containerHeight.value + padding
  }
}

// Called from App.vue when the MediaViewer closes — the user may have
// navigated far from the initially-clicked thumbnail, so we center the
// selected row in the viewport instead of just nudging to the edge.
// No-op if the row is already fully visible.
function scrollSelectedIntoView() {
  const path = mediaStore.selectedMedia?.file_path
  if (!path || !container.value) return
  const list = displayList.value
  const idx = list.findIndex((m) => m.file_path === path)
  if (idx < 0) return
  const row = Math.floor(idx / columns.value)
  const rowTop = padding + row * cellSize.value
  const rowBottom = rowTop + cellSize.value
  const viewTop = container.value.scrollTop
  const viewBottom = viewTop + containerHeight.value
  if (rowTop >= viewTop && rowBottom <= viewBottom) return
  const centered = rowTop - (containerHeight.value - cellSize.value) / 2
  const maxTop = Math.max(0, totalHeight.value - containerHeight.value)
  container.value.scrollTop = Math.max(0, Math.min(centered, maxTop))
}

defineExpose({ scrollSelectedIntoView })

function rowTopOf(idx: number): number {
  return padding + Math.floor(idx / columns.value) * cellSize.value
}

// The first item of the topmost row in view.
function topIndex(): number {
  const row = Math.floor((scrollTop.value - padding) / cellSize.value)
  return Math.max(0, row) * columns.value
}

function scrollTo(top: number) {
  if (!container.value) return
  container.value.scrollTop = Math.max(0, top)
  scrollTop.value = container.value.scrollTop
}

// Another view (folder, filter, search, sort) starts at the top. The same view
// with other items (an import, a delete, a grade) keeps the item at the top of
// the window where it is.
watch(
  [
    displayList,
    () => JSON.stringify(foldersStore.scope),
    () => mediaStore.filteredPaths,
    () => searchStore.scores,
    () => searchStore.tagPaths,
    () => mediaStore.favoritesOnly,
    () => mediaStore.showHidden,
    () => mediaStore.sortOrder,
  ],
  ([list, ...view], [before, ...viewBefore]) => {
    if (view.some((v, i) => v !== viewBefore[i])) {
      scrollTo(0)
      return
    }
    if (list === before || scrollTop.value === 0) return
    const first = topIndex()
    const offset = scrollTop.value - rowTopOf(first)
    const indexOf = new Map(list.map((m, i) => [m.file_path, i]))
    // The item itself may be gone: then the next one that is still here.
    for (const m of before.slice(first)) {
      const idx = indexOf.get(m.file_path)
      if (idx === undefined) continue
      scrollTo(rowTopOf(idx) + offset)
      return
    }
  },
  { flush: 'post' },
)

function onSelect(media: Media) {
  mediaStore.selectMedia(media)
  // On touch there is no dblclick affordance — a single tap opens the viewer.
  if (props.mobile) emit('open', media)
}

function onContextMenu(media: Media, e: MouseEvent) {
  // The desktop right-click menu (folders, upscale, delete…) is out of scope
  // on mobile; a long-press must not surface it.
  if (props.mobile) return
  // Select mode shows the menu with every item disabled, and leaves the
  // focus where it is.
  if (!selectMode.value) mediaStore.selectMedia(media)
  contextMenu.value = { x: e.clientX, y: e.clientY, media }
}

function closeContextMenu() {
  contextMenu.value = null
}

function ctxFindSimilar() {
  if (contextMenu.value) {
    searchStore.submitSimilar(contextMenu.value.media)
    contextMenu.value = null
  }
}

function ctxUpscale() {
  if (contextMenu.value) {
    emit('upscale', contextMenu.value.media)
    contextMenu.value = null
  }
}

async function ctxRetagWithVlm() {
  if (!contextMenu.value) return
  const target = contextMenu.value.media
  closeContextMenu()
  try {
    const { tags } = await tagOne(target.file_path)
    toast.show(`Re-tagged with ${tags.length} tag${tags.length !== 1 ? 's' : ''}`, 'success')
  } catch (e) {
    toast.show(isGpuBusyTraining(e) ? GPU_BUSY_TEXT : `Re-tag failed: ${e instanceof Error ? e.message : String(e)}`, 'warn')
  }
}

function ctxPlayground() {
  if (!contextMenu.value) return
  const target = contextMenu.value.media
  closeContextMenu()
  emit('playground', target)
}

function ctxImageToVideo() {
  if (!contextMenu.value) return
  const target = contextMenu.value.media
  closeContextMenu()
  emit('imageToVideo', target)
}

function ctxDelete() {
  if (contextMenu.value) {
    const media = contextMenu.value.media
    contextMenu.value = null
    if (confirm(`Delete "${media.file_name ?? fileName(media.file_path)}"?`)) {
      mediaStore.removeMedia(media)
    }
  }
}

// Paths targeted by the current context-menu action — if the right-clicked
// media is already part of a multi-selection, all of them; otherwise just
// the one under the cursor. We latch this at menu-open time so changing
// selection via a subsequent click doesn't surprise the user mid-submenu.
const contextTargetPaths = computed<string[]>(() => {
  if (!contextMenu.value) return []
  return [contextMenu.value.media.file_path]
})

const contextInsideManualFolder = computed(() =>
  foldersStore.scope.kind === 'manual' ? foldersStore.scope.id : null,
)

function ctxAddToFolder(folderId: string) {
  if (!contextMenu.value) return
  const paths = contextTargetPaths.value
  const f = foldersStore.manualFolders.find((x) => x.id === folderId)
  if (!f) return
  const added = foldersStore.addToManualFolder(folderId, paths)
  closeContextMenu()
  if (added > 0) {
    toast.show(`${added} item${added === 1 ? '' : 's'} added to ${f.name}`)
  } else {
    toast.show(`Already in ${f.name}`, 'warn')
  }
}

function ctxAddToNewFolder() {
  if (!contextMenu.value) return
  const paths = contextTargetPaths.value
  foldersUi.openNewFolder(paths)
  closeContextMenu()
}

function ctxNewSmartFromSelection() {
  if (!contextMenu.value) return
  const m = contextMenu.value.media
  const modelName =
    Array.isArray(m.model) && m.model.length > 0 ? m.model[0] : null
  foldersUi.openSmartEditor(
    'new',
    modelName
      ? { match: 'all', conditions: [{ field: 'model', op: 'is', value: modelName }] }
      : { match: 'all', conditions: [{ field: 'favorite', op: 'is', value: true }] },
  )
  closeContextMenu()
}

function ctxRemoveFromCurrent() {
  if (!contextMenu.value) return
  const folderId = contextInsideManualFolder.value
  if (!folderId) return
  const paths = contextTargetPaths.value
  const removed = foldersStore.removeFromManualFolder(folderId, paths)
  const f = foldersStore.manualFolders.find((x) => x.id === folderId)
  closeContextMenu()
  if (removed > 0 && f) {
    toast.show(`Removed from ${f.name}`)
  }
}

// Drag source: broadcast the selected media paths so folder rows (drop
// targets) can pick them up. If the dragged item is not in the current
// selection, fall back to a single-item drag.
const dragGhostCount = ref<number | null>(null)
const dragGhostPos = ref({ x: 0, y: 0 })

function onThumbDragStart(e: DragEvent, media: Media) {
  if (!e.dataTransfer) return
  const selected = mediaStore.selectedMedia
  const paths =
    selected && selected.file_path === media.file_path
      ? [media.file_path]
      : [media.file_path]
  e.dataTransfer.setData('application/x-metascan-paths', JSON.stringify(paths))
  e.dataTransfer.effectAllowed = 'copy'
  dragGhostCount.value = paths.length

  // Minimal, translucent drag image — the real visual cue is the pill.
  const ghost = document.createElement('div')
  ghost.style.cssText =
    'width:80px;height:80px;background:#3b82f6;border-radius:6px;opacity:0.5;'
  document.body.appendChild(ghost)
  e.dataTransfer.setDragImage(ghost, 40, 40)
  setTimeout(() => ghost.remove(), 0)
}

function onThumbDrag(e: DragEvent) {
  if (e.clientX || e.clientY) {
    dragGhostPos.value = { x: e.clientX, y: e.clientY }
  }
}

function onThumbDragEnd() {
  dragGhostCount.value = null
}
</script>

<template>
  <div class="thumbnail-grid-wrapper">
    <div ref="container" class="thumbnail-grid" @scroll="onScroll">
      <!-- Empty state -->
      <div v-if="displayList.length === 0 && !mediaStore.loading" class="empty-state">
        <span class="empty-icon">🖼</span>
        <span>No media to display</span>
        <span class="empty-hint">Try adjusting your filters. Files in your library folders appear on their own.</span>
      </div>

      <div v-else class="scroll-spacer" :style="{ height: totalHeight + 'px' }">
        <div
          v-for="item in visibleItems"
          :key="item.media.file_path"
          class="grid-cell"
          @mousedown="onCellMouseDown($event, item.row * columns + item.col)"
          :style="{
            position: 'absolute',
            left: padding + item.col * cellSize + 'px',
            top: padding + item.row * cellSize + 'px',
            width: settingsStore.thumbnailSize[0] + 'px',
            height: settingsStore.thumbnailSize[1] + 'px',
          }"
        >
          <ThumbnailCard
            :media="item.media"
            :size="settingsStore.thumbnailSize[0]"
            :selected="mediaStore.selectedMedia?.file_path === item.media.file_path"
            :defer-load="isScrolling"
            :in-folder="
              manualMemberPaths.has(item.media.file_path) &&
              foldersStore.scope.kind !== 'manual'
            "
            :select-mode="selectMode"
            :checked="selectMode && mediaStore.selectedPaths.has(item.media.file_path)"
            :draggable="!mobile && !selectMode"
            @click="onSelect(item.media)"
            @dblclick="emit('open', item.media)"
            @contextmenu.prevent="onContextMenu(item.media, $event)"
            @dragstart="onThumbDragStart($event, item.media)"
            @drag="onThumbDrag"
            @dragend="onThumbDragEnd"
          />
        </div>
      </div>
    </div>

    <!-- Context menu -->
    <Teleport to="body">
      <div
        v-if="contextMenu"
        class="context-menu"
        :class="{ 'all-disabled': selectMode }"
        :style="{ left: contextMenu.x + 'px', top: contextMenu.y + 'px' }"
        :title="selectMode ? 'Not available in Select mode' : undefined"
      >
        <!-- A disabled fieldset disables every button inside it: Select
             mode keeps the menu but none of its actions. -->
        <fieldset class="ctx-fieldset" :disabled="selectMode">
        <button @click="emit('open', contextMenu!.media); closeContextMenu()">
          Open
        </button>
        <button @click="ctxFindSimilar">Find Similar</button>
        <button @click="ctxUpscale">Upscale</button>
        <button
          v-if="modelsStore.isVlmReady"
          @click="ctxRetagWithVlm"
        >
          Re-tag with Qwen3-VL
        </button>
        <button
          v-if="modelsStore.isVlmReady"
          @click="ctxPlayground"
        >
          Prompt Playground…
        </button>
        <button v-if="!contextMenu.media.is_video" @click="ctxImageToVideo">
          Image to Video…
        </button>
        <hr />
        <div class="context-sub-host">
          <button type="button" class="sub-anchor">
            <span>Add to folder</span>
            <span class="arrow">▶</span>
          </button>
          <div class="context-sub">
            <button
              v-for="f in foldersStore.manualFolders"
              :key="f.id"
              @click="ctxAddToFolder(f.id)"
            >
              <i class="pi pi-folder" /> {{ f.name }}
            </button>
            <div
              v-if="foldersStore.manualFolders.length === 0"
              class="sub-empty"
            >
              No folders yet
            </div>
            <hr />
            <button @click="ctxAddToNewFolder">
              <i class="pi pi-plus" /> New folder…
            </button>
          </div>
        </div>
        <button @click="ctxNewSmartFromSelection">
          New smart folder from selection…
        </button>
        <template v-if="contextInsideManualFolder">
          <hr />
          <button @click="ctxRemoveFromCurrent">Remove from this folder</button>
        </template>
        <hr />
        <button class="danger" @click="ctxDelete">Delete</button>
        </fieldset>
      </div>
    </Teleport>

    <!-- Drag-count pill: follows the cursor while a drag is active so the
         user sees exactly how many items will land on the drop target. -->
    <Teleport to="body">
      <div
        v-if="dragGhostCount !== null"
        class="drag-count"
        :style="{
          left: dragGhostPos.x + 12 + 'px',
          top: dragGhostPos.y + 12 + 'px',
        }"
      >
        {{ dragGhostCount }} item{{ dragGhostCount === 1 ? '' : 's' }}
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.thumbnail-grid-wrapper {
  display: flex;
  flex-direction: column;
  height: 100%;
}

.thumbnail-grid {
  overflow-y: auto;
  overflow-x: hidden;
  flex: 1;
  background: var(--surface-ground);
}

.scroll-spacer {
  position: relative;
  width: 100%;
}

.empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  height: 100%;
  gap: 8px;
  color: var(--text-color-secondary);
  font-size: 14px;
}

.empty-icon {
  font-size: 48px;
  opacity: 0.4;
}

.empty-hint {
  font-size: 12px;
  opacity: 0.7;
}
</style>

<style>
/* Context menu - unscoped so Teleport works */
.context-menu {
  position: fixed;
  z-index: 2000;
  background: var(--surface-section, #fff);
  border: 1px solid var(--surface-border, #e2e8f0);
  border-radius: 8px;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.15);
  padding: 4px;
  min-width: 160px;
}

.context-menu button {
  display: block;
  width: 100%;
  padding: 6px 12px;
  border: none;
  background: transparent;
  color: var(--text-color, #1e293b);
  font-size: 13px;
  text-align: left;
  cursor: pointer;
  border-radius: 4px;
}

.context-menu button:hover {
  background: var(--surface-hover, #f1f5f9);
}

.context-menu button.danger {
  color: var(--danger-color, #ef4444);
}

.ctx-fieldset {
  border: none;
  margin: 0;
  padding: 0;
  min-width: 0;
}

.context-menu button:disabled,
.context-menu button:disabled:hover {
  opacity: 0.45;
  cursor: default;
  background: transparent;
}

.context-menu.all-disabled .context-sub-host:hover .context-sub {
  display: none;
}

.context-menu.all-disabled .context-sub-host:hover > .sub-anchor {
  background: transparent;
}

.context-menu hr {
  border: none;
  border-top: 1px solid var(--surface-border, #e2e8f0);
  margin: 4px 0;
}

.context-menu button i.pi {
  margin-right: 6px;
  font-size: 12px;
  color: var(--text-color-secondary, #64748b);
}

.context-sub-host {
  position: relative;
}

.context-sub-host .sub-anchor {
  display: flex;
  width: 100%;
  align-items: center;
  justify-content: space-between;
  padding: 6px 12px;
  border: none;
  background: transparent;
  color: var(--text-color, #1e293b);
  font-size: 13px;
  text-align: left;
  cursor: pointer;
  border-radius: 4px;
}

.context-sub-host .sub-anchor:hover,
.context-sub-host:hover > .sub-anchor {
  background: var(--surface-hover, #f1f5f9);
}

.context-sub-host .arrow {
  color: var(--text-color-secondary, #64748b);
  font-size: 10px;
}

.context-sub {
  display: none;
  position: absolute;
  left: 100%;
  top: -5px;
  min-width: 220px;
  background: var(--surface-section, #fff);
  border: 1px solid var(--surface-border, #e2e8f0);
  border-radius: 8px;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.15);
  padding: 4px;
  z-index: 2001;
}

.context-sub-host:hover .context-sub {
  display: block;
}

.context-sub button {
  display: block;
  width: 100%;
  padding: 6px 12px;
  border: none;
  background: transparent;
  color: var(--text-color, #1e293b);
  font-size: 13px;
  text-align: left;
  cursor: pointer;
  border-radius: 4px;
}

.context-sub button:hover {
  background: var(--surface-hover, #f1f5f9);
}

.context-sub hr {
  border: none;
  border-top: 1px solid var(--surface-border, #e2e8f0);
  margin: 4px 0;
}

.context-sub .sub-empty {
  padding: 6px 12px;
  color: var(--text-color-secondary, #64748b);
  font-size: 12px;
}

.drag-count {
  position: fixed;
  z-index: 2000;
  pointer-events: none;
  background: var(--primary-color, #3b82f6);
  color: #fff;
  font-size: 12px;
  font-weight: 700;
  padding: 6px 12px;
  border-radius: 999px;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.15);
}
</style>
