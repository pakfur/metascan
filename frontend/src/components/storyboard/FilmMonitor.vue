<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { streamUrl, thumbnailUrl } from '../../api/client'
import { useFilmStore } from '../../stores/film'
import { useStoryboardStore } from '../../stores/storyboard'
import type { PlaybackShot } from '../../types/storyboard'

// Two players: one shows the clip at the playhead while the other holds the next
// one ready, so that a cut does not wait for a file to load.
const film = useFilmStore()
const store = useStoryboardStore()

const players = ref<HTMLVideoElement[]>([])
const loaded = ref<(string | null)[]>([null, null])
const active = ref(0)
const broken = ref<string | null>(null)

const mark = computed(() => film.current)
const aspect = computed(() => {
  const [w, h] = (store.tree?.aspect_ratio ?? '16:9').split(':').map(Number)
  return w > 0 && h > 0 ? w / h : 16 / 9
})
const poster = computed(() => {
  const panel = mark.value?.panel
  const take = panel?.videos.find((v) => v.id === panel.join.chosen_video_id)
  return take ? thumbnailUrl(take.file_path) : null
})
const unreadable = computed(() => {
  const m = mark.value
  if (!m) return false
  if (m.clip) return broken.value === streamUrl(m.clip.file_path)
  return film.playback?.unreadable.includes(m.panel.id) ?? false
})

function load(i: number, clip: PlaybackShot): void {
  const src = streamUrl(clip.file_path)
  if (loaded.value[i] === src) return
  loaded.value[i] = src
  players.value[i].src = src
}

// `sync`, so that the next clip starts in the same frame the last one ended.
function show(): void {
  if (players.value.length < 2) return
  const clip = mark.value?.clip
  if (!clip) {
    players.value.forEach((p) => p.pause())
    return
  }
  const at = loaded.value.indexOf(streamUrl(clip.file_path))
  const i = at >= 0 ? at : 1 - active.value
  load(i, clip)
  active.value = i
  players.value[1 - i].pause()
  const player = players.value[i]
  const time = Math.min(film.atTime, Math.max(0, clip.end_s - 0.03))
  if (Math.abs(player.currentTime - time) > 0.01) player.currentTime = time
  if (film.playing) {
    player.play().catch((e: unknown) => {
      // A pause or another clip came first; anything else stops the film.
      if (!(e instanceof DOMException && e.name === 'AbortError') && i === active.value) film.pause()
    })
  } else player.pause()
  const next = film.next?.clip
  if (next && streamUrl(next.file_path) !== loaded.value[i]) {
    const spare = players.value[1 - i]
    load(1 - i, next)
    if (spare.currentTime > 0) spare.currentTime = 0
  }
}

watch(players, show, { deep: true, flush: 'post' })
watch([() => film.jumps, () => film.playing], show, { flush: 'sync' })
watch(() => mark.value?.clip, (now, before) => {
  if (now?.video_id !== before?.video_id || now?.file_path !== before?.file_path) show()
})

let frame = 0
let last = 0
function tick(now: number): void {
  frame = requestAnimationFrame(tick)
  const passed = Math.min(0.1, (now - last) / 1000)
  last = now
  const m = mark.value
  if (!film.playing || !m) return
  if (m.clip) {
    const player = players.value[active.value]
    // A little early: what is cut off must not flash up before the next clip shows.
    if (player.currentTime >= m.clip.end_s - 0.03) film.advance()
    else if (!player.seeking) film.atTime = player.currentTime
  } else {
    film.atTime += passed
    if (film.atTime >= m.duration) film.advance()
  }
}
watch(
  () => film.playing,
  (on) => {
    cancelAnimationFrame(frame)
    if (!on) return
    last = performance.now()
    frame = requestAnimationFrame(tick)
  },
)
onBeforeUnmount(() => {
  cancelAnimationFrame(frame)
  film.playing = false
})

// Frames stop in a hidden tab; the clip still ends.
function onEnded(i: number): void {
  if (i === active.value && film.playing && mark.value?.clip) film.advance()
}
function onError(i: number): void {
  if (i !== active.value) return
  broken.value = loaded.value[i]
  if (film.playing) film.advance()
}
</script>

<template>
  <div class="monitor" :style="{ aspectRatio: aspect }" data-testid="film-monitor" @click="film.toggle()">
    <img v-if="poster" :src="poster" alt="" />
    <video
      v-for="i in 2"
      v-show="mark?.clip && !unreadable && active === i - 1"
      :key="i"
      ref="players"
      preload="auto"
      playsinline
      @ended="onEnded(i - 1)"
      @error="onError(i - 1)"
    />
    <div v-if="mark && (!poster || unreadable)" class="card">
      <b v-if="unreadable">The clip of shot {{ mark.number }} cannot be read</b>
      <b v-else>Shot {{ mark.number }}: not filmed yet</b>
      <p>{{ mark.panel.action || 'New shot' }}</p>
    </div>
    <span v-if="mark && poster" class="tag">
      Shot {{ mark.number
      }}{{ mark.panel.film.state === 'out_of_date' ? ' (out of date)' : '' }}
    </span>
    <span v-if="film.problem" class="problem">{{ film.problem }}</span>
  </div>
</template>

<style scoped>
.monitor {
  position: relative;
  flex: none;
  height: 100%;
  max-width: 68%;
  overflow: hidden;
  border-radius: 6px;
  background: #05070c;
  color: #f1f5f9;
  cursor: pointer;
}

img,
video {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: contain;
}

.card {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 8px;
  padding: 8%;
  background: #111827;
  font-size: 14px;
  line-height: 1.45;
}

.card b {
  color: #94a3b8;
  font-size: 13px;
}

.card p {
  display: -webkit-box;
  overflow: hidden;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 5;
}

.tag,
.problem {
  position: absolute;
  left: 8px;
  top: 8px;
  padding: 2px 7px;
  border-radius: 4px;
  background: rgba(0, 0, 0, 0.67);
  font-size: 11px;
}

.problem {
  top: auto;
  bottom: 8px;
}
</style>
