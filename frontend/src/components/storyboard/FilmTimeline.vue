<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { thumbnailUrl } from '../../api/client'
import { useFilmStore, type FilmMark } from '../../stores/film'
import { useStoryboardStore } from '../../stores/storyboard'

// One track: the shots in order, as wide as they are long, under their scenes.
const MIN_SHOT_PX = 44

const film = useFilmStore()
const store = useStoryboardStore()

const box = ref<HTMLElement | null>(null)
const boxWidth = ref(800)
const observer = new ResizeObserver(() => {
  boxWidth.value = box.value?.clientWidth || boxWidth.value
})
onMounted(() => box.value && observer.observe(box.value))
onBeforeUnmount(() => observer.disconnect())

// A long film scrolls rather than shrinking its shots to nothing.
const width = computed(() => Math.max(boxWidth.value, film.marks.length * MIN_SHOT_PX))
const px = (seconds: number) => (seconds / (film.total || 1)) * width.value

const scenes = computed(() =>
  (store.tree?.scenes ?? []).flatMap((scene) => {
    const marks = film.marks.filter((m) => m.scene.id === scene.id)
    if (!marks.length) return []
    const seconds = marks.reduce((n, m) => n + m.duration, 0)
    return [{ scene, first: marks[0].panel.id, left: px(marks[0].start), width: px(seconds) }]
  }),
)

function picture(m: FilmMark): string | null {
  const take = m.panel.videos.find((v) => v.id === m.panel.join.chosen_video_id)
  return take ? thumbnailUrl(take.file_path) : null
}
const status = (m: FilmMark) => store.shotStatus.get(m.panel.id)

const continues = (m: FilmMark) => m.panel.join_mode === 'continue'
function joinTitle(m: FilmMark): string {
  if (continues(m)) return `Shot ${m.number} continues from shot ${m.number - 1}. Click for a cut.`
  const text = `Cut. Click to make shot ${m.number} start from the last moments of shot ${m.number - 1}, with its motion and sound.`
  return m.scene.panels[0].id === m.panel.id
    ? `${text} That shot is in the scene before: if the place or time changes, the clip shows the old one for about a second and then cuts.`
    : text
}

// Scrubbing: the selection follows once the pointer is let go.
const scrubbing = ref(false)
function scrub(e: PointerEvent): void {
  const strip = e.currentTarget as HTMLElement
  if (e.type === 'pointerdown') {
    if (e.button !== 0) return
    strip.setPointerCapture(e.pointerId)
    scrubbing.value = true
    e.preventDefault()
  }
  if (!scrubbing.value) return
  const rect = strip.getBoundingClientRect()
  const part = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width))
  film.seek(part * film.total)
}
function letGo(): void {
  if (!scrubbing.value) return
  scrubbing.value = false
  film.followPlayhead()
}

const head = computed(() => px(film.at))
watch(head, (x) => {
  const el = box.value
  if (!el || scrubbing.value || el.scrollWidth <= el.clientWidth) return
  if (x < el.scrollLeft + 20 || x > el.scrollLeft + el.clientWidth - 40)
    el.scrollLeft = Math.max(0, x - el.clientWidth / 4)
})
</script>

