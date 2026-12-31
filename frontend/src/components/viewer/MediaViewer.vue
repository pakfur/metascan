<script setup lang="ts">
import { ref, computed, watch, nextTick, onMounted, onUnmounted } from 'vue'
import { useRouter, type RouteLocationRaw } from 'vue-router'
import Galleria from 'primevue/galleria'
import type { Media } from '../../types/media'
import { useMediaStore } from '../../stores/media'
import { useRegisterViewer } from '../../composables/useViewerPresence'
import { updateMedia, deleteMedia } from '../../api/media'
import { thumbnailUrl } from '../../api/client'
import { fileName } from '../../utils/path'
import ImageViewer from './ImageViewer.vue'
import VideoPlayer from './VideoPlayer.vue'
import OpenInStoryboard from '../layout/OpenInStoryboard.vue'
import LazyThumb from './LazyThumb.vue'
import RatingRail from './RatingRail.vue'
import CategoryPicker from './CategoryPicker.vue'
import { useCategoriesStore } from '../../stores/categories'
import { useTasteStore } from '../../stores/taste'
import { useToast } from '../../composables/useToast'
import { ApiError } from '../../api/client'
import { fetchJudgment, markSeen, setFavorite, setGrade, setReason } from '../../api/judgments'
import { addItems, removeItems } from '../../api/categories'
import { REASONS, SEEN_DWELL_MS } from '../../types/judgments'
import type { CategoryRef, Grade, JudgmentState } from '../../types/judgments'

// allowDestructive defaults to true so every existing (desktop library)
// mount stays byte-identical. The storyboard candidate picker
// (ShotHeader.vue) passes false: its mediaList is synthesized from
// BeatImage rows (stubbed is_favorite, no real Media row for
// mediaStore.selectMedia to resolve), so real-file delete, the favorite
// toggle, and the library-metadata-panel selectMedia leak all need to be
// off there.
//
// allowRating turns the taste-rating surface (the rail, F / P / X, 1–6, C,
// R, the header star and seen tracking) on for a non-destructive mount.
// Rating is enabled when allowRating OR allowDestructive is true -- i.e. it
// effectively defaults to allowDestructive (Vue casts an absent boolean
// prop to false, so a true "undefined = inherit" default isn't
// expressible), and every existing mount is unchanged. The T2I and I2V
// result viewers pass allowDestructive=false (no delete / library side
// effects) but allowRating=true: their items are real library files
// (the strip lists only rows JOINed to a live media row), and reviewing
// new generations is exactly where ratings matter most.
//
// favoriteMirror lets a mount whose mediaList is a local copy (T2I/I2V
// keep their own is_favorite) follow every ★ the server returns, so
// the dialog's tile star stays correct. It is a plain callback prop, not
// an emit, because responses can land after the viewer has closed.
const props = withDefaults(
  defineProps<{
    // Read once, when the viewer opens (see `baseList`): later changes to
    // the parent's list never reach an open viewer.
    mediaList: Media[]
    initialIndex: number
    allowDestructive?: boolean
    allowRating?: boolean
    favoriteMirror?: (filePath: string, isFavorite: boolean) => void
    // Every judgment state the server returns (a T2I mount follows the
    // grade too: it un-blinds scorecard tiles).
    judgmentMirror?: (filePath: string, state: JudgmentState) => void
  }>(),
  { allowDestructive: true, allowRating: false, favoriteMirror: undefined, judgmentMirror: undefined },
)

const ratingEnabled = computed(() => props.allowRating || props.allowDestructive)

const emit = defineEmits<{
  close: []
}>()

// The optional `details` slot (the T2I viewer's Details panel) renders left
// of the image for the item on show. It folds to a strip, by its button or
// I, so the image gets the room back; open or folded is remembered per
// browser. A mount without the slot gets neither the panel nor the key.
// `blind` is this viewer's own word that the item is a scorecard image with
// no grade: the judgments it got back, in order, so it can be newer than a
// parent's copy of the item (a reply fetched before a grade change can land
// after it).
const slots = defineSlots<{
  details?: (props: { media: Media; blind: boolean }) => unknown
}>()
const DETAILS_OPEN_KEY = 'metascan.viewer.details.v1'
const detailsOpen = ref(readDetailsOpen())

function readDetailsOpen(): boolean {
  try {
    return localStorage.getItem(DETAILS_OPEN_KEY) !== 'closed'
  } catch {
    return true
  }
}

function toggleDetails(): void {
  if (!slots.details) return
  detailsOpen.value = !detailsOpen.value
  try {
    localStorage.setItem(DETAILS_OPEN_KEY, detailsOpen.value ? 'open' : 'closed')
  } catch {
    // Not remembered; the panel still toggles.
  }
}

