<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import Menu from 'primevue/menu'
import type { MenuItem } from 'primevue/menuitem'
import { useFilmStore } from '../../stores/film'
import { useStoryboardStore } from '../../stores/storyboard'
import type { Panel, Scene } from '../../types/storyboard'
import DeleteImagesDialog from './DeleteImagesDialog.vue'
import SceneEditDialog from './SceneEditDialog.vue'
import StateDot from './StateDot.vue'

const store = useStoryboardStore()
const film = useFilmStore()
const root = ref<HTMLElement | null>(null)
const scenes = computed(() => store.tree?.scenes ?? [])

const place = (s: Scene) => [s.location, s.time_of_day?.toLowerCase()].filter(Boolean).join(', ')

function sceneNote(s: Scene): { mark: string; text: string } | null {
  if (s.template_problems.length) return { mark: '!', text: s.template_problems.join('\n') }
  if (s.outline_stale) return { mark: '↻', text: 'The story changed since this scene was written' }
  if (s.rewrite_due)
    return { mark: '↻', text: 'You changed this scene; its shots do not follow yet (⋯)' }
  return null
}

// ---- order -----------------------------------------------------------------
type Order = { id: number; panel_ids: number[] }[]
const order = (): Order =>
  scenes.value.map((s) => ({ id: s.id, panel_ids: s.panels.map((p) => p.id) }))

function apply(next: Order): void {
  if (JSON.stringify(next) !== JSON.stringify(order())) void store.setOrder(next)
}

/** `before` null: last. */
function putShot(id: number, sceneId: number, before: number | null): void {
  if (id === before) return
  const next = order().map((s) => ({ ...s, panel_ids: s.panel_ids.filter((p) => p !== id) }))
  const ids = next.find((s) => s.id === sceneId)?.panel_ids
  if (!ids) return
  ids.splice(before === null ? ids.length : ids.indexOf(before), 0, id)
  apply(next)
}
function putScene(id: number, before: number | null): void {
  if (id === before) return
  const next = order()
  const [scene] = next.splice(
    next.findIndex((s) => s.id === id),
    1,
  )
  next.splice(before === null ? next.length : next.findIndex((s) => s.id === before), 0, scene)
  apply(next)
}

type Dragged = { kind: 'shot' | 'scene'; id: number }
const dragged = ref<Dragged | null>(null)
const over = ref<string | null>(null)

function onDragStart(e: DragEvent, item: Dragged): void {
  dragged.value = item
  e.dataTransfer?.setData('text/plain', '')
  if (e.dataTransfer) e.dataTransfer.effectAllowed = 'move'
}
function onDragEnd(): void {
  dragged.value = null
  over.value = null
}
/** Where things can be let go: a row (before it), a scene's name (first in it;
 * for a scene, before it) or an add button (last). */
function onDragOver(e: DragEvent, kinds: Dragged['kind'][], key: string): void {
  if (!dragged.value || !kinds.includes(dragged.value.kind)) return
  e.preventDefault()
  over.value = key
}
function onDrop(e: DragEvent, shot: (id: number) => void, scene: (id: number) => void): void {
  const item = dragged.value
  onDragEnd()
  if (!item) return
  e.preventDefault()
  if (item.kind === 'shot') shot(item.id)
  else scene(item.id)
}

// Alt + up or down does the same from the keyboard.
function moveShot(p: Panel, scene: Scene, by: 1 | -1): void {
  const at = scene.panels.findIndex((q) => q.id === p.id)
  const s = scenes.value.findIndex((q) => q.id === scene.id)
  const other = scenes.value[s + by]
  if (at + by >= 0 && at + by < scene.panels.length)
    putShot(p.id, scene.id, scene.panels[by < 0 ? at - 1 : at + 2]?.id ?? null)
  else if (other) putShot(p.id, other.id, by < 0 ? null : (other.panels[0]?.id ?? null))
  else return
  keepFocus(`shot-${p.id}`)
}
function moveScene(scene: Scene, by: 1 | -1): void {
  const at = scenes.value.findIndex((s) => s.id === scene.id)
  if (at + by < 0 || at + by >= scenes.value.length) return
  putScene(scene.id, scenes.value[by < 0 ? at - 1 : at + 2]?.id ?? null)
  keepFocus(`scene-${scene.id}`)
}
const row = (key: string) => root.value?.querySelector<HTMLElement>(`[data-row="${key}"]`)
function keepFocus(key: string): void {
  void nextTick(() => row(key)?.focus())
}

