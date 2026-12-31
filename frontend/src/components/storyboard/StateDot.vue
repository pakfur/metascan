<script setup lang="ts">
import type { ShotFilm } from '../../types/storyboard'

defineProps<{ state: 'busy' | ShotFilm['state']; filming?: boolean }>()
</script>

<template>
  <span class="dot" :class="[state, { filming }]" aria-hidden="true" />
</template>

<style scoped>
.dot {
  flex: none;
  width: 9px;
  height: 9px;
  margin-top: 4px;
  border: 2px solid var(--text-color-secondary);
  border-radius: 50%;
}

.up_to_date {
  border-color: var(--ok);
  background: var(--ok);
}

.out_of_date {
  border-color: var(--warn);
  background: var(--warn);
}

.busy {
  border-color: var(--primary-color);
  background: var(--primary-color);
  animation: pulse 0.8s infinite alternate;
}

/* Only what waits or is being written blinks. */
.filming {
  animation: none;
}

@keyframes pulse {
  to {
    opacity: 0.3;
  }
}
</style>