const router = useRouter()

// Close first: the library then brings this item into view, and that is the
// place it comes back to.
async function leaveFor(to: RouteLocationRaw): Promise<void> {
  emit('close')
  await nextTick()
  void router.push(to)
}

const mediaStore = useMediaStore()
// The writer training window steps aside while a viewer is open.
useRegisterViewer()
const currentIndex = ref(props.initialIndex)
const videoPlayerRef = ref<InstanceType<typeof VideoPlayer> | null>(null)
const showHelp = ref(false)
const undoData = ref<{ media: Media; index: number } | null>(null)

// Review mode (R, rating only): navigation walks the scorer's ungraded
// images, least certain (score nearest 0.5) first, instead of mediaList.
// The state is this viewer's own; closing the viewer simply drops it.
// `returnPath` / `returnIndex` remember where the original list was so
// leaving review puts the owner back on the item they were rating.
interface ReviewState {
  list: Media[]
  returnPath: string | null
  returnIndex: number
}
const review = ref<ReviewState | null>(null)
let reviewLoading = false

// What the viewer navigates outside review: a copy of mediaList taken when
// it opens. The viewer picks its item by index, and the parent's list moves
// under an open viewer -- the library reloads on every new T2I image
// (App.vue) and on F5, a ★ or grade takes the image out of a filtered
// folder, a rescore reorders the Taste sort -- so F / P / X would land on an
// image the owner never looked at. The items are the parent's own objects
// (the library's until a reload replaces them), and `receive` keeps their ★
// and grade current either way; a delete drops the item from the copy.
const baseList = ref<Media[]>([...props.mediaList])
// path -> the copy's item, for `receive`.
const ownItems = new Map<string, Media>()
for (const m of baseList.value) ownItems.set(m.file_path, m)

// The list the viewer is navigating right now.
const activeList = computed<Media[]>(() => review.value?.list ?? baseList.value)

const current = computed(() => activeList.value[currentIndex.value] ?? null)

const positionLabel = computed(() => {
  const pos = `${currentIndex.value + 1} / ${activeList.value.length}`
  return review.value ? `Review · ${pos}` : pos
})

watch(current, (media) => {
  if (media && props.allowDestructive) mediaStore.selectMedia(media)
})

// Navigation
function navigate(direction: number) {
  const newIdx = currentIndex.value + direction
  if (newIdx >= 0 && newIdx < activeList.value.length) {
    currentIndex.value = newIdx
    undoData.value = null
  } else if (review.value && newIdx >= activeList.value.length) {
    // Stepping past the last review item ends review.
    exitReview()
  }
}

function goNext() { navigate(1) }
function goPrev() { navigate(-1) }

// ---------------------------------------------------------------------
// Taste rating (only when ratingEnabled). The viewer owns every
// judgment request; RatingRail just displays `judgment`.
//
// Ordering: every request for one item (the initial GET, seen, ★, grades,
// reasons, category toggles) runs on that item's promise chain, so the
// server sees them in key-press order and responses come back in that
// order. Each op reads the state the previous op returned (`lastKnown`),
// which is what makes a fast `P` then `2` work before the first response
// has painted. Every response is tagged with the path it was for and only
// paints the rail when that path is still the current item.
// ---------------------------------------------------------------------
const categoriesStore = useCategoriesStore()
const toast = useToast()
const judgment = ref<JudgmentState | null>(null)
const hint = ref<string | null>(null)
const pickerOpen = ref(false)
const currentPath = computed(() => current.value?.file_path ?? null)

const lastKnown = new Map<string, JudgmentState>()
const chains = new Map<string, Promise<void>>()
let seenTimer: ReturnType<typeof setTimeout> | null = null
let hintTimer: ReturnType<typeof setTimeout> | null = null
// Video seen fires once per visit; reset on every item change.
let seenSentForVisit = false
let unmounted = false

type JudgmentOp = (state: JudgmentState | null) => Promise<JudgmentState | null>

function enqueue(path: string, op: JudgmentOp): void {
  const prev = chains.get(path) ?? Promise.resolve()
  const next = prev.then(async () => {
    try {
      const state = await op(lastKnown.get(path) ?? null)
      if (state) receive(path, state)
    } catch (e) {
      onJudgmentError(path, e)
    }
  })
  chains.set(path, next)
  void next.then(() => {
    if (chains.get(path) === next) chains.delete(path)
  })
}

