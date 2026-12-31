<template>
  <div class="storyboard-view">
    <div v-if="isMobile" class="mobile-note">
      <p>The storyboard editor is desktop-only.</p>
      <RouterLink to="/">Back to library</RouterLink>
    </div>
    <div v-else-if="id === undefined" class="storyboard-shell">
      <StoryboardLanding />
    </div>
    <div v-else-if="notFound" class="storyboard-shell">
      <p>Storyboard not found.</p>
      <RouterLink to="/storyboard">All storyboards</RouterLink>
    </div>
    <div v-else class="sb-root">
      <header class="sb-header">
        <span v-if="store.tree" class="sb-sum" data-testid="film-sum">{{ summary }}</span>
        <span v-if="store.story.running" class="sb-chip">
          {{ store.story.stage === 'replan' ? 'Rewriting' : 'Writing the story' }}
          <template v-if="store.story.total">{{ store.story.done }}/{{ store.story.total }}</template>
        </span>
        <span v-if="filmNote" class="sb-chip">{{ filmNote }}</span>
        <span v-if="store.compile.running" class="sb-chip">
          Writing video prompts {{ store.compile.done }}/{{ store.compile.total }}
        </span>
        <button
          v-if="busy"
          type="button"
          class="sb-btn"
          title="Stop writing, filming and exporting"
          @click="store.cancelAll()"
        >
          Stop
        </button>
        <div class="sb-actions">
          <button
            type="button"
            class="sb-btn"
            :disabled="!states.some((s) => s.taken) || store.filmExport !== null"
            title="Join the chosen takes into one video in the library"
            @click="store.exportFilm()"
          >
            Export film
          </button>
          <button
            type="button"
            class="sb-btn sb-btn--primary"
            data-testid="update-film"
            :disabled="todo === 0 || store.filmUpdate !== null"
            @click="updateOpen = true"
          >
            {{ updateLabel }}
          </button>
          <Button
            label="Compose"
            icon="pi pi-sparkles"
            text
            :disabled="!store.tree"
            @click="composeOpen = true"
          />
          <Button
            icon="pi pi-ellipsis-h"
            text
            rounded
            aria-label="More actions"
            title="More actions"
            :disabled="!store.tree"
            @click="overflowMenu?.toggle($event)"
          />
          <Button
            icon="pi pi-cog"
            text
            rounded
            aria-label="Storyboard settings"
            title="Storyboard settings"
            :disabled="!store.tree"
            @click="settingsOpen = true"
          />
          <Menu ref="overflowMenu" :model="overflowItems" :popup="true" />
        </div>
      </header>

      <div v-for="e in errors" :key="e.text" class="sb-error" role="alert">
        <pre>{{ e.text }}</pre>
        <button type="button" class="sb-btn" @click="copyError(e.text)">
          {{ copied === e.text ? 'Copied' : 'Copy' }}
        </button>
        <button type="button" class="sb-btn" aria-label="Close" @click="e.clear">×</button>
      </div>

      <FilmView v-if="store.tree" />
      <div v-else-if="store.loading" class="sb-loading">Loading…</div>
    </div>

    <UpdateFilmDialog v-if="updateOpen" @close="updateOpen = false" />
    <ImportTextDialog v-if="importOpen" @close="importOpen = false" />
    <OutlineDialog v-if="composeOpen" :open="composeOpen" @close="composeOpen = false" />
    <StoryboardSettingsDialog v-if="settingsOpen" @close="settingsOpen = false" />

  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import Menu from 'primevue/menu'
import type { MenuItem } from 'primevue/menuitem'
import { useViewport } from '../composables/useViewport'
import { useStoryboardStore } from '../stores/storyboard'
import { copyToClipboard } from '../utils/clipboard'
import StoryboardLanding from '../components/storyboard/StoryboardLanding.vue'
import FilmView from '../components/storyboard/FilmView.vue'
import UpdateFilmDialog from '../components/storyboard/UpdateFilmDialog.vue'
import ImportTextDialog from '../components/storyboard/ImportTextDialog.vue'
import OutlineDialog from '../components/storyboard/OutlineDialog.vue'
import StoryboardSettingsDialog from '../components/storyboard/StoryboardSettingsDialog.vue'

const props = defineProps<{ id?: number }>()
const { isMobile } = useViewport()
const store = useStoryboardStore()
const route = useRoute()
const router = useRouter()
const shotInUrl = computed(() => Number(route.query.shot) || null)
let unmounted = false
onBeforeUnmount(() => (unmounted = true))
const importOpen = ref(false)
const updateOpen = ref(false)
const composeOpen = ref(false)
const settingsOpen = ref(false)

// ---- errors that do not belong to one shot --------------------------------
const errors = computed(() => {
  const { story, compile } = store
  return [
    { text: store.error, clear: () => (store.error = null) },
    { text: story.error && `Writing failed: ${story.error}`, clear: () => (story.error = null) },
    {
      text: compile.error && `Writing the video prompts failed: ${compile.error}`,
      clear: () => (compile.error = null),
    },
  ].flatMap(({ text, clear }) => (text ? [{ text, clear }] : []))
})
const copied = ref<string | null>(null)
async function copyError(text: string): Promise<void> {
  await copyToClipboard(text)
  copied.value = text
  setTimeout(() => (copied.value = null), 1500)
}
const overflowMenu = ref<InstanceType<typeof Menu> | null>(null)

