<script setup lang="ts">
import { onMounted } from 'vue'
import { useModelsStore } from '../../stores/models'

const emit = defineEmits<{
  refresh: []
  'find-duplicates': []
  config: []
  t2i: []
}>()

const modelsStore = useModelsStore()

onMounted(() => {
  // Bootstrap the models store so the status chip reflects reality on first
  // render rather than waiting for a WS event.
  void modelsStore.loadStatus().catch(() => {
    // non-fatal — the chip will stay grey and WS events will fill in later
  })
})
</script>

<template>
  <!-- The library's buttons in the shared top bar (AppTopBar.vue). -->
  <Teleport to="#page-actions">
    <Button
      v-tooltip.bottom="'Refresh (F5)'"
      icon="pi pi-refresh"
      severity="secondary"
      text
      rounded
      aria-label="Refresh"
      @click="emit('refresh')"
    />
    <Button
      v-tooltip.bottom="'Find Duplicates (Ctrl+Shift+D)'"
      icon="pi pi-copy"
      severity="secondary"
      text
      rounded
      aria-label="Duplicates"
      @click="emit('find-duplicates')"
    />
    <Button
      v-tooltip.bottom="'Configuration'"
      icon="pi pi-cog"
      severity="secondary"
      text
      rounded
      aria-label="Config"
      @click="emit('config')"
    />
    <Button
      v-tooltip.bottom="'Text to Image'"
      icon="pi pi-sparkles"
      severity="secondary"
      text
      rounded
      aria-label="Text to Image"
      @click="emit('t2i')"
    />
  </Teleport>
</template>
