<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useFilmStore } from '../../stores/film'
import { useStoryboardStore } from '../../stores/storyboard'
import FilmMonitor from './FilmMonitor.vue'
import FilmTakes from './FilmTakes.vue'
import FilmTimeline from './FilmTimeline.vue'
import SceneEditor from './SceneEditor.vue'
import ShotEditor from './ShotEditor.vue'
import StoryList from './StoryList.vue'
import StoryMessage from './StoryMessage.vue'

const film = useFilmStore()
const store = useStoryboardStore()
const root = ref<HTMLElement | null>(null)
const right = ref<HTMLElement | null>(null)
const track = ref<InstanceType<typeof FilmTimeline> | null>(null)

const editor = ref<HTMLElement | null>(null)
watch(
  () => [store.selectedPanelId, store.openScene?.id],
  () => editor.value?.scrollTo({ top: 0 }),
)

// ---- the divider: how high the film is above the editor -------------------
const HEIGHT_KEY = 'metascan.storyboard.filmHeight.v1'
const MIN_FILM = 140 // the controls and the timeline
const MIN_EDITOR = 160
const MONITOR_FROM = 220 // below this there is no room for a picture

const wanted = ref(Number(localStorage.getItem(HEIGHT_KEY)) || 380)
const room = ref(900)
const height = ref(wanted.value)
function fit(): void {
  room.value = right.value?.clientHeight || room.value
  height.value = Math.max(MIN_FILM, Math.min(room.value - MIN_EDITOR, wanted.value))
}
const observer = new ResizeObserver(fit)
onMounted(() => right.value && observer.observe(right.value))

function setHeight(value: number): void {
  wanted.value = value
  fit()
  wanted.value = height.value
}
function saveHeight(): void {
  localStorage.setItem(HEIGHT_KEY, String(Math.round(height.value)))
}

let grab: { y: number; height: number } | null = null
function onDown(e: PointerEvent): void {
  if (e.button !== 0) return
  ;(e.currentTarget as HTMLElement).setPointerCapture(e.pointerId)
  grab = { y: e.clientY, height: height.value }
}
function onMove(e: PointerEvent): void {
  if (grab) setHeight(grab.height + e.clientY - grab.y)
}
function onUp(): void {
  if (grab) saveHeight()
  grab = null
}
function onDividerKey(e: KeyboardEvent): void {
  if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return
  e.preventDefault()
  setHeight(height.value + (e.key === 'ArrowUp' ? -20 : 20))
  saveHeight()
}

// ---- keys: Space plays, left and right change shot ------------------------
function covered(): boolean {
  // A dialog or the viewer lies over the timeline.
  const el = track.value?.$el as HTMLElement | undefined
  if (!el) return true
  const r = el.getBoundingClientRect()
  return !el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2))
}
function onKey(e: KeyboardEvent): void {
  if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return
  const target = e.target as HTMLElement
  const inView = root.value?.contains(target)
  if (!inView && target !== document.body) return
  if (target.closest('input, textarea, select, [contenteditable]')) return
  const space = e.key === ' '
  if (!space && e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
  // Space presses the button it is on, except where it would only select a shot.
  if (space && target.closest('button, a') && !target.closest('[data-space-plays]')) return
  if (covered()) return
  e.preventDefault()
  if (!space) film.step(e.key === 'ArrowRight' ? 1 : -1)
  else if (!e.repeat) film.toggle()
}
onMounted(() => window.addEventListener('keydown', onKey))
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKey)
  observer.disconnect()
})

function clock(seconds: number): string {
  const s = Math.floor(seconds)
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}
</script>

