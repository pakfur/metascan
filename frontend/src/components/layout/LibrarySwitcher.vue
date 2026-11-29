<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useLibrariesStore } from '../../stores/libraries'
import { useToast } from '../../composables/useToast'
import LibrariesDialog from '../dialogs/LibrariesDialog.vue'

// The library picker on the main screen: the open library's name, a menu to
// switch to another, and the dialog to add, rename and remove libraries.
const store = useLibrariesStore()
const toast = useToast()

const open = ref(false)
const manageOpen = ref(false)
const manageStartNew = ref(false)
const root = ref<HTMLElement | null>(null)

const label = computed(() => store.active?.name ?? 'Library')

function toggle() {
  open.value = !open.value
  if (open.value) void store.load().catch(() => {})
}

async function pick(id: string) {
  open.value = false
  if (id === store.activeId) return
  try {
    await store.switchTo(id)
  } catch (e) {
    toast.show(e instanceof Error ? e.message : 'Could not switch library', 'warn', 6000)
  }
}

function manage(startNew: boolean) {
  open.value = false
  manageStartNew.value = startNew
  manageOpen.value = true
}

function onDocClick(e: MouseEvent) {
  if (open.value && root.value && !root.value.contains(e.target as Node)) {
    open.value = false
  }
}

onMounted(() => {
  document.addEventListener('mousedown', onDocClick)
  void store.load().catch((e) => console.warn('Failed to load libraries', e))
})
onBeforeUnmount(() => document.removeEventListener('mousedown', onDocClick))
</script>

<template>
  <div ref="root" class="library-switcher">
    <button
      class="lib-button"
      data-testid="library-switcher"
      :disabled="store.switching"
      :title="store.active ? `Library: ${store.active.name}` : 'Libraries'"
      @click="toggle"
    >
      <i :class="store.switching ? 'pi pi-spin pi-spinner' : 'pi pi-database'" />
      <span class="lib-name">{{ store.switching ? 'Switching…' : label }}</span>
      <i class="pi pi-chevron-down chev" />
    </button>
    <div v-if="open" class="lib-menu" role="menu">
      <div class="lib-menu-title">Libraries</div>
      <button
        v-for="lib in store.libraries"
        :key="lib.id"
        class="lib-item"
        :class="{ active: lib.id === store.activeId }"
        role="menuitem"
        @click="pick(lib.id)"
      >
        <i :class="lib.id === store.activeId ? 'pi pi-check' : 'pi pi-blank'" />
        <span class="lib-item-name">{{ lib.name }}</span>
      </button>
      <div v-if="store.busy.length" class="lib-busy">
        Busy: switching waits until the running work finishes.
      </div>
      <div class="lib-sep" />
      <button class="lib-item" role="menuitem" @click="manage(true)">
        <i class="pi pi-plus" /> <span>New library…</span>
      </button>
      <button class="lib-item" role="menuitem" @click="manage(false)">
        <i class="pi pi-cog" /> <span>Manage libraries…</span>
      </button>
    </div>
    <LibrariesDialog
      v-if="manageOpen"
      :start-new="manageStartNew"
      @close="manageOpen = false"
    />
  </div>
</template>

<style scoped>
.library-switcher {
  position: relative;
  flex-shrink: 0;
}
.lib-button {
  display: flex;
  align-items: center;
  gap: 6px;
  max-width: 220px;
  padding: 4px 10px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font-size: 13px;
  cursor: pointer;
}
.lib-button:hover:not(:disabled) {
  background: var(--surface-hover);
}
.lib-button:disabled {
  opacity: 0.7;
  cursor: progress;
}
.lib-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 600;
}
.chev {
  font-size: 10px;
  color: var(--text-color-secondary);
}
.lib-menu {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  z-index: 900;
  min-width: 220px;
  max-width: 320px;
  padding: 4px;
  background: var(--surface-card);
  border: 1px solid var(--surface-border);
  border-radius: 8px;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.15);
}
.lib-menu-title {
  padding: 6px 10px 4px;
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--text-color-secondary);
}
.lib-item {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 6px 10px;
  border: none;
  border-radius: 6px;
  background: none;
  color: var(--text-color);
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}
.lib-item:hover {
  background: var(--surface-hover);
}
.lib-item.active {
  font-weight: 600;
}
.lib-item-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.lib-item .pi {
  width: 14px;
  font-size: 12px;
  color: var(--primary-color);
}
.lib-busy {
  padding: 4px 10px;
  font-size: 12px;
  color: var(--text-color-secondary);
}
.lib-sep {
  height: 1px;
  margin: 4px 0;
  background: var(--surface-border);
}
</style>
