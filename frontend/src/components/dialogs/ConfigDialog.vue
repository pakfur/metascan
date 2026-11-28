<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { fetchConfig, updateConfig } from '../../api/config'
import { fetchUpscaleConfig, setOriginalFolder } from '../../api/upscale'
import ConfigModelsTab from './ConfigModelsTab.vue'
import ConfigSimilarityTab from './ConfigSimilarityTab.vue'
import ConfigTrainingTab from './ConfigTrainingTab.vue'
import ConfigI2VTab from './ConfigI2VTab.vue'
import ConfigT2ITab from './ConfigT2ITab.vue'
import ConfigUpscaleTab from './ConfigUpscaleTab.vue'
import DirectoryPicker from './DirectoryPicker.vue'
import ConfigTransferTab from './ConfigTransferTab.vue'
import { useScanStore } from '../../stores/scan'
import { useToast } from '../../composables/useToast'
import { useViewport } from '../../composables/useViewport'

const emit = defineEmits<{
  close: []
}>()

interface DirEntry {
  filepath: string
  search_subfolders?: boolean
}

type TabKey =
  | 'directories'
  | 'models'
  | 'similarity'
  | 'training'
  | 'i2v'
  | 't2i'
  | 'upscale'
  | 'transfer'
  | 'maintenance'

const activeTab = ref<TabKey>('directories')

const scanStore = useScanStore()
const { isMobile } = useViewport()

// The scan dialog is rendered by LibraryView while the scan store is busy,
// so hand over to it and close this one.
function openFullClean() {
  emit('close')
  void scanStore.prepare()
}

// The one folder the library lives in (config.json `library_root`); every
// subfolder is part of it. A config from before the single root may still
// list several folders: they are scanned until a root is saved.
const libraryRoot = ref('')
const savedLibraryRoot = ref('')
const legacyFolders = ref<string[]>([])
const showLibraryPicker = ref(false)
const loading = ref(true)

// The comfy section carries more keys than the one we expose (in_flight,
// output_root, ...); keep the raw object so saving merges base_url into it
// instead of clobbering the rest (PUT /api/config is a shallow update).
const comfyRaw = ref<Record<string, unknown>>({})
const comfyUrl = ref('')

// Empty means the default under the data folder, shown as the placeholder.
const originalRoot = ref('')
const savedOriginalRoot = ref('')
const defaultOriginalRoot = ref('')
const showOriginalPicker = ref(false)
const saveError = ref<string | null>(null)
const toast = useToast()

onMounted(async () => {
  loading.value = true
  try {
    const config = await fetchConfig()
    const legacy = Array.isArray(config.directories)
      ? (config.directories as DirEntry[])
          .map((d) => (typeof d?.filepath === 'string' ? d.filepath.trim() : ''))
          .filter((p) => p)
      : []
    const root = typeof config.library_root === 'string' ? config.library_root.trim() : ''
    libraryRoot.value = root || legacy[0] || ''
    savedLibraryRoot.value = root || (legacy.length === 1 ? legacy[0] : '')
    legacyFolders.value = root || legacy.length < 2 ? [] : legacy
    comfyRaw.value = (config.comfy as Record<string, unknown>) || {}
    comfyUrl.value = String(comfyRaw.value.base_url ?? 'http://127.0.0.1:8188')
    const upscale = await fetchUpscaleConfig()
    originalRoot.value = upscale.original_root
    savedOriginalRoot.value = upscale.original_root
    defaultOriginalRoot.value = upscale.resolved_original_root
  } finally {
    loading.value = false
  }
})

function onPickLibrary(path: string) {
  libraryRoot.value = path
  showLibraryPicker.value = false
}

async function saveDirectories() {
  const comfy = { ...comfyRaw.value, base_url: comfyUrl.value.trim().replace(/\/+$/, '') }
  saveError.value = null
  try {
    const root = libraryRoot.value.trim()
    // `directories` mirrors the root so an older build still finds the
    // library; this build reads `library_root` first.
    await updateConfig({
      library_root: root,
      directories: root ? [{ filepath: root, search_subfolders: true }] : [],
      comfy,
    })
    savedLibraryRoot.value = root
    legacyFolders.value = []
    const original = originalRoot.value.trim()
    if (original !== savedOriginalRoot.value) {
      const { status } = await setOriginalFolder(original)
      if (status === 'moving') {
        toast.show('Moving the originals: follow it in the background panel.', 'info', 5000)
      }
    }
  } catch (e) {
    saveError.value = e instanceof Error ? e.message : String(e)
    return
  }
  emit('close')
}
</script>

