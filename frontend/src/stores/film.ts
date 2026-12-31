import { computed, ref, watch } from 'vue'
import { defineStore } from 'pinia'
import { fetchPlayback } from '../api/storyboard'
import { useToast } from '../composables/useToast'
import type { Panel, Playback, PlaybackShot, Scene } from '../types/storyboard'
import { errorText } from '../utils/gpuBusy'
import { useStoryboardStore } from './storyboard'

/** A shot's place on the timeline. */
export interface FilmMark {
  panel: Panel
  scene: Scene
  number: number
  start: number
  duration: number
  /** Null without a take, while its cut is being worked out, or if the file
   * cannot be read. */
  clip: PlaybackShot | null
}

const GAPS_KEY = 'metascan.storyboard.showGaps.v1'
const END_S = 0.05

/** Playing the open storyboard: where the playhead is, for the monitor and the
 * timeline. The position is a shot and a time in it, so it stays where it is when
 * shots before it change. */
export const useFilmStore = defineStore('film', () => {
  const board = useStoryboardStore()
  const playback = ref<Playback | null>(null)
  const problem = ref<string | null>(null)
  const playing = ref(false)
  const showGaps = ref(localStorage.getItem(GAPS_KEY) === '1')
  const atPanel = ref<number | null>(null)
  const atTime = ref(0)
  /** Counts jumps of the playhead, as opposed to the film playing on. */
  const jumps = ref(0)

  watch(showGaps, (on) => localStorage.setItem(GAPS_KEY, on ? '1' : '0'))

  // The server cuts the film; ask again when a chosen take, or the order, changes.
  const cut = computed(() => {
    const takes = (board.tree?.scenes ?? [])
      .flatMap((s) => s.panels)
      .flatMap((p) => p.videos.find((v) => v.id === p.join.chosen_video_id) ?? [])
    return JSON.stringify([board.tree?.id, takes.map((v) => [v.id, v.file_path])])
  })
  watch(
    cut,
    async (asked) => {
      const id = board.tree?.id
      problem.value = null
      if (id === undefined || !board.tree?.scenes.some((s) => s.panels.some((p) => p.videos.length)))
        return
      try {
        const got = await fetchPlayback(id)
        if (asked === cut.value) playback.value = got
      } catch (e) {
        if (asked === cut.value) problem.value = errorText(e)
      }
    },
    { immediate: true },
  )

  const marks = computed<FilmMark[]>(() => {
    const clips = new Map(playback.value?.shots.map((s) => [s.video_id, s]))
    let start = 0
    let number = 0
    return (board.tree?.scenes ?? []).flatMap((scene) =>
      scene.panels.map((panel) => {
        const clip = clips.get(panel.join.chosen_video_id ?? -1) ?? null
        const written = panel.beats.reduce((n, b) => n + b.duration_s, 0) || panel.duration_s
        const duration = clip?.duration_s ?? Math.max(1, written)
        const mark = { panel, scene, number: ++number, start, duration, clip }
        start += duration
        return mark
      }),
    )
  })
  const total = computed(() => marks.value.reduce((n, m) => n + m.duration, 0))
  const current = computed<FilmMark | null>(
    () =>
      marks.value.find((m) => m.panel.id === atPanel.value) ??
      marks.value.find((m) => m.panel.id === board.selectedPanelId) ??
      marks.value[0] ??
      null,
  )
  const at = computed(() =>
    current.value ? current.value.start + Math.min(atTime.value, current.value.duration) : 0,
  )

  const plays = (mark: FilmMark) => mark.clip !== null || showGaps.value

  /** The next shot that plays. */
  const next = computed(() => {
    const i = marks.value.findIndex((m) => m === current.value)
    return marks.value.slice(i + 1).find(plays) ?? null
  })

  function jump(panelId: number | null, time = 0): void {
    atPanel.value = panelId
    atTime.value = time
    jumps.value += 1
  }

  // Whoever changes the selection moves the playhead to that shot.
  watch(
    () => board.selectedPanelId,
    (id) => {
      if (id === atPanel.value) return
      playing.value = false
      jump(id)
    },
    { immediate: true },
  )

  function followPlayhead(): void {
    if (current.value) board.selectPanel(current.value.panel.id)
  }

  function pause(): void {
    playing.value = false
    followPlayhead()
  }

  function play(): void {
    const playable = marks.value.filter(plays)
    const last = playable[playable.length - 1]
    if (!last) {
      useToast().show('No clip has been filmed yet.', 'info')
      return
    }
    const here = current.value
    if (!here || at.value >= last.start + last.duration - END_S) jump(playable[0].panel.id)
    else if (!plays(here)) jump((next.value ?? playable[0]).panel.id)
    playing.value = true
  }

  function toggle(): void {
    if (playing.value) pause()
    else play()
  }

  /** The shot at the playhead is over. */
  function advance(): void {
    if (next.value) jump(next.value.panel.id)
    else pause()
  }

  /** Select a shot and go to its start. */
  function pick(panelId: number): void {
    playing.value = false
    jump(panelId)
    board.selectPanel(panelId)
  }

  function step(by: 1 | -1): void {
    const i = marks.value.findIndex((m) => m === current.value)
    const mark = marks.value[i + by]
    if (mark) pick(mark.panel.id)
  }

  /** Move the playhead, in seconds from the start of the film. The selection
   * follows once `followPlayhead` is called. */
  function seek(seconds: number): void {
    playing.value = false
    const mark =
      marks.value.find((m) => seconds < m.start + m.duration) ?? marks.value[marks.value.length - 1]
    if (mark) jump(mark.panel.id, Math.max(0, Math.min(seconds - mark.start, mark.duration)))
  }

  return {
    playback,
    problem,
    playing,
    showGaps,
    atTime,
    jumps,
    marks,
    total,
    current,
    at,
    next,
    followPlayhead,
    play,
    pause,
    toggle,
    advance,
    pick,
    step,
    seek,
  }
})
