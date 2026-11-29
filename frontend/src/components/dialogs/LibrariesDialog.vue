<script setup lang="ts">
import { nextTick, onMounted, ref } from 'vue'
import { useLibrariesStore } from '../../stores/libraries'
import { useToast } from '../../composables/useToast'
import type { LibraryRecord } from '../../api/libraries'

// Manage libraries: add (optionally opening it), rename, switch, remove.
// Removing deletes the library's data folder (ratings, folders, thumbnails,
// index) after a confirmation; media files are never deleted.
const props = defineProps<{ startNew?: boolean }>()
const emit = defineEmits<{ close: [] }>()

const store = useLibrariesStore()
const toast = useToast()

const newName = ref('')
const openAfterCreate = ref(true)
const newInput = ref<HTMLInputElement | null>(null)
const editingId = ref<string | null>(null)
const editName = ref('')
const confirmRemove = ref<LibraryRecord | null>(null)
const working = ref(false)
const error = ref('')

onMounted(async () => {
  await store.load().catch(() => {})
  if (props.startNew) {
    await nextTick()
    newInput.value?.focus()
  }
})

function fail(e: unknown, fallback: string) {
  error.value = e instanceof Error ? e.message : fallback
}

async function create() {
  const name = newName.value.trim()
  if (!name || working.value) return
  working.value = true
  error.value = ''
  try {
    await store.create(name, openAfterCreate.value)
    newName.value = ''
    toast.show(`Library "${name}" created`)
  } catch (e) {
    fail(e, 'Could not create the library')
  } finally {
    working.value = false
  }
}

function startRename(lib: LibraryRecord) {
  editingId.value = lib.id
  editName.value = lib.name
  error.value = ''
}

async function commitRename(lib: LibraryRecord) {
  const name = editName.value.trim()
  if (!name || name === lib.name) {
    editingId.value = null
    return
  }
  working.value = true
  error.value = ''
  try {
    await store.rename(lib.id, name)
    editingId.value = null
    toast.show('Library renamed')
  } catch (e) {
    fail(e, 'Could not rename the library')
  } finally {
    working.value = false
  }
}

async function switchTo(lib: LibraryRecord) {
  working.value = true
  error.value = ''
  try {
    await store.switchTo(lib.id)
  } catch (e) {
    fail(e, 'Could not switch library')
  } finally {
    working.value = false
  }
}

async function doRemove() {
  const lib = confirmRemove.value
  if (!lib) return
  working.value = true
  error.value = ''
  try {
    const kept = await store.remove(lib.id)
    confirmRemove.value = null
    toast.show(
      kept.length
        ? `Library "${lib.name}" removed; media folders kept in ${lib.path}`
        : `Library "${lib.name}" removed`,
      'success',
      kept.length ? 6000 : 2200,
    )
  } catch (e) {
    confirmRemove.value = null
    fail(e, 'Could not remove the library')
  } finally {
    working.value = false
  }
}

function onBackdrop(e: MouseEvent) {
  if (e.target === e.currentTarget && !working.value) emit('close')
}
</script>

