<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import type { Media } from '../../types/media'
import type { ClipOwner } from '../../types/storyboard'
import { fetchClipOwner } from '../../api/storyboard'

// For a clip a storyboard rendered: which shot it is, and the way there.
// Renders nothing for any other file, or on a storyboard page.
const props = defineProps<{ media: Media | null; compact?: boolean }>()
const emit = defineEmits<{ open: [to: { path: string; query: { shot: number } }] }>()

const route = useRoute()
const path = computed(() =>
  props.media?.is_video && route.name !== 'storyboard' ? props.media.file_path : null,
)
const owner = ref<ClipOwner | null>(null)

watch(
  path,
  async (wanted) => {
    owner.value = null
    if (!wanted) return
    try {
      const found = await fetchClipOwner(wanted)
      if (path.value === wanted) owner.value = found.owner
    } catch (e) {
      console.warn('Could not look up the storyboard of a clip', e)
    }
  },
  { immediate: true },
)

function open() {
  if (!owner.value) return
  emit('open', {
    path: `/storyboard/${owner.value.storyboard_id}`,
    query: { shot: owner.value.panel_id },
  })
}
</script>

<template>
  <div v-if="owner" class="from-storyboard" :class="{ compact }" data-testid="open-in-storyboard">
    <span class="from">
      From <b>{{ owner.name }}</b>, shot {{ owner.number }}
    </span>
    <button type="button" @click="open">Open in storyboard</button>
  </div>
</template>

<style scoped>
.from-storyboard {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
  padding: 4px 0 12px;
  margin-bottom: 8px;
  border-bottom: 1px solid var(--surface-border);
  font-size: 13px;
}

.from {
  min-width: 0;
  max-width: 100%;
  overflow-wrap: anywhere;
}

button {
  flex: none;
  padding: 6px 12px;
  border: none;
  border-radius: 6px;
  background: var(--primary-color);
  color: #fff;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}

button:hover {
  filter: brightness(1.1);
}

/* In the viewer's dark header. */
.compact {
  flex-direction: row;
  align-items: center;
  min-width: 0;
  margin: 0;
  padding: 0;
  border: none;
  color: #ccc;
}

.compact .from {
  max-width: 320px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.compact button {
  padding: 4px 10px;
}
</style>
