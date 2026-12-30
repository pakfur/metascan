<script setup lang="ts">
import { computed } from 'vue'
import { useStoryboardStore } from '../../stores/storyboard'
import type { RewriteResult } from '../../types/storyboard'

const props = defineProps<{ result: RewriteResult }>()
const store = useStoryboardStore()

function count(n: number, one: string): string {
  return `${n} ${one}${n === 1 ? '' : 's'}`
}

const summary = computed(() => {
  const { shots, beats } = props.result
  if (shots) return `Rewrote ${count(shots, 'shot')} to follow your change.`
  if (beats) return `Wrote new beats for ${count(beats, 'shot')}.`
  return 'No other shot had to change.'
})

// A shot can be kept twice over (its text and its beats): name each once.
const kept = computed(() => {
  const why: Record<string, Set<number>> = {}
  const say = {
    locked: 'you wrote or locked',
    rendered: 'already rendered',
    rendering: 'being rendered',
    images: 'whose beats have images',
    'locked prompt': 'whose beats you edited',
    edited: 'whose beats you edited',
  }
  for (const k of props.result.kept) (why[say[k.reason]] ??= new Set()).add(k.panel_id)
  return Object.entries(why).map(([text, ids]) => `${ids.size} ${text}`)
})

const canUndo = computed(() =>
  (store.tree?.scenes ?? []).some(
    (s) => props.result.scene_ids.includes(s.id) && s.plan_version?.reason === 'rewrite',
  ),
)

const rendered = computed(
  () =>
    !props.result.scenes_after &&
    props.result.from.length === 1 &&
    props.result.kept.some((k) => k.reason === 'rendered'),
)

function rewriteRendered(): void {
  const { scene_id, panel_id } = props.result.from[0]
  void store.rewriteForward({
    ...(panel_id === null ? { scene_id } : { panel_id }),
    include_rendered: true,
  })
}

function rewriteAfter(): void {
  if (props.result.ends_differently === null) return
  void store.rewriteForward({ scene_id: props.result.ends_differently, scenes_after: true })
}
</script>

<template>
  <div class="rb-root" role="status">
    <span>
      {{ summary }}
      <template v-if="kept.length">Kept: {{ kept.join(', ') }}.</template>
      <template v-if="result.ends_differently !== null"> The scene ends differently now.</template>
    </span>
    <span class="rb-actions">
      <button
        v-if="result.ends_differently !== null"
        type="button"
        class="rb-btn"
        :disabled="store.story.running"
        @click="rewriteAfter"
      >
        Also rewrite the scenes after it
      </button>
      <button
        v-if="rendered"
        type="button"
        class="rb-btn"
        title="Their takes stay, marked as made from an older version"
        :disabled="store.story.running"
        @click="rewriteRendered"
      >
        Rewrite rendered shots too
      </button>
      <button
        v-if="canUndo"
        type="button"
        class="rb-btn"
        :disabled="store.story.running || store.compile.running"
        @click="store.undoRewrite(result.scene_ids)"
      >
        Undo
      </button>
      <button
        type="button"
        class="rb-btn"
        aria-label="Dismiss"
        @click="store.rewriteResult = null"
      >
        ×
      </button>
    </span>
  </div>
</template>

<style scoped>
.rb-root {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 16px;
  padding: 8px 20px;
  font-size: 13px;
  color: var(--text-color);
  background: color-mix(in srgb, var(--primary-color) 10%, transparent);
  border-bottom: 1px solid var(--surface-border);
  flex-shrink: 0;
}

.rb-actions {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-left: auto;
}

.rb-btn {
  padding: 4px 10px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-ground);
  color: var(--text-color);
  font-size: 12px;
  cursor: pointer;
}

.rb-btn:hover:not(:disabled) {
  background: var(--surface-hover);
}

.rb-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
</style>