<template>
  <div ref="root" class="film">
    <StoryList class="list" data-space-plays />
    <div ref="right" class="right">
      <section class="panel" :style="{ height: `${height}px` }" aria-label="Film">
        <div v-show="height >= MONITOR_FROM" class="stage">
          <FilmMonitor />
          <FilmTakes />
        </div>
        <div class="controls">
          <button
            type="button"
            class="play"
            data-space-plays
            :aria-label="film.playing ? 'Pause' : 'Play film'"
            title="Play or pause (Space)"
            @click="film.toggle()"
          >
            <i class="pi" :class="film.playing ? 'pi-pause' : 'pi-play'" />
          </button>
          <span class="time">{{ clock(film.at) }} / {{ clock(film.total) }}</span>
          <span class="grow" />
          <label>
            <input v-model="film.showGaps" type="checkbox" />
            Show unfilmed shots as cards
          </label>
        </div>
        <FilmTimeline ref="track" data-space-plays />
      </section>
      <div
        class="divider"
        role="separator"
        aria-orientation="horizontal"
        aria-label="Height of the film"
        :aria-valuenow="Math.round(height)"
        :aria-valuemin="MIN_FILM"
        :aria-valuemax="room - MIN_EDITOR"
        tabindex="0"
        title="Drag to resize"
        data-testid="film-divider"
        @pointerdown="onDown"
        @pointermove="onMove"
        @pointerup="onUp"
        @pointercancel="onUp"
        @keydown="onDividerKey"
      />
      <div class="below">
        <main ref="editor" class="editor">
          <SceneEditor
            v-if="store.openScene"
            :key="`scene-${store.openScene.id}`"
            :scene="store.openScene"
          />
          <ShotEditor
            v-else-if="store.selectedPanel && store.selectedScene"
            :key="`shot-${store.selectedPanel.id}`"
            :panel="store.selectedPanel"
            :scene="store.selectedScene"
          />
          <p v-else-if="!store.tree?.scenes.length" class="hint">
            No scenes yet. Use <b>Compose</b> to write the story from a premise, or
            <b>Import text</b> in the ⋯ menu to start from a script.
          </p>
          <p v-else class="hint">Select a shot or a scene.</p>
        </main>
        <StoryMessage v-if="store.rewriteResult" :result="store.rewriteResult" />
      </div>
    </div>
  </div>
</template>

<style scoped>
.film {
  display: grid;
  grid-template-columns: 270px minmax(0, 1fr);
  flex: 1;
  min-height: 0;
}

.list {
  min-height: 0;
  overflow-y: auto;
  border-right: 1px solid var(--surface-border);
}

.right {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
}

.panel {
  flex: none;
  display: flex;
  flex-direction: column;
  justify-content: flex-end;
  gap: 8px;
  padding: 10px 14px 8px;
  overflow: hidden;
}

.stage {
  flex: 1;
  display: flex;
  gap: 14px;
  min-height: 0;
}

.controls {
  flex: none;
  display: flex;
  align-items: center;
  gap: 10px;
  color: var(--text-color-secondary);
  font-size: 12px;
}

.controls label {
  display: flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
}

.play {
  width: 30px;
  height: 30px;
  border: none;
  border-radius: 50%;
  background: var(--primary-color);
  color: var(--surface-card);
  cursor: pointer;
}

.play .pi {
  font-size: 12px;
}

.time {
  color: var(--text-color);
  font-size: 13px;
  font-variant-numeric: tabular-nums;
}

.grow {
  flex: 1;
}

.below {
  position: relative;
  flex: 1;
  min-height: 0;
}

.editor {
  height: 100%;
  padding: 14px 18px 70px;
  overflow-y: auto;
  scrollbar-gutter: stable;
}

.hint {
  color: var(--text-color-secondary);
  font-size: 13px;
}

.divider {
  flex: none;
  height: 7px;
  border-top: 1px solid var(--surface-border);
  border-bottom: 1px solid var(--surface-border);
  background: var(--surface-hover);
  cursor: row-resize;
  touch-action: none;
}

.divider:hover,
.divider:focus-visible {
  outline: none;
  background: var(--primary-color);
}
</style>
