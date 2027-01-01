<script setup lang="ts">
import { defineAsyncComponent } from 'vue'
import AppTopBar from './components/layout/AppTopBar.vue'
import { useViewport } from './composables/useViewport'
import ToastHost from './components/layout/ToastHost.vue'
import { onWsConnect, useWebSocket } from './composables/useWebSocket'
import { useFoldersStore } from './stores/folders'
import { useT2iStore } from './stores/t2i'
import { useCategoriesStore } from './stores/categories'
import { useTasteStore } from './stores/taste'
import { useTrainingStore } from './stores/training'
import { useBackgroundStore } from './stores/background'
import { useGpuStore } from './stores/gpu'
import { useLibrariesStore } from './stores/libraries'
import type { CategoriesWsEvent } from './types/websocket'
import type { TasteWsEvent } from './types/taste'

// Non-modal, opened from the Training tab or the top bar's chip, so it floats
// over every page. Closing it never stops a run.
const WriterTrainingDialog = defineAsyncComponent(
  () => import('./components/dialogs/WriterTrainingDialog.vue'),
)

const { isMobile } = useViewport()
const foldersStore = useFoldersStore()
const t2iStore = useT2iStore()
const categoriesStore = useCategoriesStore()
const tasteStore = useTasteStore()
const trainingStore = useTrainingStore()
const backgroundStore = useBackgroundStore()
const gpuStore = useGpuStore()
const librariesStore = useLibrariesStore()

// Scores for the Taste sort (empty until a model exists).
tasteStore.load().catch((e) => console.error('Failed to load taste scores', e))

// Live-sync folder mutations from other tabs / sessions.
useWebSocket('folders', (event, data) => {
  const payload = data as Record<string, unknown>
  if (event === 'folder_created') {
    foldersStore.onFolderCreated(
      payload as unknown as { folder: import('./api/folders').FolderRecord },
    )
  } else if (event === 'folder_updated') {
    foldersStore.onFolderUpdated(
      payload as unknown as { folder: import('./api/folders').FolderRecord },
    )
  } else if (event === 'folder_deleted') {
    foldersStore.onFolderDeleted(payload as unknown as { id: string })
  } else if (event === 'folder_items_changed') {
    foldersStore.onFolderItemsChanged(
      payload as unknown as {
        folder_id: string
        added: string[]
        removed: string[]
      },
    )
  }
})

// Libraries: another tab added, renamed or removed one (refetch), or the
// open library changed (reload: every store holds the old library's data).
useWebSocket('libraries', (event) => librariesStore.handleEvent(event))

// An import of library data adds folders in bulk, with no per-folder events.
useWebSocket('library', (event) => {
  if (event === 'data_imported') void foldersStore.loadFolders()
})

// Category mutations from any tab (or a sticky category riding a grade)
// refresh the list the media viewer's category picker reads.
useWebSocket('categories', (event) => {
  if (event === ('categories_changed' satisfies CategoriesWsEvent)) {
    categoriesStore.load().catch((e) => console.error('Failed to load categories', e))
  }
})

// Taste scorer: new scores refetch the map the Taste sort reads; training
// lifecycle events refresh the Training tab status. Always on so the sort stays
// current whether or not the Training tab is open.
useWebSocket('taste', (event) => {
  if (event === ('scores_updated' satisfies TasteWsEvent)) {
    tasteStore.load().catch((e) => console.error('Failed to load taste scores', e))
    tasteStore.loadStatus().catch((e) => console.error('Failed to load taste status', e))
  } else if (
    event === ('training_started' satisfies TasteWsEvent) ||
    event === ('training_complete' satisfies TasteWsEvent) ||
    event === ('training_failed' satisfies TasteWsEvent)
  ) {
    tasteStore.loadStatus().catch((e) => console.error('Failed to load taste status', e))
  }
})

// Writer LoRA training: always on, so the header chip ("◐ Training …") and
// the GPU-busy state follow a run whether or not the training window is
// open. The light status (no dataset build) is fetched on every WS
// (re)connect — events missed during a gap or a server restart would leave
// a stale "training" state — and WS events keep it current in between.
trainingStore.loadAdapters().catch((e) => console.warn('Failed to load writer adapters', e instanceof Error ? e.message : e))
useWebSocket('training', (event, data) => trainingStore.handleEvent(event, data))
onWsConnect(() => {
  trainingStore.load().catch((e) => console.warn('Failed to load training status', e instanceof Error ? e.message : e))
})

// Background activity pill: one registry status per process. The list is
// refetched on every WS (re)connect (events missed during a gap or a server
// restart), and `process_updated` events keep it current in between.
useWebSocket('background', (event, data) => backgroundStore.handleEvent(event, data))
onWsConnect(() => {
  backgroundStore.load().catch((e) => console.warn('Failed to load background activity', e instanceof Error ? e.message : e))
})

// GPU meter: a sample every two seconds while a tab is open.
useWebSocket('gpu', (event, data) => gpuStore.handleEvent(event, data))
onWsConnect(() => {
  gpuStore.load().catch((e) => console.warn('Failed to load the GPU meter', e instanceof Error ? e.message : e))
})

// New i2v clips change the "Has I2V video" smart-folder rule's membership.
useWebSocket('i2v', (event) => {
  if (event === 'i2v_videos_changed') void foldersStore.refreshI2vSources()
})

// New (or deleted) T2I images change the "Generated with T2I" smart-folder
// rule's membership and belong in the library grid. Always on, so it works
// whether or not the T2I dialog is open: batches keep running on the server
// after the dialog closes. The grid reload is the store's own debounced
// function, which the dialog's forwarder shares, so an open dialog does not
// reload twice.
useWebSocket('t2i', (event) => {
  if (event === 't2i_images_changed') {
    void foldersStore.refreshT2iPaths()
    void t2iStore.scheduleMediaReload()
  }
})
</script>

<template>
  <div class="app-frame">
    <AppTopBar v-if="!isMobile" />
    <div class="app-page"><router-view /></div>
  </div>
  <WriterTrainingDialog v-if="trainingStore.windowOpen" />
  <ToastHost />
</template>

<style scoped>
.app-frame {
  display: flex;
  flex-direction: column;
  height: 100%;
}

.app-page {
  flex: 1;
  min-height: 0;
}
</style>
