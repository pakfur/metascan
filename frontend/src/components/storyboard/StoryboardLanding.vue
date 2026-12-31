<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useStoryboardStore } from '../../stores/storyboard'
import type { StoryboardCard } from '../../types/storyboard'
import { thumbnailUrl } from '../../api/client'
import { timeAgo } from '../../utils/timeAgo'
import CreateStoryboardDialog from './CreateStoryboardDialog.vue'
import PresetRegistrationDialog from './PresetRegistrationDialog.vue'
import DeleteImagesDialog from './DeleteImagesDialog.vue'

const store = useStoryboardStore()
const route = useRoute()
const router = useRouter()

const showCreate = ref(false)
const showPresets = ref(false)
// store.remove() rethrows on failure (see storyboard.ts) so callers can
// react locally -- deleteError is what surfaces that here, next to the
// list, mirroring PresetRegistrationDialog's onDelete/deleteError pattern.
const deleteError = ref<string | null>(null)

onMounted(() => {
  void store.loadList()
})

// "New storyboard…" in the top bar's board switcher.
watch(
  () => route.query.new,
  (asked) => {
    if (!asked) return
    showCreate.value = true
    void router.replace({ query: {} })
  },
  { immediate: true },
)

function progress(b: StoryboardCard): string {
  if (b.shots === 0) return 'No shots yet'
  const filmed = `${b.filmed} of ${b.shots} shots filmed`
  return b.out_of_date > 0 ? `${filmed}, ${b.out_of_date} out of date` : filmed
}

// The landing list only has summaries (no tree), so the generated-image
// count isn't known here -- deleting a whole storyboard always asks what
// happens to its images (purge / keep in library / cancel). The
// storyboard's library folder is removed either way.
const deleteTarget = ref<{ id: number; name: string } | null>(null)

function onDelete(id: number, name: string) {
  deleteTarget.value = { id, name }
}

async function confirmDelete(purgeImages: boolean) {
  const target = deleteTarget.value
  deleteTarget.value = null
  if (!target) return
  deleteError.value = null
  try {
    await store.remove(target.id, purgeImages)
  } catch (e) {
    deleteError.value = e instanceof Error ? e.message : String(e)
  }
}

function onCreated(id: number) {
  showCreate.value = false
  router.push({ name: 'storyboard', params: { id } })
}

// CreateStoryboardDialog's "none yet" hint asks the landing page to open
// preset registration -- dialogs never nest each other, so it bubbles the
// request up here and closes itself first.
function onOpenPresetsFromCreate() {
  showCreate.value = false
  showPresets.value = true
}

</script>

<template>
  <div class="storyboard-landing">
    <div class="header-row">
      <h2>Storyboards</h2>
      <div class="header-actions">
        <Button label="New storyboard" icon="pi pi-plus" @click="showCreate = true" />
        <Button
          label="Workflow presets…"
          severity="secondary"
          outlined
          @click="showPresets = true"
        />
      </div>
    </div>

    <p v-if="store.listError" class="error">{{ store.listError }}</p>
    <p v-if="deleteError" class="error">{{ deleteError }}</p>

    <div v-if="store.listLoading && store.list.length === 0" class="muted">Loading…</div>
    <div v-else-if="store.list.length === 0 && !store.listError" class="empty-state">
      No storyboards yet. Create one and paste your scene text.
    </div>
    <ul v-else class="cards">
      <li v-for="b in store.list" :key="b.id" class="card">
        <RouterLink :to="{ name: 'storyboard', params: { id: b.id } }" class="card-link">
          <div class="cover">
            <img v-if="b.cover" :src="thumbnailUrl(b.cover)" alt="" loading="lazy" />
            <i v-else class="pi pi-video" aria-hidden="true" />
          </div>
          <div class="card-text">
            <div class="board-name">{{ b.name }}</div>
            <div class="bar" aria-hidden="true">
              <i :style="{ width: `${b.shots ? (b.filmed / b.shots) * 100 : 0}%` }" />
            </div>
            <div class="board-meta">{{ progress(b) }}</div>
            <div class="board-meta">Edited {{ timeAgo(b.edited_at) }}</div>
          </div>
        </RouterLink>
        <button
          type="button"
          class="delete"
          title="Delete storyboard"
          :aria-label="`Delete storyboard ${b.name}`"
          @click="onDelete(b.id, b.name)"
        >
          <i class="pi pi-trash" />
        </button>
      </li>
    </ul>

    <CreateStoryboardDialog
      v-if="showCreate"
      @close="showCreate = false"
      @created="onCreated"
      @open-presets="onOpenPresetsFromCreate"
    />
    <PresetRegistrationDialog v-if="showPresets" @close="showPresets = false" />

    <DeleteImagesDialog
      v-if="deleteTarget"
      :title="`Delete storyboard &quot;${deleteTarget.name}&quot;?`"
      message="Its scenes, panels, and library folder are removed. What should happen to the generated images?"
      @purge="confirmDelete(true)"
      @keep="confirmDelete(false)"
      @cancel="deleteTarget = null"
    />
  </div>
</template>

<style scoped>
.storyboard-landing {
  max-width: 1040px;
  margin: 0 auto;
  padding: 32px 20px 60px;
}

.header-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 20px;
}

.header-row h2 {
  margin: 0;
  font-size: 20px;
  color: var(--text-color);
}

.header-actions {
  display: flex;
  gap: 10px;
}

.muted {
  color: var(--text-color-secondary);
  font-size: 14px;
  padding: 24px 0;
}

.empty-state {
  color: var(--text-color-secondary);
  font-size: 14px;
  text-align: center;
  padding: 48px 16px;
  border: 1px dashed var(--surface-border);
  border-radius: 10px;
}

.cards {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 16px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.card {
  position: relative;
  overflow: hidden;
  border: 1px solid var(--surface-border);
  border-radius: 10px;
  background: var(--surface-card);
}

.card:hover,
.card:focus-within {
  border-color: var(--primary-color);
}

.card-link {
  display: block;
  color: inherit;
  text-decoration: none;
}

.cover {
  display: flex;
  align-items: center;
  justify-content: center;
  aspect-ratio: 16 / 9;
  background: var(--surface-hover);
  color: var(--text-color-secondary);
}

.cover .pi {
  font-size: 28px;
  opacity: 0.5;
}

.cover img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.card-text {
  padding: 12px 14px;
}

.board-name {
  overflow: hidden;
  color: var(--text-color);
  font-size: 14px;
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.bar {
  height: 4px;
  margin: 10px 0 7px;
  overflow: hidden;
  border-radius: 2px;
  background: var(--surface-hover);
}

.bar i {
  display: block;
  height: 100%;
  background: var(--primary-color);
}

.board-meta {
  margin-top: 2px;
  color: var(--text-color-secondary);
  font-size: 12px;
}

.delete {
  position: absolute;
  right: 8px;
  bottom: 8px;
  padding: 6px 8px;
  border: none;
  border-radius: 6px;
  background: none;
  color: var(--text-color-secondary);
  cursor: pointer;
}

.delete:hover {
  color: var(--danger-color, #e53e3e);
  background: var(--surface-hover);
}

.error {
  color: var(--danger-color, #e53e3e);
  font-size: 13px;
  margin: 0 0 12px;
}
</style>