function receive(path: string, incoming: JudgmentState): void {
  // Only GET carries `batch`; a PATCH / seen response omits the key, so
  // keep the position already known instead of wiping it.
  const prev = lastKnown.get(path)
  let state =
    incoming.batch === undefined && prev?.batch !== undefined
      ? { ...incoming, batch: prev.batch }
      : incoming
  // `scorecard` too is GET-only.
  if (state.scorecard === undefined && prev?.scorecard !== undefined) {
    state = { ...state, scorecard: prev.scorecard }
  }
  lastKnown.set(path, state)
  refreshBlindDetails(path, state)
  // The server's ★ and grade are the truth whether or not this item is
  // still on screen, so the grid follows at once, even for a stale
  // response. The viewer navigates its own copy, so a change of membership
  // in a filtered folder never moves the image under it.
  mediaStore.applyFavoriteFlag(path, state.favorite)
  mediaStore.applyGrade(path, state.grade)
  mirrorOntoOwnItems(path, state)
  props.favoriteMirror?.(path, state.favorite)
  props.judgmentMirror?.(path, state)
  if (!unmounted && path === currentPath.value) judgment.value = state
}

// The viewer's own items for `path` (the opening copy, the review list)
// follow the server's ★ and grade: the header star and the rail read them
// until an item's judgment arrives. Usually the same objects the stores
// just updated; not after a library reload replaced them, nor for a T2I /
// I2V copy.
function mirrorOntoOwnItems(path: string, state: JudgmentState): void {
  for (const m of [ownItems.get(path), review.value?.list.find((x) => x.file_path === path)]) {
    if (!m) continue
    if (m.is_favorite !== state.favorite) m.is_favorite = state.favorite
    if ((m.grade ?? null) !== state.grade) m.grade = state.grade
  }
}

// A scorecard image is judged blind: no writer, prompt or variant until it
// has a grade (✓ or ✗). Mirrors the server's rule: ★ never reveals it, or
// the writer would show before the grade.
function isBlind(state: JudgmentState | null): boolean {
  return !!state?.scorecard && !state.grade
}
const scorecardBlind = computed(() => isBlind(judgment.value))

// The library details panel shows the record as fetched: once a grade
// lifts the blind, fetch it again so the prompt shows; once clearing the
// grade puts the image back to blind, fetch it again so the prompt hides.
function refreshBlindDetails(path: string, state: JudgmentState): void {
  if (!props.allowDestructive || unmounted) return
  const selected = mediaStore.selectedMedia
  if (!selected || selected.file_path !== path) return
  const blindNow = isBlind(state)
  const revealed = !!selected.scorecard_blind && !blindNow
  // `scorecard_id` is set only on a fetched detail of a scorecard image.
  const reblinded = !!selected.scorecard_id && !selected.scorecard_blind && blindNow
  if (!revealed && !reblinded) return
  const media = current.value
  if (media && media.file_path === path) void mediaStore.selectMedia(media)
}

function showHint(path: string, message: string): void {
  if (unmounted || path !== currentPath.value) return
  hint.value = message
  if (hintTimer) clearTimeout(hintTimer)
  hintTimer = setTimeout(() => {
    hint.value = null
    hintTimer = null
  }, 1500)
}

function clearHint(): void {
  if (hintTimer) clearTimeout(hintTimer)
  hintTimer = null
  hint.value = null
}

function errorCode(e: unknown): string | null {
  if (e instanceof ApiError && e.detail && typeof e.detail === 'object') {
    const code = (e.detail as { code?: unknown }).code
    if (typeof code === 'string') return code
  }
  return null
}

function onJudgmentError(path: string, e: unknown): void {
  const code = errorCode(e)
  if (code === 'no_grade') {
    showHint(path, 'Press P or X first')
    return
  }
  if (e instanceof ApiError && e.status === 404 && code === null) {
    // Not a library item (GET/seen on unknown media): nothing to rate.
    return
  }
  console.error('Judgment request failed', e)
  let message = 'Save failed — see console'
  if (code === 'duplicate_name') message = 'A category with that name exists'
  else if (code === 'invalid_name') message = 'Category names are 1–40 characters'
  if (!unmounted && path === currentPath.value) {
    showHint(path, message)
    return
  }
  // The usual rhythm is F then → at once, so a failed write almost always
  // lands after the item has left the screen (or the viewer has closed).
  // The rail can't show it any more; a toast makes sure a lost rating is
  // never silent.
  toast.show(`Rating for ${fileName(path)} failed to save`, 'warn', 5000)
}