<template>
  <div class="dialog-overlay" @click.self="emit('close')">
    <div class="dialog-card">
      <h3>Configuration</h3>

      <nav class="tabs">
        <button
          class="tab"
          :class="{ active: activeTab === 'directories' }"
          @click="activeTab = 'directories'"
        >
          Directories
        </button>
        <button
          class="tab"
          :class="{ active: activeTab === 'models' }"
          @click="activeTab = 'models'"
        >
          Models
        </button>
        <button
          class="tab"
          :class="{ active: activeTab === 'similarity' }"
          @click="activeTab = 'similarity'"
        >
          Similarity
        </button>
        <button
          class="tab"
          :class="{ active: activeTab === 'training' }"
          @click="activeTab = 'training'"
        >
          Training
        </button>
        <button
          class="tab"
          :class="{ active: activeTab === 'i2v' }"
          @click="activeTab = 'i2v'"
        >
          Video
        </button>
        <button
          class="tab"
          :class="{ active: activeTab === 't2i' }"
          @click="activeTab = 't2i'"
        >
          Text to Image
        </button>
        <button
          class="tab"
          :class="{ active: activeTab === 'upscale' }"
          @click="activeTab = 'upscale'"
        >
          Upscale
        </button>
        <button
          v-if="!isMobile"
          class="tab"
          :class="{ active: activeTab === 'transfer' }"
          @click="activeTab = 'transfer'"
        >
          Import / Export
        </button>
        <button
          v-if="!isMobile"
          class="tab"
          :class="{ active: activeTab === 'maintenance' }"
          @click="activeTab = 'maintenance'"
        >
          Maintenance
        </button>
      </nav>

      <div v-if="activeTab === 'directories'" class="tab-panel">
        <div v-if="loading" class="muted">Loading...</div>

        <template v-else>
          <h4>Library Folder</h4>
          <div class="add-row">
            <input
              v-model="libraryRoot"
              type="text"
              placeholder="Choose the folder your media library lives in..."
              class="add-input"
              spellcheck="false"
            />
            <button class="add-btn" @click="showLibraryPicker = true">Browse…</button>
          </div>
          <p class="hint">
            The root of the media library: every image and video in it and in
            its subfolders is imported. The output folders for generated images
            and videos (Text to Image and Video tabs) are chosen inside it.
          </p>
          <p
            v-if="libraryRoot.trim() && savedLibraryRoot && libraryRoot.trim() !== savedLibraryRoot"
            class="hint warn-hint"
          >
            Files outside the new folder leave the library. Generated-output
            folders are read relative to it, so they move with it.
          </p>
          <div v-if="legacyFolders.length" class="hint warn-hint">
            This library is scanned from several folders:
            <ul class="legacy-list">
              <li v-for="f in legacyFolders" :key="f">{{ f }}</li>
            </ul>
            Pick the one folder that holds them all; saving scans only it.
          </div>

          <h4>Original Folder</h4>
          <div class="add-row">
            <input
              v-model="originalRoot"
              type="text"
              :placeholder="defaultOriginalRoot"
              class="add-input"
              spellcheck="false"
            />
            <button class="add-btn" @click="showOriginalPicker = true">Browse…</button>
          </div>
          <p class="hint">
            Where the originals of upscaled files are kept, for compare and revert
            only. It must not be inside a library folder. Leave it empty for the
            default. Changing it moves the files already there.
          </p>

          <h4>ComfyUI Server</h4>
          <div class="add-row">
            <input
              v-model="comfyUrl"
              type="text"
              placeholder="http://127.0.0.1:8188"
              class="add-input"
            />
          </div>
          <p class="hint">
            URL of the ComfyUI server used for storyboard generation. Takes effect
            after a backend restart.
          </p>

          <DirectoryPicker
            v-if="showLibraryPicker"
            title="Library folder"
            :initial-path="libraryRoot"
            @select="onPickLibrary"
            @close="showLibraryPicker = false"
          />

          <p v-if="saveError" class="save-error">{{ saveError }}</p>
          <div class="dialog-actions">
            <button class="btn-primary" @click="saveDirectories">Save</button>
            <button class="btn-secondary" @click="emit('close')">Cancel</button>
          </div>
        </template>
      </div>

      <div v-else-if="activeTab === 'models'" class="tab-panel">
        <ConfigModelsTab />
        <div class="dialog-actions">
          <button class="btn-secondary" @click="emit('close')">Close</button>
        </div>
      </div>

      <div v-else-if="activeTab === 'similarity'" class="tab-panel">
        <ConfigSimilarityTab @close="emit('close')" />
      </div>

      <div v-else-if="activeTab === 'training'" class="tab-panel">
        <ConfigTrainingTab />
        <div class="dialog-actions">
          <button class="btn-secondary" @click="emit('close')">Close</button>
        </div>
      </div>

      <div v-else-if="activeTab === 'i2v'" class="tab-panel">
        <ConfigI2VTab />
        <div class="dialog-actions">
          <button class="btn-secondary" @click="emit('close')">Close</button>
        </div>
      </div>

      <div v-else-if="activeTab === 't2i'" class="tab-panel">
        <ConfigT2ITab />
        <div class="dialog-actions">
          <button class="btn-secondary" @click="emit('close')">Close</button>
        </div>
      </div>

      <div v-else-if="activeTab === 'upscale'" class="tab-panel">
        <ConfigUpscaleTab />
        <div class="dialog-actions">
          <button class="btn-secondary" @click="emit('close')">Close</button>
        </div>
      </div>

      <div v-else-if="activeTab === 'transfer'" class="tab-panel">
        <ConfigTransferTab />
        <div class="dialog-actions">
          <button class="btn-secondary" @click="emit('close')">Close</button>
        </div>
      </div>

      <div v-else-if="activeTab === 'maintenance'" class="tab-panel">
        <h4>Full clean &amp; rescan</h4>
        <p class="hint">
          New files in your library folders are imported on their own. A full
          clean wipes the database and reimports every file; your ratings,
          reasons and categories are kept.
        </p>
        <div class="dialog-actions">
          <button class="btn-secondary" @click="openFullClean">Full clean &amp; rescan…</button>
        </div>
        <div class="dialog-actions">
          <button class="btn-secondary" @click="emit('close')">Close</button>
        </div>
      </div>
    </div>

    <DirectoryPicker
      v-if="showOriginalPicker"
      title="Original folder"
      :initial-path="originalRoot || defaultOriginalRoot"
      @select="(path: string) => { originalRoot = path; showOriginalPicker = false }"
      @close="showOriginalPicker = false"
    />
  </div>
