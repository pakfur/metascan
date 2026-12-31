<script setup lang="ts">
import { computed } from 'vue'
import { useStoryboardStore } from '../../stores/storyboard'
import type { RewriteResult } from '../../types/storyboard'

// What Metascan did after an edit, with a way back. It stays until the user closes
// it or the next one takes its place, and lies over the editor so nothing moves.
const props = defineProps<{ result: RewriteResult }>()
const store = useStoryboardStore()
const busy = computed(() => store.story.running || store.compile.running)
const shots = (n: number) => `${n} ${n === 1 ? 'shot' : 'shots'}`

const filmed = computed(
  () => new Set(props.result.kept.filter((k) => k.reason === 'rendered').map((k) => k.panel_id)).size,
)
const own = computed(() => {
  const mine = props.result.kept.filter((k) => k.reason !== 'rendered' && k.reason !== 'rendering')
  return new Set(mine.map((k) => k.panel_id)).size
})
const canUndo = computed(() =>
  (store.tree?.scenes ?? []).some(
    (s) => props.result.scene_ids.includes(s.id) && s.plan_version?.reason === 'rewrite',
  ),
)
/** One place was edited, and shots after it are filmed. */
const canGoOn = computed(
  () => filmed.value > 0 && !props.result.scenes_after && props.result.from.length === 1,
)

const text = computed(() => {
  const r = props.result
  const number = store.shotNumbers.get(r.from[0]?.panel_id ?? -1)
  const out: string[] = []
  if (r.only)
    out.push(`Rewrote ${r.only === 'dialogue' ? 'the dialogue of ' : ''}shot ${number ?? ''}.`)
  else if (r.shots) out.push(`Rewrote ${shots(r.shots)} to follow your change.`)
  else if (r.beats) out.push(`Wrote new beats for ${shots(r.beats)}.`)
  if (filmed.value)
    out.push(
      filmed.value === 1
        ? '1 shot is already filmed, so its text was kept.'
        : `${filmed.value} shots are already filmed, so their text was kept.`,
    )
  if (own.value) out.push(`Kept your own text in ${shots(own.value)}.`)
  if (r.ends_differently !== null) out.push('The scene ends differently now.')
  return out.join(' ')
})

function rewriteFilmed(): void {
  const { scene_id, panel_id } = props.result.from[0]
  void store.rewriteForward({
    ...(panel_id === null ? { scene_id } : { panel_id }),
    include_rendered: true,
  })
}
function rewriteAfter(): void {
  if (props.result.ends_differently !== null)
    void store.rewriteForward({ scene_id: props.result.ends_differently, scenes_after: true })
}
</script>

<template>
  <div v-if="text" class="message" role="status" data-testid="story-message">
    <span>{{ text }}</span>
    <button
      v-if="canGoOn"
      type="button"
      title="Their takes stay, marked as out of date"
      :disabled="busy"
      @click="rewriteFilmed"
    >
      {{ filmed === 1 ? 'Rewrite it too' : 'Rewrite them too' }}
    </button>
    <button
      v-if="result.ends_differently !== null"
      type="button"
      :disabled="busy"
      @click="rewriteAfter"
    >
      Rewrite the scenes after it
    </button>
    <button
      v-if="canUndo"
      type="button"
      :disabled="busy"
      @click="store.undoRewrite(result.scene_ids)"
    >
      Undo
    </button>
    <button type="button" aria-label="Close" @click="store.rewriteResult = null">×</button>
  </div>
</template>

<style scoped>
.message {
  position: absolute;
  right: 16px;
  bottom: 16px;
  left: 16px;
  z-index: 5;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 12px;
  width: fit-content;
  max-width: 760px;
  margin: 0 auto;
  padding: 9px 14px;
  border-radius: 8px;
  background: #1e293b;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.3);
  color: #f1f5f9;
  font-size: 13px;
}

button {
  padding: 2px 4px;
  border: none;
  background: none;
  color: #93c5fd;
  font: inherit;
  font-weight: 600;
  cursor: pointer;
}

button:hover:not(:disabled) {
  text-decoration: underline;
}

button:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
</style>