watch(
  currentPath,
  (path) => {
    if (seenTimer) clearTimeout(seenTimer)
    seenTimer = null
    seenSentForVisit = false
    clearHint()
    judgment.value = path ? (lastKnown.get(path) ?? null) : null
    // Forget settled items so a long rating session doesn't accumulate.
    for (const key of lastKnown.keys()) {
      if (key !== path && !chains.has(key)) lastKnown.delete(key)
    }
    if (!ratingEnabled.value || !path) return
    enqueue(path, () => fetchJudgment(path))
    // Review mode records only explicit keys (F / P / X / 1–6 / C), so it
    // runs no seen dwell, as before. Seen trains nothing either way: it is
    // the rail's "● seen" chip, never a label.
    if (!current.value?.is_video && !review.value) {
      seenTimer = setTimeout(() => {
        seenTimer = null
        if (path !== currentPath.value || review.value) return
        seenSentForVisit = true
        // The score on screen when the dwell completed.
        const scoreShown = shownScore()
        enqueue(path, () => markSeen(path, scoreShown))
      }, SEEN_DWELL_MS)
    }
  },
  { immediate: true },
)

function onVideoPlay(path: string): void {
  if (!ratingEnabled.value || path !== currentPath.value || seenSentForVisit) return
  if (review.value) return // review mode: explicit ratings only
  seenSentForVisit = true
  enqueue(path, () => markSeen(path))
}

// The taste score the rail shows for the current item: images only, and
// only while the rail is mounted.
const tasteStore = useTasteStore()
const railScore = computed<number | null>(() => {
  const media = current.value
  if (!ratingEnabled.value || !media || media.is_video) return null
  return tasteStore.scoreOf(media.file_path)
})

// Captured when the key is pressed, not when the request goes out: a write
// queued behind earlier ops must still report what the owner was looking
// at. Sent as the two-decimal value the rail displayed.
function shownScore(): number | undefined {
  const score = railScore.value
  return score === null ? undefined : Number(score.toFixed(2))
}

function gradeOpts(): { stickyCategoryId?: number } {
  const id = categoriesStore.stickyId
  return id === null ? {} : { stickyCategoryId: id }
}

// Every toggle reads the state the previous op on this item left behind,
// so X X X (or P X P, or F F F) ends right even when typed faster than the
// server answers.

// P (✓) / X (✗) and the rail's buttons: the key of the grade already set
// clears it; the other key switches it (the server clears the reasons, which
// described the old grade). The sticky category rides a grade, never a
// clear.
function toggleGrade(target: Grade): void {
  const media = current.value
  if (!ratingEnabled.value || !media) return
  const path = media.file_path
  const opts = gradeOpts()
  const scoreShown = shownScore()
  enqueue(path, (state) => {
    const isTarget = state?.grade === target
    return setGrade(path, isTarget ? null : target, {
      ...(isTarget ? {} : opts),
      ...(scoreShown === undefined ? {} : { scoreShown }),
    })
  })
}

// F, the header star and the rail's ★: ★ only -- never the grade, its
// reasons or the scorecard, and no score is sent (★ is not a rating).
function toggleFavorite(): void {
  const media = current.value
  if (!ratingEnabled.value || !media) return
  const path = media.file_path
  enqueue(path, (state) => setFavorite(path, !(state ? state.favorite : media.is_favorite)))
}

// The header star follows the server's answer for the current item when
// there is one: a T2I/I2V mediaList is a local copy whose is_favorite
// never changes under the viewer.
const starOn = computed(() => judgment.value?.favorite ?? current.value?.is_favorite ?? false)

function toggleReason(index: number): void {
  const reason = REASONS[index]
  if (!ratingEnabled.value || !currentPath.value || !reason) return
  const path = currentPath.value
  const scoreShown = shownScore()
  enqueue(path, async (state) => {
    if (!state?.grade) {
      showHint(path, 'Press P or X first')
      return null
    }
    return setReason(path, reason, !state.reasons.includes(reason), scoreShown)
  })
}

// Review mode
async function toggleReview(): Promise<void> {
  if (!ratingEnabled.value) return
  if (review.value) {
    exitReview()
    return
  }
  if (reviewLoading) return
  const startPath = currentPath.value
  reviewLoading = true
  let paths: string[]
  try {
    paths = await tasteStore.reviewQueue()
  } catch (e) {
    console.error('Failed to load review queue', e)
    if (startPath) showHint(startPath, 'Review queue failed — see console')
    return
  } finally {
    reviewLoading = false
  }
  // The owner may have moved on (or closed the viewer) while it loaded.
  if (unmounted || review.value || currentPath.value !== startPath) return
  const byPath = new Map(mediaStore.allMedia.map((m) => [m.file_path, m]))
  const list = paths
    .map((p) => byPath.get(p))
    .filter((m): m is Media => m !== undefined)
  if (!list.length) {
    if (startPath) showHint(startPath, 'Nothing to review — grade more or retrain')
    return
  }
  review.value = { list, returnPath: startPath, returnIndex: currentIndex.value }
  currentIndex.value = 0
  undoData.value = null
}