</template>

<style scoped>
.save-error { margin: 0 0 10px; font-size: 13px; color: #c33; }
.dialog-overlay {
  position: fixed;
  inset: 0;
  z-index: 900;
  background: rgba(0, 0, 0, 0.5);
  display: flex;
  align-items: center;
  justify-content: center;
}

.dialog-card {
  background: var(--surface-section);
  border-radius: 12px;
  padding: 22px 28px 24px;
  width: 720px;
  max-width: 92vw;
  max-height: 85vh;
  overflow-y: auto;
  box-shadow: 0 20px 60px rgba(0, 0, 0, 0.3);
}

h3 { margin: 0 0 14px; font-size: 18px; color: var(--text-color); }
h4 { margin: 0 0 10px; font-size: 14px; color: var(--text-color); }
.muted { color: var(--text-color-secondary); font-size: 14px; }

.tabs {
  display: flex;
  gap: 2px;
  border-bottom: 1px solid var(--surface-border);
  margin-bottom: 16px;
}
.tab {
  background: none;
  border: none;
  padding: 8px 14px;
  color: var(--text-color-secondary);
  font-size: 13px;
  cursor: pointer;
  border-bottom: 2px solid transparent;
  margin-bottom: -1px;
}
.tab:hover { color: var(--text-color); }
.tab.active {
  color: var(--text-color);
  border-bottom-color: var(--primary-color);
}

.tab-panel { min-height: 240px; }

.add-row {
  display: flex;
  gap: 8px;
  margin-bottom: 8px;
}

.add-input {
  flex: 1;
  padding: 6px 10px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font-size: 13px;
}

.add-input:focus { outline: none; border-color: var(--primary-color); }

.add-btn {
  padding: 6px 16px;
  background: var(--primary-color);
  border: none;
  border-radius: 6px;
  color: #fff;
  font-size: 13px;
  cursor: pointer;
}

.add-btn:disabled { opacity: 0.4; cursor: not-allowed; }

.hint {
  font-size: 12px;
  color: var(--text-color-secondary);
  margin-bottom: 4px;
}

.warn-hint { color: var(--warn, #c90); }
.legacy-list { margin: 4px 0; padding-left: 18px; font-family: monospace; }

.dialog-actions { display: flex; gap: 10px; margin-top: 20px; }

.btn-primary {
  padding: 8px 20px; background: var(--primary-color); border: none;
  border-radius: 6px; color: #fff; font-size: 14px; font-weight: 600; cursor: pointer;
}
.btn-primary:hover { opacity: 0.9; }

.btn-secondary {
  padding: 8px 20px; background: var(--surface-ground);
  border: 1px solid var(--surface-border); border-radius: 6px;
  color: var(--text-color); font-size: 14px; cursor: pointer;
}
.btn-secondary:hover { background: var(--surface-hover); }
</style>
