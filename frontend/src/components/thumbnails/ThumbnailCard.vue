<script setup lang="ts">
import { computed, ref, watch, onBeforeUnmount } from 'vue'
import type { Media } from '../../types/media'
import { thumbnailUrl } from '../../api/client'
import { useMediaStore } from '../../stores/media'
import { fileName } from '../../utils/path'
import GradeBadge from './GradeBadge.vue'

const props = withDefaults(
  defineProps<{
    media: Media
    size: number
    selected: boolean
    deferLoad?: boolean
    inFolder?: boolean
    // Select mode: show the round select mark; `checked` fills it.
    selectMode?: boolean
    checked?: boolean
  }>(),
  { deferLoad: false, inFolder: false, selectMode: false, checked: false },
)

const mediaStore = useMediaStore()
const imgEl = ref<HTMLImageElement | null>(null)

// Latch: once we've started loading the thumbnail, keep showing it even if
// the user resumes scrolling. deferLoad only prevents STARTING a new load.
const hasStartedLoading = ref(!props.deferLoad)
watch(
  () => props.deferLoad,
  (defer) => {
    if (!defer) hasStartedLoading.value = true
  },
)

const imgSrc = computed(() =>
  hasStartedLoading.value ? thumbnailUrl(props.media.file_path) : '',
)
const displayName = computed(() => props.media.file_name ?? fileName(props.media.file_path))

onBeforeUnmount(() => {
  // Cancel any in-flight fetch for this thumbnail before the element is
  // removed. Chrome usually cancels on DOM removal, but belt-and-suspenders:
  // clearing src guarantees the connection slot is freed.
  const el = imgEl.value
  if (el) el.removeAttribute('src')
})

// ★ only (the legacy media PATCH): never the grade. The ✓ / ✗ corner badge
// is read-only; grading happens in the viewer (P / X).
function onFavoriteClick(e: MouseEvent) {
  e.stopPropagation()
  mediaStore.toggleFavorite(props.media)
}

function onImgError(e: Event) {
  const img = e.target as HTMLImageElement
  img.style.display = 'none'
}
</script>

<template>
  <div
    class="thumbnail-card"
    :class="{ selected, 'in-folder': inFolder, 'select-mode': selectMode, checked }"
    :style="{ width: size + 'px', height: size + 'px' }"
  >
    <img
      v-if="hasStartedLoading"
      ref="imgEl"
      :src="imgSrc"
      :alt="displayName"
      class="thumb-img"
      loading="lazy"
      @error="onImgError"
    />
    <div v-else class="thumb-placeholder" aria-hidden="true" />

    <!-- The grid owns the press on this mark (toggle, then drag-select);
         dblclick stops here so a quick double toggle never opens the viewer. -->
    <span
      v-if="selectMode"
      class="select-mark"
      :class="{ on: checked }"
      role="checkbox"
      :aria-checked="checked"
      :title="checked ? 'Selected' : 'Not selected'"
      @dblclick.stop
    >
      <i v-if="checked" class="pi pi-check" />
    </span>

    <button
      class="fav-btn"
      :class="{ active: media.is_favorite }"
      @click="onFavoriteClick"
      title="Toggle favorite"
    >
      {{ media.is_favorite ? '★' : '☆' }}
    </button>

    <span v-if="media.is_video" class="video-badge">▶</span>

    <span v-if="media.hidden" class="hidden-badge" title="Hidden from library">
      <i class="pi pi-eye-slash" />
    </span>

    <div class="filename-overlay" :title="displayName">
      {{ displayName }}
    </div>

    <div
      v-if="media.grade || media.upscaled || media.similarity_score != null"
      class="corner-badges"
    >
      <div v-if="media.similarity_score != null" class="similarity-badge">
        {{ (media.similarity_score * 100).toFixed(0) }}%
      </div>
      <span
        v-if="media.upscaled"
        class="upscaled-badge"
        role="img"
        aria-label="Upscaled"
        title="Upscaled"
      ><i class="pi pi-arrow-up-right" /></span>
      <GradeBadge v-if="media.grade" :grade="media.grade" />
    </div>
  </div>
</template>

