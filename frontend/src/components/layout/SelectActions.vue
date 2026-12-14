<script setup lang="ts">
// Select mode's actions, beside the scope's item count (the Default |
// Select toggle itself is in ViewMenubar). Select All / Clear act on the
// items the filters show; Delete on every selected item, shown or not.
import { computed, ref } from 'vue'
import { useMediaStore } from '../../stores/media'
import { useToast } from '../../composables/useToast'

const mediaStore = useMediaStore()
const toast = useToast()

// Select mode: how many selected items the current filters show, and how
// many are selected in all (Delete acts on all of them).
const selectedTotal = computed(() => mediaStore.selectedPaths.size)
const selectedInView = computed(() => {
  const sel = mediaStore.selectedPaths
  if (sel.size === 0) return 0
  let n = 0
  for (const m of mediaStore.scopedMedia) if (sel.has(m.file_path)) n++
  return n
})
const deleting = ref(false)

function plural(n: number, word = 'item'): string {
  return `${n} ${word}${n === 1 ? '' : 's'}`
}

async function deleteSelected() {
  const total = selectedTotal.value
  if (total === 0 || deleting.value) return
  const hidden = total - selectedInView.value
  const lines = [
    `Delete ${plural(total, 'selected item')}?`,
    '',
    'The files are moved to the trash and removed from the library. Their grades and categories are kept for training.',
  ]
  if (hidden > 0) {
    lines.push(
      '',
      `${plural(hidden)} of them ${hidden === 1 ? 'is' : 'are'} not shown by the current filters.`,
    )
  }
  if (!confirm(lines.join('\n'))) return
  deleting.value = true
  try {
    const { deleted, failed } = await mediaStore.deleteSelected()
    if (failed > 0) {
      toast.show(
        `Deleted ${plural(deleted)}; ${plural(failed)} could not be deleted and ${failed === 1 ? 'stays' : 'stay'} selected`,
        'warn',
        5000,
      )
    } else {
      toast.show(`Deleted ${plural(deleted)}`)
    }
  } catch (e) {
    toast.show(`Delete failed: ${e instanceof Error ? e.message : String(e)}`, 'warn', 5000)
  } finally {
    deleting.value = false
  }
}

</script>

<template>
  <div v-if="mediaStore.selectMode" class="select-actions">
    <button
      type="button"
      class="select-btn"
      title="Select every item the current filters show"
      @click="mediaStore.selectAllInView()"
    >
      Select All
    </button>
    <button
      type="button"
      class="select-btn"
      title="Unselect every item the current filters show"
      :disabled="selectedInView === 0"
      @click="mediaStore.clearSelectionInView()"
    >
      Clear
    </button>
    <button
      type="button"
      class="select-btn danger"
      :disabled="selectedTotal === 0 || deleting"
      @click="deleteSelected"
    >
      <i class="pi pi-trash" />
      Delete
    </button>
    <span class="selected-count" :title="`${selectedTotal} selected in all`">
      {{ selectedInView }} selected<template v-if="selectedTotal !== selectedInView">
        ({{ selectedTotal }} in all)</template>
    </span>
  </div>
</template>

<style scoped>
.select-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-left: 12px;
}

.select-btn {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  cursor: pointer;
  font-size: 13px;
  white-space: nowrap;
}

.select-btn:disabled {
  opacity: 0.45;
  cursor: default;
}

.select-btn.danger:not(:disabled) {
  color: var(--danger-color, #ef4444);
  border-color: color-mix(in srgb, var(--danger-color, #ef4444) 50%, transparent);
}

.selected-count {
  font-size: 13px;
  color: var(--text-color-secondary);
  white-space: nowrap;
}
</style>
