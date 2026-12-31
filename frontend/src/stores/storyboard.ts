import { defineStore } from 'pinia'
import { ref, computed, watch } from 'vue'
import type {
  Beat,
  BeatImage,
  ComposeStage,
  Panel,
  RewriteResult,
  Scene,
  ShotFilm,
  ShotTemplateSummary,
  StoryboardCard,
  StoryboardTree,
  Subject,
  JobState,
  JoinMode,
} from '../types/storyboard'
import * as api from '../api/storyboard'
import { ApiError } from '../api/client'
import { downstreamFor, type DownstreamKind } from '../utils/storyboardDeps'
import * as comfyApi from '../api/comfy'
import { onWsConnect, useWebSocket } from '../composables/useWebSocket'
import { useToast } from '../composables/useToast'
import { errorText } from '../utils/gpuBusy'

// "GPU busy: training" for a training-lock refusal (409 gpu_busy_training).
function errMessage(e: unknown): string {
  return errorText(e)
}

const LAST_SHOTS_KEY = 'metascan.storyboard.lastShots.v1'

function readLastShots(): Record<number, number> {
  try {
    return JSON.parse(localStorage.getItem(LAST_SHOTS_KEY) ?? '') ?? {}
  } catch {
    return {}
  }
}

export const useStoryboardStore = defineStore('storyboard', () => {
  // ---- state ----------------------------------------------------------
  const list = ref<StoryboardCard[]>([])
  const listLoading = ref(false)
  const listError = ref<string | null>(null)
  const tree = ref<StoryboardTree | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  // ---- downstream-dependency prompts ------------------------------------
  //
  // After an edit whose next step replaces work (utils/storyboardDeps.ts), the
  // store records a pending prompt so the owning editor can offer it. One
  // entry per (kind, target); repeated edits merge their field names. Cleared
  // by the user (dismiss) or by running the step. Everything else an edit
  // leaves out of date is a flag on the tree, worked out by the server.
  interface DownstreamPrompt {
    key: string
    kind: DownstreamKind
    panelId: number | null
    sceneId: number
    beatId?: number
    fields: string[]
  }
  const downstream = ref<DownstreamPrompt[]>([])

  function noteDownstream(
    entity: 'scene' | 'beat',
    changedFields: string[],
    target: { panelId: number | null; sceneId: number; beatId?: number },
  ): void {
    const scene = tree.value?.scenes.find((sc) => sc.id === target.sceneId)
    for (const kind of downstreamFor(entity, changedFields, !!scene?.template_id)) {
      // Nothing downstream exists yet -> nothing is stale.
      if (kind === 'shots' && !(scene && scene.panels.length > 0)) continue
      const key = `${kind}:${kind === 'shots' ? target.sceneId : target.panelId}`
      const existing = downstream.value.find((d) => d.key === key)
      if (existing) {
        for (const f of changedFields) if (!existing.fields.includes(f)) existing.fields.push(f)
      } else {
        downstream.value.push({ key, kind, ...target, fields: [...changedFields] })
      }
    }
  }

  function dismissDownstream(key: string): void {
    downstream.value = downstream.value.filter((d) => d.key !== key)
  }

  function downstreamPromptsFor(kind: DownstreamKind, id: number): DownstreamPrompt[] {
    return downstream.value.filter((d) => d.key === `${kind}:${id}`)
  }
  const selectedSceneId = ref<number | null>(null)
  const selectedPanelId = ref<number | null>(null)
  /** The scene shown in the editor instead of the selected shot. */
  const openSceneId = ref<number | null>(null)
  // job_id -> panel_id, for video-render jobs (generate-video is still
  // per-panel) and the panelJobState progress-chip overlay below.
  const jobToPanel = ref<Map<number, number>>(new Map())
  // job_id -> beat_id, for image-generation jobs (generate is now per-beat).
  const jobToBeat = ref<Map<number, number>>(new Map())
  const panelJobState = ref<
    Map<number, { state: JobState; error: string | null; value?: number; max?: number }>
  >(new Map())
  // beat_id -> progress chip, mirroring panelJobState but for image-
  // generation jobs (now beat-scoped). Fed the same way: rebuilt in
  // refreshActiveJobs() from queued/running jobs, updated live by the
  // `comfy` WS handler below.
  const beatJobState = ref<
    Map<number, { state: JobState; error: string | null; value?: number; max?: number }>
  >(new Map())
  /** Update film, from the click until its shots are handed to ComfyUI. */
  const filmUpdate = ref<{
    step: 'beats' | 'prompts' | 'filming' | null
    /** The shots this step writes. */
    writing: number[]
    shots: number[]
  } | null>(null)
  const filmExport = ref<{ done: number; total: number } | null>(null)
  /** Why a shot could not be filmed, until it is tried again. */
  const shotErrors = ref<Map<number, string>>(new Map())
  const synthesis = ref<{ running: boolean; done: number; total: number; error: string | null }>({
    running: false,
    done: 0,
    total: 0,
    error: null,
  })
  const compile = ref<{ running: boolean; done: number; total: number; error: string | null }>({
    running: false,
    done: 0,
    total: 0,
    error: null,
  })
  const story = ref<{
    running: boolean
    stage: ComposeStage | 'replan' | null
    done: number
    total: number
    error: string | null
  }>({ running: false, stage: null, done: 0, total: 0, error: null })
  // The last rewrite's outcome, until dismissed (StoryMessage).
  const rewriteResult = ref<RewriteResult | null>(null)
  // Lazily-loaded, session-cached list of shot templates (GET
  // /storyboard/templates) -- see loadTemplates().
  const templates = ref<ShotTemplateSummary[]>([])
  let templatesLoaded = false

  // ---- getters ----------------------------------------------------------
  const selectedScene = computed<Scene | null>(() => {
    if (!tree.value || selectedSceneId.value == null) return null
    return tree.value.scenes.find((s) => s.id === selectedSceneId.value) ?? null
  })

  const selectedPanel = computed<Panel | null>(() => {
    const scene = selectedScene.value
    if (!scene || selectedPanelId.value == null) return null
    return scene.panels.find((p) => p.id === selectedPanelId.value) ?? null
  })

  const openScene = computed<Scene | null>(
    () => tree.value?.scenes.find((s) => s.id === openSceneId.value) ?? null,
  )

  const subjectsById = computed<Map<number, Subject>>(() => {
    const m = new Map<number, Subject>()
    if (tree.value) {
      for (const s of tree.value.subjects) m.set(s.id, s)
    }
    return m
  })

  /** Shots are numbered through the whole storyboard, not anew in each scene. */
  const shotNumbers = computed<Map<number, number>>(() => {
    const panels = (tree.value?.scenes ?? []).flatMap((s) => s.panels)
    return new Map(panels.map((p, i) => [p.id, i + 1]))
  })

  /** One state per shot, for the list, the timeline and the takes. */
  interface ShotStatus {
    state: 'busy' | ShotFilm['state']
    text: string
    /** 0 to 1 while ComfyUI reports it. */
    progress: number | null
  }
  const shotStatus = computed<Map<number, ShotStatus>>(() => {
    const out = new Map<number, ShotStatus>()
    const waiting = new Set(tree.value?.video_waiting ?? [])
    const update = filmUpdate.value
    for (const p of (tree.value?.scenes ?? []).flatMap((s) => s.panels)) {
      const job = panelJobState.value.get(p.id)
      const busy = (text: string, progress: number | null = null) =>
        out.set(p.id, { state: 'busy', text, progress })
      if (job?.state === 'running') {
        const part = job.max ? (job.value ?? 0) / job.max : null
        busy(part === null ? 'Filming' : `Filming, ${Math.round(part * 100)}%`, part)
      } else if (job?.state === 'queued') busy('Waiting for its turn')
      else if (waiting.has(p.id))
        busy(`Waiting for shot ${(shotNumbers.value.get(p.id) ?? 1) - 1}`)
      else if (update?.shots.includes(p.id)) {
        const writes = update.writing.includes(p.id)
        if (writes && update.step === 'beats') busy('Writing its beats')
        else if (writes && update.step === 'prompts') busy('Writing its video prompt')
        else busy('Waiting for its turn')
      } else {
        const text = {
          not_filmed: 'Not filmed',
          out_of_date: 'Out of date',
          up_to_date: 'Up to date',
        }[p.film.state]
        out.set(p.id, { state: p.film.state, text, progress: null })
      }
    }
    return out
  })

  function panelById(id: number): Panel | null {
    if (!tree.value) return null
    for (const scene of tree.value.scenes) {
      const found = scene.panels.find((p) => p.id === id)
      if (found) return found
    }
    return null
  }

  function keeperImage(beat: Beat): BeatImage | null {
    return beat.images.find((i) => i.id === beat.selected_image_id) ?? null
  }

  // Panel thumbnails (grid tiles, scene strip) no longer have their own
  // image -- the generated candidates live on each beat now. Until Task 11
  // redesigns those tiles around beats directly, this surfaces the first
  // beat's keeper as the panel's representative image.
  function firstBeatKeeper(panel: Panel): BeatImage | null {
    const beat = panel.beats[0]
    return beat ? keeperImage(beat) : null
  }

  // Panel-tile progress badge (PanelGrid): a panel's own video job (still
  // panel-scoped) wins if present, else the first of its beats with an
  // active image-generation job -- "surface a badge when any of its beats
  // has an active job" from the brief, collapsed to the single overlay slot
  // the existing tile markup has room for.
  function panelJobBadge(
    panel: Panel,
  ): { state: JobState; error: string | null; value?: number; max?: number } | null {
    const video = panelJobState.value.get(panel.id)
    if (video) return video
    for (const b of panel.beats) {
      const beatState = beatJobState.value.get(b.id)
      if (beatState) return beatState
    }
    return null
  }

  function findBeat(beatId: number): Beat | null {
    if (!tree.value) return null
    for (const scene of tree.value.scenes) {
      for (const panel of scene.panels) {
        const found = panel.beats.find((b) => b.id === beatId)
        if (found) return found
      }
    }
    return null
  }

  /** Select a shot of this storyboard; false when it has none with that id. */
  function showPanel(id: number | null | undefined): boolean {
    const scene = tree.value?.scenes.find((s) => s.panels.some((p) => p.id === id))
    if (!scene || id == null) return false
    selectedSceneId.value = scene.id
    selectedPanelId.value = id
    return true
  }
  function selectPanel(id: number | null | undefined): boolean {
    if (!showPanel(id)) return false
    openSceneId.value = null
    return true
  }
  /** Open a scene in the editor. The film goes to its first shot. */
  function showScene(id: number): void {
    const scene = tree.value?.scenes.find((s) => s.id === id)
    if (!scene) return
    if (selectedSceneId.value !== id || !showPanel(selectedPanelId.value)) {
      selectedSceneId.value = id
      selectedPanelId.value = scene.panels[0]?.id ?? null
    }
    openSceneId.value = id
  }

  // Storyboard id -> the shot last looked at, kept per browser.
  const lastShots = readLastShots()
  watch(selectedPanelId, (id) => {
    if (id == null || !tree.value) return
    lastShots[tree.value.id] = id
    try {
      localStorage.setItem(LAST_SHOTS_KEY, JSON.stringify(lastShots))
    } catch {
      // Not remembered after a reload; the address still names the shot.
    }
  })

  // Pick a default scene/panel selection for a freshly (re)loaded tree —
  // used by load() on first entry. refresh() has its own, selection-
  // preserving version of this logic (see below).
  function selectDefaults(t: StoryboardTree, wanted?: number | null): void {
    if (selectPanel(wanted) || selectPanel(lastShots[t.id])) return
    const firstScene = t.scenes[0] ?? null
    selectedSceneId.value = firstScene ? firstScene.id : null
    selectedPanelId.value = firstScene && firstScene.panels[0] ? firstScene.panels[0].id : null
  }

  // ---- actions: load / refresh ------------------------------------------

  // Tracks which storyboard load() most recently targeted -- a NAVIGATION,
  // not just a re-fetch. refresh() reads this to detect it's stale (its
  // target board is one the user has since navigated away from) and bails
  // out *before* consuming a loadSeq token, so a refresh of the old board
  // can never supersede a newer load() of a different board.
  let currentBoardId: number | null = null

  // Monotonic counter shared by load()/refresh() that arbitrates which
  // call's fetched tree gets applied to tree.value: whichever call holds
  // the highest seq value when its fetch resolves wins (issue-order, not
  // resolve-order). load() always bumps it. refresh() only bumps it after
  // confirming (via currentBoardId, above) that it isn't stale.
  let loadSeq = 0

  // Monotonic counter incremented ONLY by load() (never by refresh()).
  // Used solely to decide, in load()'s `finally`, whether THIS call is
  // still the most recently issued load() and therefore responsible for
  // clearing `loading`. This has to be tracked separately from loadSeq:
  // a same-board refresh() racing a reload legitimately consumes a
  // loadSeq token (so the fresher of the two trees wins), but must never
  // be mistaken for "a newer load is in flight" and wedge `loading` at
  // true forever -- refresh() never touches loading itself, so if load()
  // deferred resetting it on the assumption that "something newer will
  // handle it," and that "something newer" was actually just a refresh(),
  // nothing ever would.
  let loadCallSeq = 0

  async function loadList(): Promise<void> {
    listLoading.value = true
    listError.value = null
    try {
      list.value = await api.listStoryboards()
    } catch (e) {
      listError.value = errMessage(e)
    } finally {
      listLoading.value = false
    }
  }

  // A shot that is being deleted, with Undo still on offer, is left out of
  // every tree that comes in.
  const deleting = new Set<number>()

  function showTree(t: StoryboardTree): void {
    for (const scene of t.scenes) scene.panels = scene.panels.filter((p) => !deleting.has(p.id))
    tree.value = t
    // Its beat was written again: there is nothing left to ask.
    downstream.value = downstream.value.filter((d) => d.beatId === undefined || findBeat(d.beatId))
    filmExport.value = t.film_export
    if (!t.film_updating) filmUpdate.value = null
    else filmUpdate.value ??= { step: null, writing: [], shots: [] }
  }

  // Fetch the tree, default-select the first scene/panel, then pull any
  // in-flight comfy jobs so a mid-generation reload still shows progress.
  // A load() call is a navigation: it always wins over any in-flight
  // refresh() of whatever board was previously current (see currentBoardId
  // / loadSeq / loadCallSeq comments above).
  async function load(id: number, wantedShot?: number | null): Promise<void> {
    currentBoardId = id
    const callSeq = ++loadCallSeq
    const seq = ++loadSeq
    loading.value = true
    error.value = null
    // A board switch always supersedes any synthesis/compile banner left
    // over from whatever board was previously loaded (or mid-flight).
    synthesis.value = { running: false, done: 0, total: 0, error: null }
    compile.value = { running: false, done: 0, total: 0, error: null }
    // Navigating to a DIFFERENT board (or there's no tree at all yet) must
    // clear the previously-rendered board's state before the fetch, not
    // after: a failed fetch otherwise leaves the OLD board's tree fully
    // rendered under the NEW url (notFound never trips because tree stays
    // non-null), and even a successful fetch would flash the old board's
    // scenes/panels/jobs for a frame before the new tree lands. Guarded on
    // id so a same-board reload (e.g. a manual refresh of the current
    // board) keeps the existing tree visible while the new fetch is in
    // flight, matching refresh()'s no-flash behavior.
    if (tree.value === null || tree.value.id !== id) {
      tree.value = null
      selectedSceneId.value = null
      selectedPanelId.value = null
      jobToPanel.value = new Map()
      jobToBeat.value = new Map()
      panelJobState.value = new Map()
      beatJobState.value = new Map()
      downstream.value = []
      story.value = { running: false, stage: null, done: 0, total: 0, error: null }
      rewriteResult.value = null
      filmUpdate.value = null
      shotErrors.value = new Map()
    }
    try {
      const t = await api.fetchStoryboard(id)
      if (seq !== loadSeq) return
      showTree(t)
      selectDefaults(t, wantedShot)
      await refreshActiveJobs()
    } catch (e) {
      if (seq !== loadSeq) return
      error.value = errMessage(e)
    } finally {
      // Reset `loading` iff no newer load() call has been issued since
      // this one. Deliberately independent of the seq/loadSeq check above:
      // a racing same-board refresh() can legitimately bump loadSeq past
      // `seq` (making the tree-application branch above a no-op) while
      // this is still the only/latest *load* call -- in that case loading
      // must still clear, since nothing else ever will.
      if (callSeq === loadCallSeq) loading.value = false
    }
  }

  // Re-fetch the current tree in place, preserving selection where the
  // selected scene/panel still exists; falls back to selectDefaults()
  // otherwise (e.g. the selected panel was deleted server-side).
  async function refresh(): Promise<void> {
    if (!tree.value) return
    const id = tree.value.id
    // Stale by definition if the user has navigated to a different board
    // since this refresh's tree.value snapshot was taken (load() already
    // updated currentBoardId synchronously, even though tree.value itself
    // hasn't been overwritten yet because that load's fetch is still in
    // flight). Bail without consuming a loadSeq token -- letting a
    // dropped, off-target refresh grab a token would incorrectly make a
    // still-in-flight load() for the NEW board look stale against it.
    if (id !== currentBoardId) return
    const seq = ++loadSeq
    try {
      const t = await api.fetchStoryboard(id)
      if (seq !== loadSeq) return
      showTree(t)
      // The shot may be in another scene now.
      if (showPanel(selectedPanelId.value)) return
      const scene = selectedSceneId.value != null
        ? t.scenes.find((s) => s.id === selectedSceneId.value)
        : undefined
      if (!scene) {
        selectDefaults(t)
        return
      }
      selectedPanelId.value = scene.panels[0] ? scene.panels[0].id : null
    } catch (e) {
      if (seq !== loadSeq) return
      error.value = errMessage(e)
    }
  }

  // The server works out what an edit leaves out of date; edits come in
  // bursts, so ask for it once they stop.
  let flagsTimer: ReturnType<typeof setTimeout> | null = null
  function refreshFlagsSoon(): void {
    if (flagsTimer) clearTimeout(flagsTimer)
    flagsTimer = setTimeout(() => {
      flagsTimer = null
      void refresh()
    }, 300)
  }

  // ---- actions: storyboard CRUD ------------------------------------------

  async function create(body: Parameters<typeof api.createStoryboard>[0]): Promise<number> {
    const res = await api.createStoryboard(body)
    await loadList()
    return res.id
  }

  // Mirrors importText's catch-set-error-and-rethrow shape (rather than the
  // swallow-and-set-error shape most other actions use) so a caller that
  // needs to react per-row -- StoryboardLanding shows a local message next
  // to the row being deleted -- can, while error.value still carries a
  // sensible fallback for anything that doesn't.
  async function remove(id: number, purgeImages = false): Promise<void> {
    try {
      await api.deleteStoryboard(id, purgeImages)
    } catch (e) {
      error.value = errMessage(e)
      throw e
    }
    list.value = list.value.filter((s) => s.id !== id)
    if (tree.value?.id === id) {
      tree.value = null
      selectedSceneId.value = null
      selectedPanelId.value = null
    }
  }

  // Rollback restores only the FIELDS that were optimistically patched (not
  // the whole tree ref) onto whatever tree.value currently is, and only if
  // it's still the same storyboard -- reassigning tree.value = snapshot
  // outright would clobber a newer tree a concurrent refresh() installed
  // while this patch was in flight.
  async function patchStoryboardFields(
    body: Parameters<typeof api.patchStoryboard>[1],
  ): Promise<void> {
    if (!tree.value) return
    const id = tree.value.id
    const current = tree.value as unknown as Record<string, unknown>
    const snapshot: Record<string, unknown> = {}
    for (const key of Object.keys(body)) {
      snapshot[key] = current[key]
    }
    Object.assign(tree.value, body)
    try {
      await api.patchStoryboard(id, body)
      refreshFlagsSoon()
    } catch (e) {
      if (tree.value && tree.value.id === id) {
        Object.assign(tree.value, snapshot)
      }
      error.value = errMessage(e)
    }
  }

  // Both the success-merge and the failure-rollback re-resolve the panel by
  // id against the CURRENT tree.value after the await, rather than reusing
  // the pre-await `panel` reference -- if a refresh() swapped tree.value
  // while the PATCH was in flight, that reference is a detached object the
  // UI no longer renders, and writing to it would be a silent no-op. If the
  // panel is gone entirely (deleted, or its scene was), both paths no-op.
  async function patchPanelFields(panelId: number, body: Record<string, unknown>): Promise<void> {
    const panel = panelById(panelId)
    if (!panel) return
    const snapshot = { ...panel }
    Object.assign(panel, body)
    try {
      // patchPanel's response (db.get_panel) never carries `beats` -- only
      // get_storyboard_tree assembles that array -- so the return type is
      // PanelWithoutBeats, and Object.assign only touches keys actually
      // present on the response, leaving the local `beats` array untouched.
      const res = await api.patchPanel(panelId, body)
      const current = panelById(panelId)
      if (current) Object.assign(current, res)
      refreshFlagsSoon()
    } catch (e) {
      const current = panelById(panelId)
      if (current) Object.assign(current, snapshot)
      error.value = errMessage(e)
    }
  }

  // See patchPanelFields: rollback re-resolves the scene by id against the
  // current tree.value rather than mutating the pre-await reference.
  async function patchSceneFields(sceneId: number, body: Record<string, unknown>): Promise<void> {
    if (!tree.value) return
    const scene = tree.value.scenes.find((s) => s.id === sceneId)
    if (!scene) return
    const snapshot = { ...scene }
    Object.assign(scene, body)
    try {
      await api.patchScene(sceneId, body)
      noteDownstream('scene', Object.keys(body), { panelId: null, sceneId })
      // template_problems / template_warnings are server-computed
      // (shot_templates.annotate_tree) from the scene's template_id and
      // function, so the optimistic Object.assign above leaves them stale
      // after either changes -- the picker would keep showing the old
      // scene's problems. refresh() preserves the current selection.
      if ('template_id' in body || 'function' in body) await refresh()
      else refreshFlagsSoon()
    } catch (e) {
      const current = tree.value?.scenes.find((s) => s.id === sceneId)
      if (current) Object.assign(current, snapshot)
      error.value = errMessage(e)
    }
  }

  async function addScene(): Promise<void> {
    if (!tree.value) return
    await settleDelete()
    try {
      const { id } = await api.createScene(tree.value.id, {
        name: 'New scene',
        sort_order: Math.max(-1, ...tree.value.scenes.map((s) => s.sort_order)) + 1,
      })
      await refresh()
      showScene(id)
    } catch (e) {
      error.value = errMessage(e)
    }
  }

  /** A new, empty shot at the end of a scene, selected. */
  async function addPanel(sceneId: number): Promise<void> {
    await settleDelete()
    try {
      const { id } = await api.createPanel(sceneId, { action: '' })
      await refresh()
      selectPanel(id)
    } catch (e) {
      error.value = errMessage(e)
    }
  }

  // Deleting a shot that has nothing generated: gone at once, sent to the server
  // when Undo is no longer on offer.
  let undoable: number | null = null
  let settling: Promise<void> = Promise.resolve()

  function deleteWithUndo(panelId: number): void {
    const panels = (tree.value?.scenes ?? []).flatMap((s) => s.panels)
    const at = panels.findIndex((p) => p.id === panelId)
    if (at < 0) return
    void settleDelete()
    const next = panels[at + 1] ?? panels[at - 1]
    const number = at + 1
    undoable = panelId
    deleting.add(panelId)
    if (selectedPanelId.value === panelId && !selectPanel(next?.id)) selectedPanelId.value = null
    for (const scene of tree.value?.scenes ?? [])
      scene.panels = scene.panels.filter((p) => p.id !== panelId)
    useToast().show(`Shot ${number} deleted.`, 'info', 8000, {
      action: {
        label: 'Undo',
        run: () => {
          if (undoable !== panelId) return
          undoable = null
          deleting.delete(panelId)
          void refresh().then(() => selectPanel(panelId))
        },
      },
      onClose: () => void (undoable === panelId && settleDelete()),
    })
  }

  /** Sends a delete that waits for Undo; anything that names the board's shots
   * to the server waits for this. */
  function settleDelete(): Promise<void> {
    const id = undoable
    if (id === null) return settling
    undoable = null
    useToast().dismiss()
    settling = (async () => {
      try {
        await api.deletePanel(id)
      } catch (e) {
        deleting.delete(id)
        error.value = errMessage(e)
      }
      await refresh()
    })()
    return settling
  }

  async function mergeScenes(sceneIds: number[]): Promise<number | null> {
    if (!tree.value) return null
    try {
      const { id } = await api.mergeScenes(tree.value.id, sceneIds)
      await refresh()
      // The merged scene's inherited shots were built for the old scene
      // boundaries -- offer the usual rebuild via the store-driven prompt.
      noteDownstream('scene', ['template_id'], { panelId: null, sceneId: id })
      return id
    } catch (e) {
      error.value = errMessage(e)
      return null
    }
  }

  async function removeScene(id: number, purgeImages = false): Promise<void> {
    try {
      await api.deleteScene(id, purgeImages)
      await refresh()
    } catch (e) {
      error.value = errMessage(e)
    }
  }

  async function removePanel(id: number, purgeImages = false): Promise<void> {
    try {
      await api.deletePanel(id, purgeImages)
      await refresh()
    } catch (e) {
      error.value = errMessage(e)
    }
  }

  /** Open a continued shot on the framing the shot before it ends on. */
  async function matchFraming(panelId: number): Promise<void> {
    try {
      await api.matchFraming(panelId)
      await refresh()
    } catch (e) {
      error.value = errMessage(e)
    }
  }

  async function removePanelVideo(videoId: number): Promise<void> {
    try {
      await api.deletePanelVideo(videoId)
      await refresh()
    } catch (e) {
      error.value = errMessage(e)
    }
  }

  // Replaces the tree wholesale and resets selection. Throws: the import dialog
  // shows what went wrong, or asks (409 confirm_required).
  async function importText(text: string, confirm: boolean): Promise<void> {
    if (!tree.value) return
    const id = tree.value.id
    await api.parseStoryboard(id, text, confirm)
    await load(id)
  }

  // ---- actions: synthesis / generation ------------------------------------------

  async function synthesize(beatIds?: number[], force?: boolean): Promise<void> {
    if (!tree.value) return
    const body: { beat_ids?: number[]; force?: boolean } = {}
    if (beatIds !== undefined) body.beat_ids = beatIds
    if (force !== undefined) body.force = force
    // Set the banner optimistically BEFORE the await: on a fast no-VLM
    // path the runner can broadcast synthesis_complete/synthesis_error
    // over the `storyboard` WS channel before this HTTP 202 response even
    // resolves. If `running: true` were only set after the await, it would
    // stomp that already-arrived terminal state -- a permanently stuck
    // "synthesizing 0/N" chip with Re-synth disabled forever.
    synthesis.value = { running: true, done: 0, total: 0, error: null }
    try {
      const res = await api.synthesizeStoryboard(tree.value.id, body)
      // Only fill in the real total if nothing has already reported
      // completion/failure via WS while this request was in flight.
      if (synthesis.value.running) synthesis.value.total = res.total
    } catch (e) {
      synthesis.value = { running: false, done: 0, total: 0, error: errMessage(e) }
      error.value = errMessage(e)
    }
  }


  async function composeStory(body: {
    stages?: ComposeStage[]
    scene_ids?: number[]
    panel_ids?: number[]
    confirm?: boolean
  }): Promise<void> {
    // Optimistic before await: the WS story_progress can beat the HTTP
    // response (same race as synthesize(), storyboard.ts:365-386).
    story.value = { running: true, stage: null, done: 0, total: 0, error: null }
    try {
      if (!tree.value) throw new Error('no board loaded')
      await api.composeStoryboard(tree.value.id, body)
      // A run that got past the confirm gate makes these prompts moot.
      const stages = body.stages ?? []
      if (stages.includes('dialogue')) {
        for (const pid of body.panel_ids ?? []) dismissDownstream(`dialogue:${pid}`)
        if (!body.panel_ids)
          downstream.value = downstream.value.filter((d) => d.kind !== 'dialogue')
      }
      if (stages.includes('shots')) {
        for (const sid of body.scene_ids ?? []) dismissDownstream(`shots:${sid}`)
        if (!body.scene_ids) downstream.value = downstream.value.filter((d) => d.kind !== 'shots')
      }
    } catch (e) {
      story.value.running = false
      throw e
    }
  }

  /** Run a step that replaces work: the server says what it would cost (409), and
   * the user decides. */
  async function askFirst(run: (confirm: boolean) => Promise<unknown>): Promise<void> {
    try {
      await run(false)
    } catch (e) {
      const cost = e instanceof ApiError && e.status === 409 ? (e.detail as {
        code?: string
        message?: string
      }) : null
      if (cost?.code !== 'confirm_required') throw e
      if (window.confirm(`${cost.message ?? 'This replaces what is there.'} Go on?`)) await run(true)
      else story.value.running = false
    }
  }

  /** Write one shot's beats and lines, or only its lines, again. */
  async function rewriteShot(
    panelId: number,
    body: Pick<api.RewriteBody, 'only' | 'wish' | 'replace_lines'>,
  ): Promise<void> {
    if (!tree.value) return
    const id = tree.value.id
    story.value = { running: true, stage: 'replan', done: 0, total: 0, error: null }
    rewriteResult.value = null
    try {
      await askFirst((confirm) =>
        api.rewriteStoryboard(id, { ...body, panel_id: panelId, confirm }),
      )
      if (story.value.running) dismissDownstream(`dialogue:${panelId}`)
    } catch (e) {
      story.value.running = false
      error.value = errMessage(e)
    }
  }

  /** Throw a scene's shots away and write new ones. */
  async function rebuildShots(sceneId: number): Promise<void> {
    try {
      await askFirst((confirm) =>
        composeStory({ stages: ['shots', 'beats', 'dialogue'], scene_ids: [sceneId], confirm }),
      )
    } catch (e) {
      error.value = errMessage(e)
    }
  }

  /** Rewrite these scenes for the story as it is now; those in `leave` stay as
   * they are. */
  async function followStory(sceneIds: number[], leave: number[]): Promise<boolean> {
    if (!tree.value) return false
    const { id, scenes } = tree.value
    if (sceneIds.length)
      story.value = { running: true, stage: 'replan', done: 0, total: 0, error: null }
    rewriteResult.value = null
    try {
      if (sceneIds.length) await api.followStory(id, sceneIds)
      if (leave.length) await api.leaveScenes(id, leave)
      // A template owns its scene's shots: only building them again changes them.
      for (const s of scenes)
        if (leave.includes(s.id) && s.template_id)
          noteDownstream('scene', ['template_id'], { panelId: null, sceneId: s.id })
      await refresh()
      return true
    } catch (e) {
      story.value.running = false
      error.value = errMessage(e)
      return false
    }
  }

  async function undoStory(): Promise<void> {
    if (!tree.value) return
    try {
      await api.undoStory(tree.value.id)
    } catch (e) {
      error.value = errMessage(e)
    }
    await refresh()
  }

  /** The user's text on this shot may be rewritten again. */
  async function handBack(panelId: number): Promise<void> {
    try {
      await api.handBack(panelId)
    } catch (e) {
      error.value = errMessage(e)
    }
    await refresh()
  }

  /** Bring what comes after an edited step back in line with it. */
  async function rewriteForward(body: api.RewriteBody): Promise<void> {
    if (!tree.value) return
    // Optimistic before the await, like composeStory.
    story.value = { running: true, stage: 'replan', done: 0, total: 0, error: null }
    rewriteResult.value = null
    try {
      await api.rewriteStoryboard(tree.value.id, body)
    } catch (e) {
      story.value.running = false
      error.value = errMessage(e)
    }
  }

  /** Bring back the scenes as they were before their last rewrite (or undo). */
  async function undoRewrite(sceneIds: number[]): Promise<void> {
    const scenes = (tree.value?.scenes ?? []).filter((s) => sceneIds.includes(s.id))
    let kept = 0
    try {
      for (const scene of scenes) {
        if (scene.plan_version) {
          kept += (await api.restorePlanVersion(scene.plan_version.id)).kept.length
        }
      }
      rewriteResult.value = null
      if (kept) {
        useToast().show(
          `${kept} shot${kept === 1 ? ' was' : 's were'} left as now: new images hang on the beats.`,
          'warn',
          6000,
        )
      }
    } catch (e) {
      error.value = errMessage(e)
    }
    await refresh()
  }

  // Lazy + cached: templates rarely change within a session, and the
  // picker in SceneEditor can open/close many times.
  async function loadTemplates(): Promise<void> {
    if (templatesLoaded) return
    try {
      templates.value = await api.listTemplates()
      templatesLoaded = true
    } catch (e) {
      error.value = errMessage(e)
    }
  }

  async function generate(beatIds?: number[], onlyFailed?: boolean): Promise<void> {
    if (!tree.value) return
    const body: { beat_ids?: number[]; only_failed?: boolean } = {}
    if (beatIds !== undefined) body.beat_ids = beatIds
    if (onlyFailed !== undefined) body.only_failed = onlyFailed
    try {
      await api.generateStoryboard(tree.value.id, body)
      await refreshActiveJobs()
    } catch (e) {
      error.value = errMessage(e)
    }
  }

  // ---- actions: the film --------------------------------------------------

  /** Writes what the shots lack and films them. The events of the `storyboard`
   * channel tell the rest. */
  async function updateFilm(
    panelIds: number[],
    options: { confirm?: boolean; again?: boolean } = {},
  ): Promise<void> {
    if (!tree.value || panelIds.length === 0) return
    await settleDelete()
    for (const id of panelIds) shotErrors.value.delete(id)
    // Before the await, like synthesize(): the events can come first.
    filmUpdate.value = { step: null, writing: [], shots: panelIds }
    try {
      await api.updateFilm(tree.value.id, { panel_ids: panelIds, ...options })
    } catch (e) {
      filmUpdate.value = null
      error.value = errMessage(e)
    }
  }

  /** Films one shot, also when its clip is up to date: another take. */
  async function filmShot(panelId: number): Promise<void> {
    if (!tree.value) return
    shotErrors.value.delete(panelId)
    try {
      const plan = await api.fetchFilmPlan(tree.value.id, {
        panel_id: panelId,
        again: true,
        confirm: true,
      })
      const shot = plan.shots[0]
      if (plan.problem) error.value = plan.problem
      else if (shot?.blockers.length) shotErrors.value.set(panelId, shot.blockers.join('; '))
      else if (shot) {
        if (
          shot.own_prompt &&
          !window.confirm(
            `You wrote the video prompt of shot ${shot.number} for an older version of the story. Film it as it is?`,
          )
        )
          return
        await updateFilm([panelId], { again: true, confirm: shot.own_prompt })
      }
    } catch (e) {
      error.value = errMessage(e)
    }
  }

  async function keepTake(panelId: number): Promise<void> {
    try {
      await api.keepTake(panelId)
    } catch (e) {
      error.value = errMessage(e)
    }
    await refresh()
  }

  async function chooseTake(panelId: number, videoId: number): Promise<void> {
    await patchPanelFields(panelId, { selected_video_id: videoId })
    await refresh()
  }

  async function setJoin(panelId: number, mode: JoinMode): Promise<void> {
    await patchPanelFields(panelId, { join_mode: mode })
    // The shot before it changes too: refetch what the server works out.
    await refresh()
  }

  async function exportFilm(): Promise<void> {
    if (!tree.value) return
    await settleDelete()
    filmExport.value = { done: 0, total: 0 }
    try {
      await api.exportFilm(tree.value.id)
    } catch (e) {
      filmExport.value = null
      error.value = errMessage(e)
    }
  }

  /** The board in a new order: every scene, with every shot in it. */
  async function setOrder(order: { id: number; panel_ids: number[] }[]): Promise<void> {
    if (!tree.value) return
    // Shown at once; the server gets it after a delete that still waits for Undo.
    const settled = settleDelete()
    const scenes = new Map(tree.value.scenes.map((s) => [s.id, s]))
    const panels = new Map(tree.value.scenes.flatMap((s) => s.panels).map((p) => [p.id, p]))
    const id = tree.value.id
    for (const { id: sceneId, panel_ids } of order) {
      const scene = scenes.get(sceneId)
      if (scene) scene.panels = panel_ids.flatMap((pid) => panels.get(pid) ?? [])
    }
    tree.value.scenes = order.flatMap((o) => scenes.get(o.id) ?? [])
    selectPanel(selectedPanelId.value)
    try {
      await settled
      await api.setBoardOrder(id, order)
    } catch (e) {
      error.value = errMessage(e)
    }
    await refresh()
  }

  const joiningSceneId = ref<number | null>(null)

  /** Join a scene's chosen takes into one library video. */
  async function joinScene(sceneId: number): Promise<void> {
    if (!tree.value || joiningSceneId.value !== null) return
    joiningSceneId.value = sceneId
    try {
      const res = await api.joinScene(tree.value.id, sceneId)
      const clips = `${res.clips} clip${res.clips === 1 ? '' : 's'}`
      useToast().show(
        [`Joined ${clips} (${res.duration_s.toFixed(1)}s) into the storyboard's folder.`]
          .concat(res.warnings)
          .join(' '),
        res.warnings.length ? 'warn' : 'success',
        res.warnings.length ? 10000 : 5000,
      )
    } catch (e) {
      error.value = errMessage(e)
    } finally {
      joiningSceneId.value = null
    }
  }

  /** Stops what writes, films or exports this storyboard. */
  async function cancelAll(): Promise<void> {
    if (!tree.value) return
    try {
      await api.cancelStoryboard(tree.value.id)
      tree.value.video_waiting = []
      await refreshActiveJobs()
    } catch (e) {
      error.value = errMessage(e)
    }
  }

  async function selectImage(beatId: number, imageId: number | null): Promise<void> {
    try {
      const updated = await api.selectBeatImage(beatId, imageId)
      const beat = findBeat(beatId)
      // images survives: not present on the patch response, so
      // Object.assign leaves the locally-loaded array untouched.
      if (beat) Object.assign(beat, updated)
    } catch (e) {
      error.value = errMessage(e)
    }
  }

  // Rebuilds jobToPanel/jobToBeat/panelJobState from the server's
  // queued+running job lists, filtered to panels/beats belonging to the
  // current tree. This is what survives a page reload mid-generation --
  // there's no other durable client-side record of in-flight jobs.
  async function refreshActiveJobs(): Promise<void> {
    if (!tree.value) {
      jobToPanel.value = new Map()
      jobToBeat.value = new Map()
      panelJobState.value = new Map()
      beatJobState.value = new Map()
      return
    }
    const panelIds = new Set<number>()
    const beatIds = new Set<number>()
    for (const scene of tree.value.scenes) {
      for (const p of scene.panels) {
        panelIds.add(p.id)
        for (const b of p.beats) beatIds.add(b.id)
      }
    }
    const [queued, running] = await Promise.all([
      comfyApi.listJobs('queued', 1000),
      comfyApi.listJobs('running', 1000),
    ])
    const nextJobToPanel = new Map<number, number>()
    const nextJobToBeat = new Map<number, number>()
    const nextPanelJobState = new Map<
      number,
      { state: JobState; error: string | null; value?: number; max?: number }
    >()
    const nextBeatJobState = new Map<
      number,
      { state: JobState; error: string | null; value?: number; max?: number }
    >()
    for (const job of [...queued, ...running]) {
      if (job.panel_id != null && panelIds.has(job.panel_id)) {
        nextJobToPanel.set(job.id, job.panel_id)
        nextPanelJobState.set(job.panel_id, { state: job.state, error: null })
      }
      if (job.beat_id != null && beatIds.has(job.beat_id)) {
        nextJobToBeat.set(job.id, job.beat_id)
        nextBeatJobState.set(job.beat_id, { state: job.state, error: null })
      }
    }
    jobToPanel.value = nextJobToPanel
    jobToBeat.value = nextJobToBeat
    panelJobState.value = nextPanelJobState
    beatJobState.value = nextBeatJobState
  }

  // ---- actions: subject CRUD ------------------------------------------

  async function addSubject(body: Parameters<typeof api.createSubject>[1]): Promise<void> {
    if (!tree.value) return
    await api.createSubject(tree.value.id, body)
    await refresh()
  }

  async function patchSubjectFields(subjectId: number, body: Record<string, unknown>): Promise<void> {
    await api.patchSubject(subjectId, body)
    await refresh()
  }

  async function removeSubject(id: number, mode: api.SubjectDeleteMode = 'unlink'): Promise<void> {
    await api.deleteSubject(id, mode)
    await refresh()
  }

  // ---- actions: beat CRUD ------------------------------------------

  /** Returns the new beat's id. */
  async function addBeat(panelId: number): Promise<number | null> {
    try {
      const { id } = await api.createBeat(panelId, {
        action: '',
        sort_order: Math.max(-1, ...(panelById(panelId)?.beats ?? []).map((b) => b.sort_order)) + 1,
        duration_s: 3,
      })
      await refresh()
      return id
    } catch (e) {
      error.value = errMessage(e)
      return null
    }
  }

  const beatEdits = new Map<number, number>()
  async function patchBeatFields(
    beatId: number,
    body: Partial<Omit<Beat, 'id' | 'panel_id' | 'created_at' | 'updated_at'>>,
  ): Promise<void> {
    const beat = findBeat(beatId)
    if (!beat) {
      const text = Object.values(body).find((v) => typeof v === 'string')
      error.value = `This beat was rewritten while you edited it, so your change was not saved${text ? `: ${text}` : '.'}`
      return
    }
    // Shown at once: the next edit builds on it (a list of lines is sent whole).
    const before = { ...beat }
    const edit = (beatEdits.get(beatId) ?? 0) + 1
    beatEdits.set(beatId, edit)
    const show = (fields: Partial<Beat>) => {
      const shown = findBeat(beatId)
      if (!shown) return
      Object.assign(shown, fields)
      panelById(shown.panel_id)?.beats.sort((a, b) => a.sort_order - b.sort_order || a.id - b.id)
    }
    show(body)
    const panel = panelById(beat.panel_id)
    try {
      // The answer has no `images`: the loaded ones stay.
      const updated = await api.patchBeat(beatId, body)
      if (beatEdits.get(beatId) === edit) show(updated)
      if (panel)
        noteDownstream('beat', Object.keys(body), {
          panelId: panel.id,
          sceneId: panel.scene_id,
          beatId,
        })
    } catch (e) {
      if (beatEdits.get(beatId) === edit)
        show(Object.fromEntries(Object.keys(body).map((k) => [k, before[k as keyof Beat]])))
      error.value = errMessage(e)
    }
    refreshFlagsSoon()
  }

  /** Swap a beat with the one before (-1) or after it (1). */
  async function moveBeat(panelId: number, beatId: number, by: -1 | 1): Promise<void> {
    const beats = [...(panelById(panelId)?.beats ?? [])]
    const at = beats.findIndex((b) => b.id === beatId)
    if (at < 0 || !beats[at + by]) return
    ;[beats[at], beats[at + by]] = [beats[at + by], beats[at]]
    await Promise.all(
      beats.flatMap((b, i) => (b.sort_order === i ? [] : [patchBeatFields(b.id, { sort_order: i })])),
    )
  }

  async function removeBeat(beatId: number, purgeImages = false): Promise<void> {
    try {
      await api.deleteBeat(beatId, purgeImages)
      for (const scene of tree.value?.scenes ?? [])
        for (const panel of scene.panels)
          panel.beats = panel.beats.filter((b) => b.id !== beatId)
    } catch (e) {
      error.value = errMessage(e)
    }
    refreshFlagsSoon()
  }

  // ---- WS wiring ------------------------------------------------------
  //
  // useWebSocket() registers its cleanup via Vue's onUnmounted, which only
  // works while a component is actively being set up. The store instance
  // outlives any single view, so attachWs() must NOT be called once from
  // inside the store (there'd be no component context to unmount from,
  // and the handler would leak forever). Instead it is called directly
  // from StoryboardView's <script setup> body on every mount; there is
  // deliberately no "already attached" module-level guard here -- each
  // mount's call to useWebSocket registers a handler and gets its own
  // onUnmounted cleanup, so mount/unmount/remount cycles stay balanced.
  // A guard would do the opposite of what's needed: it would block the
  // second mount's subscription after the first mount's handler was torn
  // down.
  function attachWs(): void {
    // Events may have been missed while the connection was gone.
    onWsConnect(() => {
      if (tree.value) void refresh().then(refreshActiveJobs).catch(() => undefined)
    })
    useWebSocket('storyboard', (event, data) => {
      const d = data as Record<string, unknown>
      // While tree.value is null (the attachWs()→load() window, or after
      // remove()/switching boards), there is no "current" storyboard to
      // compare against -- every event must be dropped, not passed through,
      // or another storyboard's synthesis events would pollute state.
      if (!tree.value || d.storyboard_id !== tree.value.id) return
      if (event === 'synthesis_progress') {
        synthesis.value = {
          running: true,
          done: d.done as number,
          total: d.total as number,
          error: null,
        }
      } else if (event === 'synthesis_complete') {
        synthesis.value = {
          running: false,
          done: synthesis.value.total,
          total: synthesis.value.total,
          error: null,
        }
        void refresh()
      } else if (event === 'synthesis_error') {
        synthesis.value = {
          running: false,
          done: synthesis.value.done,
          total: synthesis.value.total,
          error: String(d.error ?? 'synthesis failed'),
        }
      } else if (event === 'beat_images_changed' || event === 'panel_videos_changed') {
        // No per-beat/per-panel GET endpoint exists; a full tree refetch
        // (which preserves selection) is the simplest correct way to pick
        // up the new image/clip set.
        void refresh()
      } else if (event === 'film_update_progress') {
        const writing = d.shots as number[]
        filmUpdate.value = {
          step: d.step as 'beats' | 'prompts' | 'filming',
          writing,
          shots: [...new Set([...(filmUpdate.value?.shots ?? []), ...writing])],
        }
      } else if (event === 'film_update_complete' || event === 'film_update_error') {
        const skipped = (d.skipped as { panel_id: number; error: string }[]) ?? []
        for (const s of skipped) shotErrors.value.set(s.panel_id, s.error)
        if (skipped.length > 0) {
          const numbers = skipped.map((s) => shotNumbers.value.get(s.panel_id) ?? '?')
          useToast().show(
            `Not filmed: shot${numbers.length === 1 ? '' : 's'} ${numbers.join(', ')}. Select one to see why.`,
            'warn',
            8000,
          )
        }
        if (d.error && d.error !== 'cancelled') error.value = String(d.error)
        // Its jobs first, so that no shot looks idle in between.
        void refreshActiveJobs()
          .catch(() => undefined)
          .then(() => {
            filmUpdate.value = null
            void refresh()
          })
      } else if (event === 'film_export_progress') {
        filmExport.value = { done: d.done as number, total: d.total as number }
      } else if (event === 'film_export_complete') {
        filmExport.value = null
        const warnings = (d.warnings as string[]) ?? []
        useToast().show(
          [
            `Exported ${d.clips} clip${d.clips === 1 ? '' : 's'} as one video (${(d.duration_s as number).toFixed(1)} seconds) into the storyboard's folder in the library.`,
            ...warnings.slice(0, 3),
            ...(warnings.length > 3 ? [`And ${warnings.length - 3} more.`] : []),
          ].join(' '),
          warnings.length ? 'warn' : 'success',
          warnings.length ? 10000 : 6000,
        )
      } else if (event === 'film_export_error') {
        filmExport.value = null
        if (d.error !== 'cancelled') error.value = String(d.error)
      } else if (event === 'video_chain_progress') {
        tree.value.video_waiting = (d.waiting as number[]) ?? []
        if (d.error) error.value = String(d.error)
        // The next clip was just submitted: show its job.
        void refreshActiveJobs()
      } else if (event === 'story_progress') {
        story.value = {
          running: true,
          stage: (d.stage as ComposeStage | 'replan') ?? null,
          done: Number(d.done ?? 0),
          total: Number(d.total ?? 0),
          error: null,
        }
      } else if (event === 'story_stage_complete') {
        const warns = Array.isArray(d.warnings) ? (d.warnings as string[]) : []
        if (warns.length) {
          useToast().show(
            `Composed ${String(d.stage)} with ${warns.length} style warning${warns.length === 1 ? '' : 's'} (see server log)`,
            'warn',
            4000,
          )
        }
        void refresh() // each stage lands reviewable state immediately
      } else if (event === 'story_complete') {
        story.value.running = false
        void refresh()
      } else if (event === 'story_error') {
        story.value.running = false
        if (d.error === 'cancelled') story.value.stage = null
        else story.value.error = String(d.error ?? 'unknown error')
        void refresh()
      } else if (event === 'rewrite_complete') {
        story.value.running = false
        const res = d as unknown as RewriteResult
        // Nothing done and nothing kept back: nothing to say.
        if (res.shots || res.beats || res.kept.length || res.ends_differently !== null) {
          rewriteResult.value = res
        }
        void refresh()
      } else if (event === 'rewrite_error') {
        story.value.running = false
        if (d.error === 'cancelled') story.value.stage = null
        else story.value.error = String(d.error ?? 'unknown error')
        void refresh()
      } else if (event === 'compile_progress') {
        compile.value = {
          running: true,
          done: d.done as number,
          total: d.total as number,
          error: null,
        }
      } else if (event === 'compile_complete') {
        compile.value = {
          running: false,
          done: compile.value.total,
          total: compile.value.total,
          error: null,
        }
        void refresh()
      } else if (event === 'compile_error') {
        compile.value = {
          running: false,
          done: compile.value.done,
          total: compile.value.total,
          error: d.error === 'cancelled' ? null : String(d.error ?? 'unknown error'),
        }
        // Panels compiled before the run-level failure already wrote their
        // video_prompt/warnings server-side -- refetch so they surface now
        // instead of waiting for an unrelated reload.
        void refresh()
      }
    })

    useWebSocket('comfy', (event, data) => {
      const d = data as Record<string, unknown>
      const jobId = d.job_id as number
      const panelId = jobToPanel.value.get(jobId)
      const beatId = jobToBeat.value.get(jobId)
      if (panelId === undefined && beatId === undefined) return
      if (event === 'job_update') {
        const state = d.state as JobState
        const done = state === 'done' || state === 'cancelled'
        if (panelId !== undefined) {
          if (state === 'failed')
            shotErrors.value.set(panelId, String(d.error ?? 'ComfyUI could not film it.'))
          if (done || state === 'failed') panelJobState.value.delete(panelId)
          else panelJobState.value.set(panelId, { state, error: (d.error as string) ?? null })
        }
        if (beatId !== undefined) {
          if (done) beatJobState.value.delete(beatId)
          else beatJobState.value.set(beatId, { state, error: (d.error as string) ?? null })
        }
      } else if (event === 'job_progress') {
        if (panelId !== undefined) {
          panelJobState.value.set(panelId, {
            state: 'running',
            error: null,
            value: d.value as number,
            max: d.max as number,
          })
        }
        if (beatId !== undefined) {
          beatJobState.value.set(beatId, {
            state: 'running',
            error: null,
            value: d.value as number,
            max: d.max as number,
          })
        }
      }
      // job_outputs: ignored -- the storyboard channel's beat_images_changed
      // event is what carries the panel-scoped refresh.
    })
  }

  return {
    // state
    list,
    tree,
    loading,
    error,
    downstream,
    dismissDownstream,
    downstreamPromptsFor,
    selectedSceneId,
    selectedPanelId,
    openScene,
    showScene,
    jobToPanel,
    jobToBeat,
    panelJobState,
    beatJobState,
    synthesis,
    compile,
    story,
    templates,
    // getters
    selectedScene,
    selectedPanel,
    subjectsById,
    panelById,
    keeperImage,
    firstBeatKeeper,
    panelJobBadge,
    findBeat,
    // actions
    listLoading,
    listError,
    selectPanel,
    loadList,
    load,
    refresh,
    create,
    remove,
    patchStoryboardFields,
    patchPanelFields,
    patchSceneFields,
    addScene,
    addPanel,
    removeScene,
    mergeScenes,
    removePanel,
    removePanelVideo,
    importText,
    synthesize,
    generate,
    matchFraming,
    filmUpdate,
    filmExport,
    shotErrors,
    shotStatus,
    updateFilm,
    filmShot,
    keepTake,
    chooseTake,
    setJoin,
    exportFilm,
    setOrder,
    deleteWithUndo,
    joinScene,
    shotNumbers,
    joiningSceneId,
    cancelAll,
    selectImage,
    refreshActiveJobs,
    addSubject,
    patchSubjectFields,
    removeSubject,
    composeStory,
    rewriteForward,
    rewriteShot,
    rebuildShots,
    followStory,
    undoStory,
    askFirst,
    handBack,
    undoRewrite,
    rewriteResult,
    loadTemplates,
    addBeat,
    moveBeat,
    patchBeatFields,
    removeBeat,
    attachWs,
  }
})