<template>
  <div class="dialog-overlay" @click="onBackdrop">
    <div class="dialog" style="width: 560px" data-testid="libraries-dialog">
      <div class="dhead">
        <div class="dt"><i class="pi pi-database" /> Libraries</div>
        <button class="dclose" aria-label="Close" @click="emit('close')">
          <i class="pi pi-times" />
        </button>
      </div>

      <div class="dbody">
        <ul class="lib-list">
          <li v-for="lib in store.libraries" :key="lib.id" class="lib-row">
            <div class="lib-main">
              <template v-if="editingId === lib.id">
                <input
                  v-model="editName"
                  class="dinput"
                  maxlength="64"
                  :disabled="working"
                  @keydown.enter="commitRename(lib)"
                  @keydown.escape="editingId = null"
                />
              </template>
              <template v-else>
                <span class="lib-title">
                  {{ lib.name }}
                  <span v-if="lib.id === store.activeId" class="lib-badge">Open</span>
                </span>
                <span class="lib-path" :title="lib.path">{{ lib.path }}</span>
              </template>
            </div>
            <div class="lib-actions">
              <template v-if="editingId === lib.id">
                <button class="btn btn-primary" :disabled="working" @click="commitRename(lib)">
                  Save
                </button>
                <button class="btn btn-secondary" :disabled="working" @click="editingId = null">
                  Cancel
                </button>
              </template>
              <template v-else>
                <button
                  v-if="lib.id !== store.activeId"
                  class="btn btn-secondary"
                  :disabled="working"
                  @click="switchTo(lib)"
                >
                  Open
                </button>
                <button
                  class="icon-btn"
                  :disabled="working"
                  title="Rename"
                  aria-label="Rename"
                  @click="startRename(lib)"
                >
                  <i class="pi pi-pencil" />
                </button>
                <button
                  class="icon-btn danger"
                  :disabled="working || lib.id === store.activeId || store.libraries.length < 2"
                  :title="lib.id === store.activeId ? 'Open another library to remove this one' : 'Remove'"
                  aria-label="Remove"
                  @click="confirmRemove = lib"
                >
                  <i class="pi pi-trash" />
                </button>
              </template>
            </div>
          </li>
        </ul>

        <div class="dfield">
          <label class="dlabel">New library</label>
          <div class="new-row">
            <input
              ref="newInput"
              v-model="newName"
              class="dinput"
              maxlength="64"
              placeholder="Library name"
              :disabled="working"
              @keydown.enter="create"
            />
            <button class="btn btn-primary" :disabled="!newName.trim() || working" @click="create">
              Create
            </button>
          </div>
          <label class="check">
            <input v-model="openAfterCreate" type="checkbox" /> Open it now
          </label>
          <span class="hint">
            A new library starts from the global settings, with no folders.
            Choose its Library Folder in Configuration → Directories.
          </span>
        </div>

        <div v-if="error" class="err">{{ error }}</div>

        <div v-if="confirmRemove" class="confirm">
          <p>
            Remove the library <strong>{{ confirmRemove.name }}</strong>?
          </p>
          <p>
            This deletes its data folder — ratings, categories, folders, thumbnails,
            the similarity index, taste and training data — and cannot be undone.
            Your media files are not deleted, and folders holding media
            (upscale originals, generated output) are kept.
          </p>
          <p class="lib-path">{{ confirmRemove.path }}</p>
          <div class="actions">
            <button class="btn btn-secondary" :disabled="working" @click="confirmRemove = null">
              Cancel
            </button>
            <button class="btn btn-danger" :disabled="working" @click="doRemove">
              Remove library
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.dialog-overlay {
  position: fixed;
  inset: 0;
  z-index: 1000;
  background: rgba(0, 0, 0, 0.3);
  display: flex;
  align-items: center;
  justify-content: center;
}
.dialog {
  max-width: calc(100vw - 32px);
  max-height: 86vh;
  overflow: hidden;
  background: var(--surface-card);
  border: 1px solid var(--surface-border);
  border-radius: 8px;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.15);
  display: flex;
  flex-direction: column;
}
.dhead {
  padding: 12px 18px;
  border-bottom: 1px solid var(--surface-border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  background: var(--surface-section);
}
.dt {
  font-size: 15px;
  font-weight: 700;
  display: flex;
  gap: 8px;
  align-items: center;
}
.dt .pi {
  color: var(--primary-color);
}
.dclose,
.icon-btn {
  background: none;
  border: none;
  cursor: pointer;
  color: var(--text-color-secondary);
  padding: 6px;
  border-radius: 4px;
}
.dclose:hover,
.icon-btn:hover:not(:disabled) {
  background: var(--surface-hover);
  color: var(--text-color);
}
.icon-btn:disabled {
  opacity: 0.35;
  cursor: default;
}
.icon-btn.danger:hover:not(:disabled) {
  color: #e05555;
}
.dbody {
  padding: 18px;
  display: flex;
  flex-direction: column;
  gap: 16px;
  overflow-y: auto;
}
.lib-list {
  list-style: none;
  margin: 0;
  padding: 0;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
}
.lib-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
}
.lib-row + .lib-row {
  border-top: 1px solid var(--surface-border);
}
.lib-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.lib-title {
  font-weight: 600;
  font-size: 14px;
  display: flex;
  align-items: center;
  gap: 6px;
}
.lib-badge {
  font-size: 11px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 8px;
  background: var(--primary-color);
  color: var(--primary-contrast-color, #fff);
}
.lib-path {
  font-size: 12px;
  color: var(--text-color-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  word-break: break-all;
}
.lib-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}
.dfield {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.dlabel {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-color-secondary);
}
.new-row {
  display: flex;
  gap: 8px;
}
.dinput {
  flex: 1;
  min-width: 0;
  padding: 6px 10px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-ground);
  color: var(--text-color);
  font-size: 14px;
}
.check {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
}
.hint {
  font-size: 12px;
  color: var(--text-color-secondary);
}
.err {
  color: #e05555;
  font-size: 13px;
}
.confirm {
  border: 1px solid #e05555;
  border-radius: 6px;
  padding: 10px 12px;
  font-size: 13px;
}
.confirm p {
  margin: 0 0 8px;
}
.actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
.btn {
  padding: 5px 12px;
  border-radius: 6px;
  border: 1px solid var(--surface-border);
  font-size: 13px;
  cursor: pointer;
}
.btn:disabled {
  opacity: 0.5;
  cursor: default;
}
.btn-primary {
  background: var(--primary-color);
  border-color: var(--primary-color);
  color: var(--primary-contrast-color, #fff);
}
.btn-secondary {
  background: var(--surface-card);
  color: var(--text-color);
}
.btn-danger {
  background: #c94444;
  border-color: #c94444;
  color: #fff;
}
</style>