const overflowItems = computed<MenuItem[]>(() => [
  {
    label: 'Import text',
    icon: 'pi pi-file-import',
    disabled: !store.tree,
    command: () => (importOpen.value = true),
  },
])

// ---- the film's state ------------------------------------------------------
const states = computed(() =>
  (store.tree?.scenes ?? [])
    .flatMap((s) => s.panels)
    .map((p) => ({ state: store.shotStatus.get(p.id)?.state, taken: p.videos.length > 0 })),
)
const inState = (state: string) => states.value.filter((s) => s.state === state).length
const todo = computed(() => inState('not_filmed') + inState('out_of_date'))
const summary = computed(() => {
  const parts: [number, string][] = [
    [inState('up_to_date'), 'up to date'],
    [inState('out_of_date'), 'out of date'],
    [inState('not_filmed'), 'not filmed'],
    [inState('busy'), 'filming'],
  ]
  return parts.flatMap(([n, text]) => (n ? `${n} ${text}` : [])).join(', ')
})
const updateLabel = computed(() => {
  if (todo.value) return `Update film (${todo.value} clip${todo.value === 1 ? '' : 's'})`
  if (inState('busy')) return 'Filming…'
  return states.value.length ? 'Film is up to date' : 'Update film'
})
const filmNote = computed(() => {
  if (store.filmExport) {
    const { done, total } = store.filmExport
    return total ? `Exporting ${done}/${total}` : 'Exporting'
  }
  return store.filmUpdate ? 'Updating the film' : null
})
const busy = computed(
  () =>
    store.story.running ||
    store.compile.running ||
    store.filmUpdate !== null ||
    store.filmExport !== null ||
    inState('busy') > 0,
)

// attachWs() registers its cleanup via onUnmounted from inside setup, so it
// must be called exactly once here in the script setup body -- never from
// onMounted or a watcher callback (see storyboard.ts's attachWs comment).
store.attachWs()

// A non-finite id (e.g. /storyboard/abc -> router props does Number('abc')
// -> NaN) and a failed load() (404) both resolve to the same "not found"
// state instead of ever calling store.load(NaN) or rendering a blank shell.
const notFound = computed(() => {
  if (props.id === undefined) return false
  if (!Number.isFinite(props.id)) return true
  return store.error !== null && store.tree === null
})

// Single load path: the immediate watcher fires once on mount (covering the
// initial load) and again on every id change (covering navigation between
// boards), so there's no separate onMounted call that could double-load.
watch(
  () => props.id,
  async (newId) => {
    if (newId === undefined || !Number.isFinite(newId)) return
    await store.load(newId, shotInUrl.value)
    showShotInUrl()
  },
  { immediate: true },
)

// The address names the shot, so a reload or a link comes back to it. Picking
// shots replaces the entry: Back leaves the storyboard.
function showShotInUrl(): void {
  if (unmounted || store.tree === null || store.tree.id !== props.id) return
  const shot = store.selectedPanelId
  if (shot === shotInUrl.value) return
  void router.replace({ query: { ...route.query, shot: shot ?? undefined } })
}
watch(() => store.selectedPanelId, showShotInUrl)
watch(shotInUrl, (shot) => {
  // The shot already on show: a scene may be open in the editor.
  if (shot === null || shot === store.selectedPanelId || store.tree?.id !== props.id) return
  if (!store.selectPanel(shot)) showShotInUrl()
})
</script>

<style scoped>
/* #app is height:100% + overflow:hidden; without an explicit height here
   the view grows with content and every inner overflow-y:auto (rail, shot
   document) has nothing to scroll within. */
.storyboard-view {
  height: 100%;
  min-height: 0;
}

.sb-root {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
}

.sb-header {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 6px 20px;
  border-bottom: 1px solid var(--surface-border);
  flex-shrink: 0;
}

.sb-chip {
  font-size: 12px;
  color: var(--text-color-secondary);
  background: var(--surface-hover);
  padding: 4px 10px;
  border-radius: 999px;
  flex-shrink: 0;
}

.sb-sum {
  color: var(--text-color-secondary);
  font-size: 13px;
}

.sb-btn {
  flex-shrink: 0;
  padding: 5px 12px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font-size: 13px;
  white-space: nowrap;
  cursor: pointer;
}

.sb-btn:hover:not(:disabled) {
  background: var(--surface-hover);
}

.sb-btn--primary,
.sb-btn--primary:hover:not(:disabled) {
  border-color: var(--primary-color);
  background: var(--primary-color);
  color: var(--surface-card);
}

.sb-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.sb-error {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  flex-shrink: 0;
  padding: 6px 20px;
  border-bottom: 1px solid var(--surface-border);
  background: color-mix(in srgb, var(--danger-color) 12%, transparent);
}

.sb-error pre {
  flex: 1;
  min-width: 0;
  max-height: 120px;
  margin: 0;
  padding: 5px 0;
  overflow-y: auto;
  color: var(--danger-color);
  font: inherit;
  font-size: 13px;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.sb-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-left: auto;
  flex-shrink: 0;
}

.sb-loading {
  padding: 40px;
  text-align: center;
  color: var(--text-color-secondary);
  font-size: 14px;
}

.storyboard-shell {
  height: 100%;
  overflow-y: auto;
  padding: 32px 20px;
}
</style>
