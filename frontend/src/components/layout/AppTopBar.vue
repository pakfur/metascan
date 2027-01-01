<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { useStoryboardStore } from '../../stores/storyboard'
import { useTrainingStore } from '../../stores/training'
import ActivityPill from '../background/ActivityPill.vue'
import GpuPill from '../gpu/GpuPill.vue'
import LibrarySwitcher from './LibrarySwitcher.vue'

// The bar over every desktop page. A page puts its own buttons in it by
// teleporting them to #page-actions.
const route = useRoute()
const router = useRouter()
const storyboards = useStoryboardStore()
const training = useTrainingStore()

const onStoryboards = computed(() => route.name === 'storyboard')
const boardId = computed(() => {
  const raw = onStoryboards.value ? route.params.id : ''
  return raw ? Number(raw) : null
})
const boardName = computed(() =>
  storyboards.tree?.id === boardId.value ? storyboards.tree?.name : null,
)

// The Storyboards tab goes back to where the user was; on a storyboard page
// already, it goes to the list.
const lastStoryboardPage = ref('/storyboard')
watch(
  () => route.fullPath,
  (path) => {
    if (onStoryboards.value) lastStoryboardPage.value = path
  },
  { immediate: true },
)

const menuOpen = ref(false)
const switcher = ref<HTMLElement | null>(null)

function toggleMenu() {
  menuOpen.value = !menuOpen.value
  if (menuOpen.value) void storyboards.loadList()
}

function go(to: Parameters<typeof router.push>[0]) {
  menuOpen.value = false
  void router.push(to)
}

function onDocClick(e: MouseEvent) {
  if (!switcher.value?.contains(e.target as Node)) menuOpen.value = false
}
function onKey(e: KeyboardEvent) {
  if (e.key === 'Escape') menuOpen.value = false
}
onMounted(() => {
  document.addEventListener('mousedown', onDocClick)
  document.addEventListener('keydown', onKey)
})
onBeforeUnmount(() => {
  document.removeEventListener('mousedown', onDocClick)
  document.removeEventListener('keydown', onKey)
})
</script>

<template>
  <header class="top-bar">
    <LibrarySwitcher />
    <nav class="tabs" aria-label="Main">
      <RouterLink to="/" class="tab" :class="{ on: !onStoryboards }">Library</RouterLink>
      <RouterLink
        :to="onStoryboards ? '/storyboard' : lastStoryboardPage"
        class="tab"
        :class="{ on: onStoryboards }"
      >
        Storyboards
      </RouterLink>
    </nav>

    <div v-if="boardId !== null" class="crumb">
      <RouterLink to="/storyboard" class="all">All storyboards</RouterLink>
      <span class="slash" aria-hidden="true">/</span>
      <div ref="switcher" class="switcher">
        <button
          type="button"
          class="board-name"
          title="Switch storyboard"
          aria-haspopup="menu"
          :aria-expanded="menuOpen"
          data-testid="board-switcher"
          @click="toggleMenu"
        >
          <span>{{ boardName ?? 'Storyboard' }}</span>
          <i class="pi pi-chevron-down" />
        </button>
        <div v-if="menuOpen" class="menu" role="menu">
          <button
            v-for="b in storyboards.list"
            :key="b.id"
            type="button"
            class="item"
            :class="{ current: b.id === boardId }"
            role="menuitem"
            @click="go({ name: 'storyboard', params: { id: b.id } })"
          >
            <span>{{ b.name }}</span>
            <i v-if="b.id === boardId" class="pi pi-check" />
          </button>
          <button
            type="button"
            class="item new"
            role="menuitem"
            @click="go({ path: '/storyboard', query: { new: '1' } })"
          >
            <span>New storyboard…</span>
          </button>
        </div>
      </div>
    </div>

    <span class="grow" />
    <button
      v-if="training.chipText"
      type="button"
      class="training-chip"
      data-testid="training-chip"
      title="GPU busy: training. Generation, tagging, chat and search wait; browsing and rating still work. Click to open the training window."
      @click="training.openWindow()"
    >
      {{ training.chipText }}
    </button>
    <GpuPill />
    <ActivityPill />
    <div id="page-actions" class="page-actions" />
  </header>
</template>

<style scoped>
.top-bar {
  display: flex;
  align-items: center;
  gap: 12px;
  height: 46px;
  flex: none;
  padding: 0 12px;
  border-bottom: 1px solid var(--surface-border);
  background: var(--surface-section);
}

.tabs {
  display: flex;
  align-self: stretch;
  flex: none;
}

.tab {
  display: flex;
  align-items: center;
  padding: 0 12px;
  border-bottom: 2px solid transparent;
  color: var(--text-color-secondary);
  font-size: 14px;
  font-weight: 600;
  text-decoration: none;
}

.tab:hover {
  color: var(--text-color);
}

.tab.on {
  color: var(--text-color);
  border-color: var(--primary-color);
}

.crumb {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  padding-left: 12px;
  border-left: 1px solid var(--surface-border);
  font-size: 13px;
}

.all {
  flex: none;
  color: var(--text-color-secondary);
  text-decoration: none;
}

.all:hover {
  color: var(--text-color);
}

.slash {
  color: var(--text-color-secondary);
}

.switcher {
  position: relative;
  min-width: 0;
}

.board-name {
  display: flex;
  align-items: center;
  gap: 6px;
  max-width: min(360px, 100%);
  padding: 4px 8px;
  border: none;
  border-radius: 6px;
  background: none;
  color: var(--text-color);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
}

.board-name:hover,
.board-name[aria-expanded='true'] {
  background: var(--surface-hover);
}

.board-name span,
.item span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.board-name .pi {
  font-size: 10px;
  color: var(--text-color-secondary);
}

.menu {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  z-index: 900;
  width: 280px;
  max-height: 60vh;
  overflow-y: auto;
  padding: 4px;
  border: 1px solid var(--surface-border);
  border-radius: 8px;
  background: var(--surface-card);
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.15);
}

.item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  padding: 7px 10px;
  border: none;
  border-radius: 6px;
  background: none;
  color: var(--text-color);
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}

.item:hover {
  background: var(--surface-hover);
}

.item.current {
  font-weight: 600;
}

.item .pi {
  font-size: 12px;
  color: var(--primary-color);
}

.item.new {
  color: var(--primary-color);
}

.grow {
  flex: 1;
}

.training-chip {
  flex-shrink: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  background: #1f3550;
  color: #cde;
  border: none;
  border-radius: 12px;
  padding: 3px 10px;
  font-size: 12px;
  cursor: pointer;
}

.training-chip:hover {
  filter: brightness(1.15);
}

.page-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex: none;
}

.page-actions:empty {
  display: none;
}
</style>