function exitReview(): void {
  const state = review.value
  if (!state) return
  review.value = null
  undoData.value = null
  const list = baseList.value
  const found = state.returnPath
    ? list.findIndex((m) => m.file_path === state.returnPath)
    : -1
  // The original item may have gone (deleted, list reloaded): fall back to
  // the nearest index.
  currentIndex.value =
    found >= 0 ? found : Math.max(0, Math.min(state.returnIndex, list.length - 1))
}

// Category picker
const assignedIds = computed(() => judgment.value?.categories.map((c) => c.id) ?? [])

const stickyCategory = computed<CategoryRef | null>(() => {
  const id = categoriesStore.stickyId
  if (id === null) return null
  return categoriesStore.categories.find((c) => c.id === id) ?? null
})

// Chip names follow renames made in the picker or another tab without a
// refetch of the judgment.
const railJudgment = computed<JudgmentState | null>(() => {
  const j = judgment.value
  if (!j || !categoriesStore.categories.length) return j
  const names = new Map(categoriesStore.categories.map((c) => [c.id, c.name]))
  return {
    ...j,
    categories: j.categories.map((c) => ({ id: c.id, name: names.get(c.id) ?? c.name })),
  }
})

function openPicker(): void {
  if (!ratingEnabled.value || !current.value) return
  pickerOpen.value = true
  categoriesStore.load().catch((e) => console.error('Failed to load categories', e))
}

function closePicker(): void {
  pickerOpen.value = false
}

function toggleCategory(id: number): void {
  const path = currentPath.value
  if (!path) return
  enqueue(path, async (state) => {
    const on = state?.categories.some((c) => c.id === id) ?? false
    if (on) await removeItems(id, [path])
    else await addItems(id, [path], 'viewer')
    return fetchJudgment(path)
  })
}

async function createAndAddCategory(name: string): Promise<void> {
  const path = currentPath.value
  if (!path) return
  try {
    const created = await categoriesStore.create(name)
    enqueue(path, async () => {
      await addItems(created.id, [path], 'viewer')
      return fetchJudgment(path)
    })
  } catch (e) {
    onJudgmentError(path, e)
  }
}

function toggleSticky(id: number): void {
  categoriesStore.setSticky(categoriesStore.stickyId === id ? null : id)
}

async function renameCategory(id: number, name: string): Promise<void> {
  try {
    await categoriesStore.rename(id, name)
  } catch (e) {
    if (currentPath.value) onJudgmentError(currentPath.value, e)
  }
}

async function deleteCategory(id: number): Promise<void> {
  const path = currentPath.value
  try {
    await categoriesStore.remove(id)
    if (path) enqueue(path, () => fetchJudgment(path))
  } catch (e) {
    if (path) onJudgmentError(path, e)
  }
}

// Delete with undo
async function deleteCurrent() {
  if (!props.allowDestructive || !current.value) return
  const confirmed = window.confirm(
    `Delete "${current.value.file_name ?? fileName(current.value.file_path)}"?`,
  )
  if (!confirmed) return

  const deletedMedia = current.value
  const deletedIndex = currentIndex.value

  await mediaStore.removeMedia(deletedMedia)

  undoData.value = { media: deletedMedia, index: deletedIndex }

  // Both lists the viewer navigates are its own copies (the opening one and
  // the review list), so the file is dropped from each here.
  const path = deletedMedia.file_path
  const kept = (m: Media) => m.file_path !== path
  baseList.value = baseList.value.filter(kept)
  ownItems.delete(path)
  if (review.value) {
    const list = review.value.list.filter(kept)
    if (list.length) review.value = { ...review.value, list }
    else exitReview()
  }

  // Navigate after delete
  if (activeList.value.length === 0) {
    emit('close')
    return
  }
  if (currentIndex.value >= activeList.value.length) {
    currentIndex.value = activeList.value.length - 1
  }
}

// Speed change persistence
async function onSpeedChange(speed: number) {
  if (!current.value) return
  await updateMedia(current.value.file_path, { playback_speed: speed })
}