<template>
  <div ref="box" class="timeline" data-testid="film-timeline">
    <div class="track" :style="{ width: `${width}px` }">
      <button
        v-for="s in scenes"
        :key="`s${s.scene.id}`"
        type="button"
        class="scene"
        :style="{ left: `${s.left}px`, width: `${s.width - 3}px` }"
        :title="s.scene.name"
        @click="film.pick(s.first)"
      >
        {{ s.scene.name }}
      </button>

      <button
        v-for="m in film.marks"
        :key="m.panel.id"
        type="button"
        class="shot"
        :class="{ empty: !picture(m), on: m.panel.id === store.selectedPanelId }"
        :style="{ left: `${px(m.start)}px`, width: `${px(m.duration) - 3}px` }"
        :title="`Shot ${m.number}: ${status(m)?.text}`"
        :aria-label="`Shot ${m.number}, ${status(m)?.text}`"
        :aria-current="m.panel.id === store.selectedPanelId"
        @click="film.pick(m.panel.id)"
      >
        <img v-if="picture(m)" :src="picture(m)!" alt="" draggable="false" />
        <i v-if="status(m)?.state === 'out_of_date'" class="flag stale" />
        <i v-else-if="status(m)?.state === 'busy'" class="flag busy">
          <i :style="{ width: `${(status(m)?.progress ?? 0) * 100}%` }" />
        </i>
        <span>{{ m.number }}</span>
      </button>

      <template v-if="store.tree?.video_target">
        <button
          v-for="m in film.marks.slice(1)"
          :key="`j${m.panel.id}`"
          type="button"
          class="join"
          :class="{ continues: continues(m) }"
          :style="{ left: `${px(m.start) - 1.5}px` }"
          :title="joinTitle(m)"
          :aria-label="`Shot ${m.number} continues from shot ${m.number - 1}`"
          :aria-pressed="continues(m)"
          @click="store.setJoin(m.panel.id, continues(m) ? 'cut' : 'continue')"
        >
          {{ continues(m) ? '∞' : '✂' }}
        </button>
      </template>

      <div
        class="rule"
        title="Drag to move through the film"
        data-testid="film-rule"
        @pointerdown="scrub"
        @pointermove="scrub"
        @pointerup="letGo"
        @pointercancel="letGo"
      />
      <div v-if="film.marks.length" class="head" :style="{ left: `${head}px` }" />
    </div>
  </div>
</template>

<style scoped>
.timeline {
  flex: none;
  overflow-x: auto;
  overflow-y: hidden;
  user-select: none;
}

.track {
  position: relative;
  height: 84px;
}

.scene {
  position: absolute;
  top: 0;
  height: 17px;
  padding: 0 0 0 3px;
  overflow: hidden;
  border: none;
  border-left: 1px solid var(--text-color-secondary);
  background: none;
  color: var(--text-color-secondary);
  font-size: 11px;
  text-align: left;
  text-overflow: ellipsis;
  white-space: nowrap;
  cursor: pointer;
}

.scene:hover {
  color: var(--text-color);
}

.shot {
  position: absolute;
  top: 20px;
  height: 50px;
  padding: 0;
  overflow: hidden;
  border: 1px solid var(--surface-border);
  border-radius: 4px;
  background: var(--surface-card);
  color: var(--text-color);
  cursor: pointer;
}

.shot.empty {
  border: 1px dashed var(--text-color-secondary);
  background: var(--surface-hover);
}

.shot.on {
  z-index: 2;
  outline: 2px solid var(--primary-color);
}

.shot img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.shot span {
  position: absolute;
  left: 4px;
  bottom: 2px;
  padding: 0 4px;
  border-radius: 3px;
  font-size: 11px;
  font-weight: 700;
}

.shot:not(.empty) span {
  background: rgba(0, 0, 0, 0.67);
  color: #fff;
}

.flag {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  height: 4px;
}

.flag.stale {
  background: var(--warn);
}

.flag.busy {
  background: var(--surface-border);
}

.flag.busy i {
  display: block;
  height: 100%;
  background: var(--primary-color);
}

.join {
  position: absolute;
  z-index: 3;
  top: 36px;
  width: 18px;
  height: 18px;
  margin-left: -9px;
  padding: 0;
  border: 1px solid var(--surface-border);
  border-radius: 50%;
  background: var(--surface-card);
  color: var(--text-color-secondary);
  font-size: 10px;
  line-height: 15px;
  cursor: pointer;
}

.join:hover {
  border-color: var(--primary-color);
}

.join.continues {
  border-color: var(--primary-color);
  background: var(--primary-color);
  color: var(--surface-card);
}

.rule {
  position: absolute;
  right: 0;
  bottom: 0;
  left: 0;
  height: 13px;
  border-bottom: 1px solid var(--surface-border);
  cursor: ew-resize;
  touch-action: none;
}

.head {
  position: absolute;
  z-index: 4;
  top: 14px;
  bottom: 2px;
  width: 2px;
  background: var(--danger-color);
  pointer-events: none;
}

.head::before {
  content: '';
  position: absolute;
  top: 0;
  left: -4px;
  border: 5px solid transparent;
  border-top-color: var(--danger-color);
}
</style>