<style scoped>
.upscaled-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  border-radius: 4px;
  font-size: 10px;
  color: #fff;
  background: rgba(0, 0, 0, 0.6);
}

.thumbnail-card {
  position: relative;
  border-radius: 6px;
  overflow: hidden;
  background: var(--surface-card);
  border: 2px solid transparent;
  cursor: pointer;
  transition: border-color 0.15s;
}

.thumbnail-card:hover {
  border-color: color-mix(in srgb, var(--primary-color) 50%, transparent);
}

.thumbnail-card.selected {
  border-color: var(--primary-color);
}

/* Select mode: the round mark top-left; the video badge and the in-folder
   dot move right of it. */
.select-mark {
  position: absolute;
  top: 5px;
  left: 5px;
  z-index: 3;
  width: 22px;
  height: 22px;
  border-radius: 50%;
  border: 2px solid rgba(255, 255, 255, 0.9);
  background: transparent;
  box-shadow: 0 0 0 1px rgba(0, 0, 0, 0.45), inset 0 0 0 1px rgba(0, 0, 0, 0.25);
  display: flex;
  align-items: center;
  justify-content: center;
  color: #fff;
  font-size: 11px;
  cursor: pointer;
}

.select-mark:hover {
  border-color: #fff;
  background: rgba(255, 255, 255, 0.15);
}

.select-mark.on {
  background: #22c55e;
  border-color: #22c55e;
}

.thumbnail-card.select-mode .video-badge {
  left: 32px;
}

.thumbnail-card.select-mode.in-folder::after {
  left: 32px;
}

.thumbnail-card.select-mode.checked::before {
  content: '';
  position: absolute;
  inset: 0;
  background: rgba(34, 197, 94, 0.12);
  pointer-events: none;
  z-index: 1;
}

/* In-folder indicator — little blue dot at the top-left. Only shown when
   we're NOT currently inside that folder (otherwise every thumb would
   wear it and it'd be noise). */
.thumbnail-card.in-folder::after {
  content: '';
  position: absolute;
  top: 6px;
  left: 6px;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--primary-color);
  box-shadow: 0 0 0 2px rgba(0, 0, 0, 0.4);
  pointer-events: none;
  z-index: 1;
}

.thumb-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.thumb-placeholder {
  width: 100%;
  height: 100%;
  background: var(--surface-ground);
}

.fav-btn {
  position: absolute;
  top: 4px;
  right: 4px;
  background: rgba(0, 0, 0, 0.5);
  border: none;
  color: #ccc;
  font-size: 16px;
  cursor: pointer;
  padding: 2px 4px;
  border-radius: 4px;
  line-height: 1;
  opacity: 0;
  transition: opacity 0.15s;
}

.thumbnail-card:hover .fav-btn,
.fav-btn.active {
  opacity: 1;
}

.fav-btn.active {
  color: #fbbf24;
}

.video-badge {
  position: absolute;
  top: 4px;
  left: 4px;
  background: rgba(0, 0, 0, 0.6);
  color: #fff;
  font-size: 12px;
  padding: 2px 6px;
  border-radius: 4px;
}

.filename-overlay {
  position: absolute;
  bottom: 0;
  left: 0;
  right: 0;
  padding: 4px 6px;
  background: linear-gradient(transparent, rgba(0, 0, 0, 0.7));
  color: #fff;
  font-size: 11px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  opacity: 0;
  transition: opacity 0.15s;
}

.thumbnail-card:hover .filename-overlay {
  opacity: 1;
}

.hidden-badge {
  position: absolute;
  bottom: 4px;
  left: 4px;
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(0, 0, 0, 0.6);
  color: #f87171;
  font-size: 11px;
  padding: 3px 5px;
  border-radius: 4px;
}

/* Bottom-right: the similarity score, then the ✓ / ✗ grade in the corner. */
.corner-badges {
  position: absolute;
  bottom: 4px;
  right: 4px;
  z-index: 2;
  display: flex;
  align-items: center;
  gap: 4px;
}

.similarity-badge {
  background: rgba(0, 0, 0, 0.7);
  color: #4ade80;
  font-size: 11px;
  font-weight: 600;
  padding: 2px 5px;
  border-radius: 4px;
}
</style>