// Keyboard shortcuts
function onKeyDown(e: KeyboardEvent) {
  // Don't handle if typing in input
  const tag = (e.target as HTMLElement)?.tagName
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return

  // The picker owns the keyboard while open. Its input normally has focus
  // (and is skipped above); if focus wandered off, Esc still closes it and
  // nothing else reaches the viewer.
  if (pickerOpen.value) {
    if (e.key === 'Escape') closePicker()
    return
  }

  // Rating keys: only with the rail mounted, never with a modifier held.
  if (ratingEnabled.value && !e.ctrlKey && !e.metaKey && !e.altKey) {
    // A held F / P / X / 1–6 / C / R must not toggle over and over
    // (auto-repeat); held arrows and volume keys still repeat below.
    if (e.repeat && /^[fFpPxXcCrR1-6]$/.test(e.key)) return
    if (e.key >= '1' && e.key <= '6' && e.key.length === 1) {
      toggleReason(Number(e.key) - 1)
      return
    }
    switch (e.key) {
      case 'f':
      case 'F':
        toggleFavorite()
        return
      case 'p':
      case 'P':
        toggleGrade('pass')
        return
      case 'x':
      case 'X':
        toggleGrade('fail')
        return
      case 'c':
      case 'C':
        // Keep the "c" from landing in the picker input focused next.
        e.preventDefault()
        openPicker()
        return
      case 'r':
      case 'R':
        void toggleReview()
        return
    }
  }

  switch (e.key) {
    case 'Escape':
      emit('close')
      break
    case 'ArrowLeft':
      goPrev()
      break
    case 'ArrowRight':
      goNext()
      break
    case ' ':
      e.preventDefault()
      if (current.value?.is_video) {
        videoPlayerRef.value?.togglePlay()
      }
      break
    case ',':
      videoPlayerRef.value?.stepFrame(-1)
      break
    case '.':
      videoPlayerRef.value?.stepFrame(1)
      break
    case 'm':
    case 'M':
      videoPlayerRef.value?.toggleMute()
      break
    case 'ArrowUp':
      e.preventDefault()
      videoPlayerRef.value?.adjustVolume(0.05)
      break
    case 'ArrowDown':
      e.preventDefault()
      videoPlayerRef.value?.adjustVolume(-0.05)
      break
    case 'h':
    case 'H':
    case '?':
      showHelp.value = !showHelp.value
      break
    case 'i':
    case 'I':
      // Not with a modifier (Cmd+I and the like are the browser's), and a
      // held key does not flap the panel.
      if (!e.ctrlKey && !e.metaKey && !e.altKey && !e.repeat) toggleDetails()
      break
    case 'd':
      if ((e.ctrlKey || e.metaKey) && props.allowDestructive) {
        e.preventDefault()
        deleteCurrent()
      }
      break
  }
}

onMounted(() => {
  window.addEventListener('keydown', onKeyDown)
  if (ratingEnabled.value) {
    categoriesStore.load().catch((e) => console.error('Failed to load categories', e))
  }
})
onUnmounted(() => {
  unmounted = true
  window.removeEventListener('keydown', onKeyDown)
  if (seenTimer) clearTimeout(seenTimer)
  if (hintTimer) clearTimeout(hintTimer)
})

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}
</script>