function onShotKey(e: KeyboardEvent, p: Panel, scene: Scene): void {
  if (e.key === 'Enter') film.pick(p.id)
  else if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
    const by = e.key === 'ArrowUp' ? -1 : 1
    if (e.altKey) moveShot(p, scene, by)
    else {
      film.step(by)
      keepFocus(`shot-${store.selectedPanelId}`)
    }
  } else return
  e.preventDefault()
}
function onSceneKey(e: KeyboardEvent, scene: Scene): void {
  if (!e.altKey || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown')) return
  e.preventDefault()
  moveScene(scene, e.key === 'ArrowUp' ? -1 : 1)
}

watch(
  () => store.selectedPanelId,
  (id) => void nextTick(() => row(`shot-${id}`)?.scrollIntoView({ block: 'nearest' })),
  { immediate: true },
)

// ---- add and delete --------------------------------------------------------
async function addShot(scene: Scene): Promise<void> {
  await store.addPanel(scene.id)
  await nextTick()
  document.querySelector<HTMLElement>('[data-shot-action] input')?.focus()
}

const generated = (p: Panel) =>
  p.videos.length + p.beats.reduce((n, b) => n + b.images.length, 0)
const sceneGenerated = (s: Scene) => s.panels.reduce((n, p) => n + generated(p), 0)

const deleting = ref<{ title: string; count: number; run: (purge: boolean) => void } | null>(null)

function deleteShot(p: Panel): void {
  if (!generated(p)) {
    store.deleteWithUndo(p.id)
    return
  }
  deleting.value = {
    title: `Delete shot ${store.shotNumbers.get(p.id)}?`,
    count: generated(p),
    run: (purge) => void store.removePanel(p.id, purge),
  }
}
function deleteScene(s: Scene): void {
  if (!sceneGenerated(s)) {
    if (confirm(`Delete scene "${s.name}" and its shots?`)) void store.removeScene(s.id)
    return
  }
  deleting.value = {
    title: `Delete scene "${s.name}"?`,
    count: sceneGenerated(s),
    run: (purge) => void store.removeScene(s.id, purge),
  }
}
function confirmDelete(purge: boolean): void {
  deleting.value?.run(purge)
  deleting.value = null
}

// ---- scenes ----------------------------------------------------------------
const editing = ref<{ scene: Scene | null } | null>(null)
const menu = ref<InstanceType<typeof Menu> | null>(null)
const menuSceneId = ref<number | null>(null)

const menuItems = computed<MenuItem[]>(() => {
  const at = scenes.value.findIndex((s) => s.id === menuSceneId.value)
  const scene = scenes.value[at]
  if (!scene) return []
  const next = scenes.value[at + 1]
  const writing = store.story.running
  const items: MenuItem[] = [
    { label: 'Edit scene', icon: 'pi pi-pencil', command: () => (editing.value = { scene }) },
  ]
  if (scene.panels.length > 0 && !scene.template_id)
    items.push({
      label: "Rewrite this scene's shots",
      icon: 'pi pi-refresh',
      disabled: writing,
      command: () => void store.rewriteForward({ scene_id: scene.id }),
    })
  if (next)
    items.push({
      label: 'Rewrite the scenes after this one',
      icon: 'pi pi-angle-double-down',
      disabled: writing,
      command: () => void store.rewriteForward({ scene_id: scene.id, scenes_after: true }),
    })
  if (scene.plan_version)
    items.push({
      label: scene.plan_version.reason === 'undo' ? 'Redo the rewrite' : 'Undo the last rewrite',
      icon: 'pi pi-undo',
      disabled: writing || store.compile.running,
      command: () => void store.undoRewrite([scene.id]),
    })
  if (next)
    items.push({
      label: 'Merge with next scene',
      icon: 'pi pi-arrow-down',
      disabled: writing,
      command: () => void store.mergeScenes([scene.id, next.id]),
    })
  if (scene.panels.some((p) => p.videos.length > 0))
    items.push({
      label: store.joiningSceneId === scene.id ? 'Exporting…' : 'Export this scene',
      icon: 'pi pi-video',
      disabled: store.joiningSceneId !== null,
      command: () => void store.joinScene(scene.id),
    })
  items.push({
    label: 'Delete scene',
    icon: 'pi pi-trash',
    class: 'sl-menu-danger',
    command: () => deleteScene(scene),
  })
  return items
})
function openMenu(scene: Scene, e: Event): void {
  menuSceneId.value = scene.id
  menu.value?.toggle(e)
}
</script>

<template>
  <nav ref="root" class="story-list" aria-label="Scenes and shots" @dragend="onDragEnd">
    <section v-for="(scene, i) in scenes" :key="scene.id">
      <div
        class="scene"
        :class="{ on: scene.id === store.selectedSceneId, drop: over === `scene-${scene.id}` }"
        draggable="true"
        @dragstart="onDragStart($event, { kind: 'scene', id: scene.id })"
        @dragover="onDragOver($event, ['shot', 'scene'], `scene-${scene.id}`)"
        @drop="
          onDrop(
            $event,
            (id) => putShot(id, scene.id, scene.panels.find((p) => p.id !== id)?.id ?? null),
            (id) => putScene(id, scene.id),
          )
        "
      >
        <div
          class="name"
          role="button"
          tabindex="0"
          :data-row="`scene-${scene.id}`"
          title="Drag, or Alt + up or down, to move the scene"
          aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown"
          @click="scene.panels[0] && film.pick(scene.panels[0].id)"
          @keydown.enter.prevent="scene.panels[0] && film.pick(scene.panels[0].id)"
          @keydown="onSceneKey($event, scene)"
        >
          {{ i + 1 }}. {{ scene.name }}
          <small v-if="place(scene)">{{ place(scene) }}</small>
        </div>
        <span v-if="sceneNote(scene)" class="note" :title="sceneNote(scene)!.text">
          {{ sceneNote(scene)!.mark }}
        </span>
        <button
          type="button"
          class="quiet more"
          :aria-label="`Actions for scene ${i + 1}`"
          title="Scene actions"
          @click="openMenu(scene, $event)"
        >
          ⋯
        </button>
      </div>

      <div
        v-for="p in scene.panels"
        :key="p.id"
        class="shot"
        :class="{ on: p.id === store.selectedPanelId, drop: over === `shot-${p.id}` }"
        draggable="true"
        @dragstart="onDragStart($event, { kind: 'shot', id: p.id })"
        @dragover="onDragOver($event, ['shot'], `shot-${p.id}`)"
        @drop="onDrop($event, (id) => putShot(id, scene.id, p.id), () => {})"
      >
        <div
          class="row"
          role="button"
          tabindex="0"
          :data-row="`shot-${p.id}`"
          :aria-current="p.id === store.selectedPanelId"
          :title="store.shotErrors.get(p.id) ?? store.shotStatus.get(p.id)?.text"
          aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown"
          @click="film.pick(p.id)"
          @keydown="onShotKey($event, p, scene)"
        >
          <span class="number">{{ store.shotNumbers.get(p.id) }}</span>
          <StateDot :state="store.shotStatus.get(p.id)?.state ?? 'not_filmed'" />
          <span class="text">{{ p.action || 'New shot' }}</span>
          <span class="sr">{{ store.shotStatus.get(p.id)?.text }}</span>
        </div>
        <span v-if="store.shotErrors.has(p.id)" class="note bad" aria-hidden="true">!</span>
        <button
          type="button"
          class="quiet del"
          :aria-label="`Delete shot ${store.shotNumbers.get(p.id)}`"
          title="Delete shot"
          @click="deleteShot(p)"
        >
          ×
        </button>
      </div>

      <button
        type="button"
        class="quiet add"
        :class="{ drop: over === `end-${scene.id}` }"
        @click="addShot(scene)"
        @dragover="onDragOver($event, ['shot'], `end-${scene.id}`)"
        @drop="onDrop($event, (id) => putShot(id, scene.id, null), () => {})"
      >
        + Shot
      </button>
    </section>

    <button
      type="button"
      class="quiet add"
      :class="{ drop: over === 'end' }"
      @click="editing = { scene: null }"
      @dragover="onDragOver($event, ['scene'], 'end')"
      @drop="onDrop($event, () => {}, (id) => putScene(id, null))"
    >
      + Scene
    </button>

    <Menu ref="menu" :model="menuItems" :popup="true" />
    <Teleport to="body">
      <SceneEditDialog
        v-if="editing"
        :key="editing.scene?.id ?? 'new'"
        :scene="editing.scene"
        @close="editing = null"
      />
      <DeleteImagesDialog
        v-if="deleting"
        :title="deleting.title"
        message="It has generated clips or pictures. Delete them permanently, or keep them in the library?"
        noun="file"
        :image-count="deleting.count"
        @purge="confirmDelete(true)"
        @keep="confirmDelete(false)"
        @cancel="deleting = null"
      />
    </Teleport>
  </nav>
</template>

<style scoped>
.story-list {
  padding: 10px 8px 30px;
  font-size: 13px;
}

section {
  margin-bottom: 12px;
}

.scene,
.shot {
  position: relative;
  display: flex;
  align-items: flex-start;
  border: 1px solid transparent;
  border-radius: 6px;
}

.scene:hover,
.scene.on,
.shot:hover {
  background: var(--surface-hover);
}

.shot.on {
  border-color: var(--primary-color);
  background: color-mix(in srgb, var(--primary-color) 10%, transparent);
}

.drop {
  box-shadow: 0 -2px 0 var(--primary-color);
}

.name {
  flex: 1;
  min-width: 0;
  padding: 4px 6px;
  font-weight: 700;
  cursor: pointer;
}

.name small {
  display: block;
  overflow: hidden;
  color: var(--text-color-secondary);
  font-size: 12px;
  font-weight: 400;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.row {
  flex: 1;
  display: flex;
  align-items: flex-start;
  gap: 8px;
  min-width: 0;
  padding: 6px;
  cursor: pointer;
}

.number {
  flex: none;
  width: 18px;
  color: var(--text-color-secondary);
  font-variant-numeric: tabular-nums;
  text-align: right;
}

.text {
  display: -webkit-box;
  flex: 1;
  min-width: 0;
  overflow: hidden;
  line-height: 1.35;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}

.sr {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip-path: inset(50%);
}

.note {
  flex: none;
  padding: 5px 2px;
  color: var(--warn);
  font-weight: 700;
}

.note.bad {
  color: var(--danger-color);
}

.quiet {
  border: none;
  border-radius: 5px;
  background: none;
  color: var(--text-color-secondary);
  font: inherit;
  cursor: pointer;
}

.quiet:hover {
  color: var(--primary-color);
}

.more,
.del {
  flex: none;
  padding: 5px 6px;
  opacity: 0;
}

.scene:hover .more,
.scene:focus-within .more,
.shot:hover .del,
.shot:focus-within .del {
  opacity: 1;
}

.add {
  padding: 4px 8px;
}
</style>

<style>
.sl-menu-danger .p-menu-item-label,
.sl-menu-danger .p-menu-item-icon {
  color: var(--danger-color);
}
</style>
