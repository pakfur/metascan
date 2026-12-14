<script setup lang="ts">
import { computed } from 'vue'
import type { MenuItem } from 'primevue/menuitem'
import { useFilterStore, type ViewPreset } from '../../stores/filters'
import { useMediaStore } from '../../stores/media'
import { useSettingsStore, type ThumbnailSize } from '../../stores/settings'
import { useSearchStore } from '../../stores/search'
import { useTasteStore } from '../../stores/taste'

const emit = defineEmits<{
  slideshow: []
}>()

const filterStore = useFilterStore()
const mediaStore = useMediaStore()
const settingsStore = useSettingsStore()
const searchStore = useSearchStore()
const tasteStore = useTasteStore()

const sizes: { value: ThumbnailSize; label: string }[] = [
  { value: 'small', label: 'S' },
  { value: 'medium', label: 'M' },
  { value: 'large', label: 'L' },
]

const sortOptions = computed(() => {
  const base = [
    { label: 'Date Added', value: 'date_added' },
    { label: 'Date Modified', value: 'date_modified' },
    { label: 'Name', value: 'file_name' },
  ]
  // Relevance only means something while a similarity search has scores;
  // keep it listed if it's the current selection so the <select> stays valid.
  const opts = [...base]
  // Same for Taste: listed once a scorer has produced scores.
  if (tasteStore.hasScores || mediaStore.sortOrder === 'taste') {
    opts.push({ label: 'Taste', value: 'taste' })
  }
  if (searchStore.similarityActive || mediaStore.sortOrder === 'relevance') {
    return [{ label: 'Relevance', value: 'relevance' }, ...opts]
  }
  return opts
})

function isActive(view: ViewPreset) {
  return filterStore.activeView === view
}

const menuItems = computed<MenuItem[]>(() => {
  const mk = (label: string, view: ViewPreset, icon: string): MenuItem => ({
    label,
    icon,
    class: isActive(view) ? 'view-item-active' : undefined,
    command: () => filterStore.setView(view),
  })
  return [
    mk('Home', 'home', 'pi pi-home'),
    mk('Video', 'video', 'pi pi-video'),
    mk('Images', 'images', 'pi pi-image'),
    mk('Favorites', 'favorites', 'pi pi-heart'),
  ]
})
</script>

<template>
  <Menubar :model="menuItems" class="view-menubar">
    <template #end>
      <div class="menubar-end">
        <div class="size-presets">
          <button
            v-for="s in sizes"
            :key="s.value"
            :class="['size-btn', { active: settingsStore.thumbnailSizeLabel === s.value }]"
            @click="settingsStore.setThumbnailSize(s.value)"
          >
            {{ s.label }}
          </button>
        </div>

        <div class="select-group">
          <div class="mode-toggle" role="group" aria-label="Grid mode">
            <button
              type="button"
              :class="['size-btn', { active: !mediaStore.selectMode }]"
              :aria-pressed="!mediaStore.selectMode"
              title="Default mode"
              @click="mediaStore.setSelectMode(false)"
            >
              Default
            </button>
            <button
              type="button"
              :class="['size-btn', { active: mediaStore.selectMode }]"
              :aria-pressed="mediaStore.selectMode"
              title="Select mode: pick several items to act on"
              data-testid="select-mode-toggle"
              @click="mediaStore.setSelectMode(true)"
            >
              Select
            </button>
          </div>
        </div>

        <div class="right-group">
          <select
            class="sort-select"
            :value="mediaStore.sortOrder"
            @change="mediaStore.setSortOrder(($event.target as HTMLSelectElement).value)"
          >
            <option v-for="opt in sortOptions" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>

          <button
            type="button"
            class="hidden-toggle-btn"
            :class="{ active: mediaStore.showHidden }"
            :aria-pressed="mediaStore.showHidden"
            title="Show hidden media"
            @click="mediaStore.toggleShowHidden()"
          >
            <i class="pi pi-eye-slash" />
            Show hidden
          </button>

          <Button
            label="Slideshow"
            icon="pi pi-play"
            severity="secondary"
            size="small"
            @click="emit('slideshow')"
          />

          <span class="media-count">{{ mediaStore.displayedMedia.length }} items</span>
        </div>
      </div>
    </template>
  </Menubar>
</template>

<style scoped>
.view-menubar {
  border-radius: 0;
  border-left: none;
  border-right: none;
  border-top: none;
}

.menubar-end {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px 16px;
  padding-left: 24px;
}

.size-presets {
  display: flex;
  gap: 2px;
  background: var(--surface-ground);
  border-radius: 6px;
  overflow: hidden;
}

.size-btn {
  padding: 4px 12px;
  border: none;
  background: transparent;
  color: var(--text-color);
  cursor: pointer;
  font-size: 13px;
  font-weight: 600;
}

.size-btn.active {
  background: var(--primary-color);
  color: #fff;
}

.select-group {
  display: flex;
  align-items: center;
  gap: 8px;
}

.mode-toggle {
  display: flex;
  gap: 2px;
  background: var(--surface-ground);
  border-radius: 6px;
  overflow: hidden;
}

.right-group {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 12px;
}

.sort-select {
  padding: 4px 8px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font-size: 13px;
}

.media-count {
  font-size: 13px;
  color: var(--text-color-secondary);
  white-space: nowrap;
}

.hidden-toggle-btn {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color-secondary);
  cursor: pointer;
  font-size: 13px;
  white-space: nowrap;
}

.hidden-toggle-btn.active {
  background: var(--primary-color);
  border-color: var(--primary-color);
  color: #fff;
}
</style>

<style>
/* The end slot may wrap its groups (Select mode adds a few buttons). */
.view-menubar .p-menubar-end {
  flex: 1;
  min-width: 0;
}

.view-menubar .view-item-active > .p-menubar-item-content {
  background: var(--primary-color);
  color: #fff;
}

.view-menubar .view-item-active > .p-menubar-item-content .p-menubar-item-icon,
.view-menubar .view-item-active > .p-menubar-item-content .p-menubar-item-label {
  color: #fff;
}
</style>