<template>
  <div class="media-viewer-overlay" @click.self="emit('close')">
    <div class="viewer-container">
      <!-- Header -->
      <div class="viewer-header">
        <div class="header-left">
          <!-- mousedown.prevent + tabindex -1: a click must not leave focus
               on the star (the next Enter would toggle ★ again); F is the
               keyboard path. -->
          <button
            v-if="ratingEnabled"
            class="fav-btn"
            :class="{ active: starOn }"
            tabindex="-1"
            @mousedown.prevent
            @click="toggleFavorite"
            :title="starOn ? 'Remove ★ favorite (F)' : 'Add ★ favorite (F)'"
          >
            {{ starOn ? '★' : '☆' }}
          </button>
          <span class="position-label">{{ positionLabel }}</span>
          <span v-if="scorecardBlind" class="blind-chip" data-testid="scorecard-blind">
            Scorecard image — judge to reveal (P or X)
          </span>
          <span v-if="undoData" class="undo-link" @click="undoData = null">
            File deleted.
          </span>
        </div>

        <div class="header-right">
          <OpenInStoryboard compact :media="current" @open="leaveFor" />
          <button class="icon-btn" @click="showHelp = !showHelp" title="Shortcuts (H)">?</button>
          <button
            v-if="allowDestructive"
            class="icon-btn delete-btn"
            @click="deleteCurrent"
            title="Delete (Ctrl+D)"
          >
            🗑
          </button>
          <button class="icon-btn close-btn" @click="emit('close')" title="Close (Esc)">✕</button>
        </div>
      </div>

      <!-- Main display area -->
      <div class="viewer-body">
        <!-- The Details panel; folded, the whole strip is its button.
             mousedown.prevent + tabindex -1 as on the star: I is the
             keyboard path. -->
        <aside
          v-if="$slots.details"
          class="details-panel"
          :class="{ folded: !detailsOpen }"
          data-testid="viewer-details"
        >
          <button
            class="details-toggle"
            tabindex="-1"
            :aria-expanded="detailsOpen"
            :title="detailsOpen ? 'Hide details (I)' : 'Show details (I)'"
            @mousedown.prevent
            @click="toggleDetails"
          >
            <span class="details-title">Details</span>
            <span class="details-chevron" aria-hidden="true">{{ detailsOpen ? '‹' : '›' }}</span>
          </button>
          <!-- Keyed by the item, so each one starts scrolled to the top. -->
          <div v-if="detailsOpen && current" :key="current.file_path" class="details-content">
            <slot name="details" :media="current" :blind="scorecardBlind" />
          </div>
        </aside>
        <!-- Wrapper div carries the scoped class because Galleria has
             inheritAttrs: false and drops class/style from its root. -->
        <div class="media-galleria">
          <Galleria
            v-model:activeIndex="currentIndex"
            :value="activeList"
            :show-item-navigators="true"
            :show-thumbnails="true"
            :num-visible="7"
          >
            <template #item="{ item }">
              <div class="galleria-item">
                <VideoPlayer
                  v-if="(item as Media).is_video"
                  ref="videoPlayerRef"
                  :file-path="(item as Media).file_path"
                  :playback-speed="(item as Media).playback_speed"
                  @speed-change="onSpeedChange"
                  @play="onVideoPlay((item as Media).file_path)"
                />
                <ImageViewer
                  v-else
                  :file-path="(item as Media).file_path"
                />
              </div>
            </template>
            <template #thumbnail="{ item }">
              <LazyThumb
                :src="thumbnailUrl((item as Media).file_path)"
                :alt="(item as Media).file_name ?? fileName((item as Media).file_path)"
              />
            </template>
          </Galleria>
        </div>
        <RatingRail
          v-if="ratingEnabled"
          :judgment="railJudgment"
          :fallback-favorite="current?.is_favorite ?? false"
          :fallback-grade="current?.grade ?? null"
          :hint="hint"
          :sticky="stickyCategory"
          :score="railScore"
          @favorite="toggleFavorite"
          @grade="toggleGrade"
        >
          <CategoryPicker
            v-if="pickerOpen"
            :assigned="assignedIds"
            @toggle="toggleCategory"
            @create="createAndAddCategory"
            @sticky="toggleSticky"
            @rename="renameCategory"
            @delete="deleteCategory"
            @close="closePicker"
          />
        </RatingRail>
      </div>

      <!-- Info bar -->
      <div v-if="current" class="viewer-info">
        <span>{{ current.file_name ?? fileName(current.file_path) }}</span>
        <span>{{ current.width }} x {{ current.height }}</span>
        <span>{{ formatSize(current.file_size) }}</span>
        <span v-if="current.frame_rate">{{ current.frame_rate.toFixed(1) }} fps</span>
      </div>

      <!-- Help overlay -->
      <div v-if="showHelp" class="help-overlay" @click="showHelp = false">
        <div class="help-card" @click.stop>
          <h3>Keyboard Shortcuts</h3>
          <table>
            <tbody>
              <tr><td>Esc</td><td>Close viewer</td></tr>
              <tr><td>← →</td><td>Previous / Next</td></tr>
              <tr><td>Space</td><td>Play / Pause (video)</td></tr>
              <tr v-if="ratingEnabled"><td>F</td><td>Toggle ★ Favorite</td></tr>
              <tr v-if="ratingEnabled"><td>P</td><td>Toggle ✓ Pass</td></tr>
              <tr v-if="ratingEnabled"><td>X</td><td>Toggle ✗ Fail</td></tr>
              <tr v-if="ratingEnabled">
                <td>1–6</td>
                <td>
                  Toggle reason (realism, composition, emotion, light, concept, motion)
                  — press P or X first
                </td>
              </tr>
              <tr v-if="ratingEnabled"><td>C</td><td>Categories (Shift+Enter: sticky)</td></tr>
              <tr v-if="ratingEnabled"><td>R</td><td>Review ungraded, least certain first</td></tr>
              <tr v-if="$slots.details"><td>I</td><td>Show / hide details</td></tr>
              <tr v-if="allowDestructive"><td>Ctrl+D</td><td>Delete file</td></tr>
              <tr><td>, .</td><td>Prev / Next frame (video)</td></tr>
              <tr><td>M</td><td>Mute / Unmute (video)</td></tr>
              <tr><td>↑ ↓</td><td>Volume up / down (video)</td></tr>
              <tr><td>H / ?</td><td>Toggle this help</td></tr>
              <tr><td>Dbl-click</td><td>Reset zoom (image)</td></tr>
            </tbody>
          </table>
          <button class="close-help" @click="showHelp = false">Close</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.media-viewer-overlay {
  position: fixed;
  inset: 0;
  z-index: 1000;
  background: rgba(0, 0, 0, 0.92);
  display: flex;
  align-items: stretch;
  justify-content: stretch;
}

.viewer-container {
  display: flex;
  flex-direction: column;
  width: 100%;
  height: 100%;
}

/* Header */
.viewer-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 16px;
  background: rgba(0, 0, 0, 0.6);
  flex-shrink: 0;
}

.header-left,
.header-right {
  display: flex;
  align-items: center;
  gap: 12px;
}

.fav-btn {
  background: none;
  border: none;
  font-size: 22px;
  cursor: pointer;
  color: #999;
  line-height: 1;
}

.fav-btn.active {
  color: #fbbf24;
}

.blind-chip {
  padding: 1px 8px;
  border-radius: 10px;
  background: rgba(201, 162, 39, 0.85);
  color: #111;
  font-size: 12px;
}

.position-label {
  color: #ccc;
  font-size: 14px;
  font-variant-numeric: tabular-nums;
}

.undo-link {
  color: #60a5fa;
  font-size: 13px;
  cursor: pointer;
  text-decoration: underline;
}

.icon-btn {
  background: none;
  border: none;
  color: #ccc;
  font-size: 18px;
  cursor: pointer;
  padding: 4px 8px;
  border-radius: 4px;
}

.icon-btn:hover {
  background: rgba(255, 255, 255, 0.1);
  color: #fff;
}

.delete-btn:hover {
  color: #f87171;
}

.close-btn {
  font-size: 20px;
}

/* Body */
.viewer-body {
  flex: 1;
  display: flex;
  align-items: stretch;
  min-height: 0;
}

/* Details panel (the `details` slot), left of the image */
.details-panel {
  flex: none;
  width: clamp(240px, 24vw, 360px);
  display: flex;
  flex-direction: column;
  min-height: 0;
  background: rgba(0, 0, 0, 0.78);
  border-right: 1px solid rgba(255, 255, 255, 0.08);
  color: #ddd;
  font-size: 12px;
}

.details-panel.folded {
  width: 28px;
}

.details-toggle {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 10px 8px 12px;
  background: none;
  border: none;
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
  color: #aaa;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.06em;
  text-transform: uppercase;
  cursor: pointer;
}

.details-toggle:hover {
  background: rgba(255, 255, 255, 0.06);
  color: #fff;
}

.details-chevron {
  font-size: 18px;
  line-height: 1;
}

.details-panel.folded .details-toggle {
  flex: 1;
  flex-direction: column;
  justify-content: flex-start;
  padding: 8px 0;
  border-bottom: none;
}

.details-panel.folded .details-chevron {
  order: -1;
}

.details-panel.folded .details-title {
  writing-mode: vertical-rl;
}

.details-content {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  scrollbar-gutter: stable;
  padding: 10px 6px 12px 12px;
}

.media-galleria {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: stretch;
  color: #fff;
}

.media-galleria :deep(.p-galleria) {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.media-galleria :deep(.p-galleria-content) {
  flex: 1;
  min-height: 0;
}

.media-galleria :deep(.p-galleria-items-container) {
  flex: 1;
  min-height: 0;
}

.media-galleria :deep(.p-galleria-item) {
  width: 100%;
  height: 100%;
  display: flex;
  align-items: stretch;
  justify-content: stretch;
}

.galleria-item {
  width: 100%;
  height: 100%;
  display: flex;
  align-items: stretch;
  justify-content: stretch;
}

/* Info bar */
.viewer-info {
  display: flex;
  align-items: center;
  gap: 20px;
  padding: 6px 16px;
  background: rgba(0, 0, 0, 0.6);
  color: #aaa;
  font-size: 13px;
  flex-shrink: 0;
}

.viewer-info span:first-child {
  color: #ddd;
  font-weight: 500;
}

/* Help overlay */
.help-overlay {
  position: absolute;
  inset: 0;
  background: rgba(0, 0, 0, 0.6);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 10;
}

.help-card {
  background: #1e293b;
  border-radius: 12px;
  padding: 24px 32px;
  color: #e2e8f0;
  min-width: 320px;
}

.help-card h3 {
  margin: 0 0 16px;
  font-size: 16px;
  color: #fff;
}

.help-card table {
  width: 100%;
  border-collapse: collapse;
}

.help-card td {
  padding: 4px 0;
  font-size: 13px;
}

.help-card td:first-child {
  font-family: monospace;
  color: #60a5fa;
  padding-right: 24px;
  white-space: nowrap;
}

.close-help {
  margin-top: 16px;
  padding: 6px 16px;
  background: rgba(255, 255, 255, 0.1);
  border: none;
  border-radius: 6px;
  color: #ccc;
  cursor: pointer;
  font-size: 13px;
}

.close-help:hover {
  background: rgba(255, 255, 255, 0.2);
}
</style>
