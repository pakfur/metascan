<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { fetchFollowStory } from '../../api/storyboard'
import { useStoryboardStore } from '../../stores/storyboard'
import type { FollowStoryScene } from '../../types/storyboard'
import { errorText } from '../../utils/gpuBusy'
import ModalShell from './ModalShell.vue'

// What following the changed story would do, before it is done.
const emit = defineEmits<{ close: []; started: [] }>()
const store = useStoryboardStore()

const scenes = ref<FollowStoryScene[] | null>(null)
const failure = ref<string | null>(null)
const chosen = ref<number[]>([])
const busy = ref(false)
const can = (s: FollowStoryScene) => !s.template && s.shots + s.kept.length > 0

onMounted(async () => {
  try {
    const got = (await fetchFollowStory(store.tree!.id)).scenes
    chosen.value = got.filter(can).map((s) => s.scene_id)
    scenes.value = got
  } catch (e) {
    failure.value = errorText(e)
  }
})

const many = (n: number, noun: string) => `${n} ${noun}${n === 1 ? '' : 's'}`
function detail(s: FollowStoryScene): string {
  if (s.template)
    return 'It is built from a shot template and stays as it is. Rebuild its shots in the scene to change it.'
  const filming = s.kept.filter((k) => k.reason === 'rendering').length
  const own = s.kept.length - filming
  const out = [s.shots ? `${many(s.shots, 'shot')} may be rewritten` : 'No shot is rewritten']
  if (own) out.push(`${own} kept because you wrote ${own === 1 ? 'it' : 'them'}`)
  if (filming) out.push(`${filming} kept while filming`)
  const text = `${out.join(', ')}.`
  return s.filmed
    ? `${text} Up to ${many(s.filmed, 'clip')} will be out of date.`
    : text
}

const count = computed(() => chosen.value.length)
async function start(): Promise<void> {
  busy.value = true
  const leave = scenes.value!.map((s) => s.scene_id).filter((id) => !chosen.value.includes(id))
  if (await store.followStory(chosen.value, leave)) {
    if (count.value) emit('started')
    emit('close')
  } else {
    // Shown here: the page's bar is under this dialog.
    failure.value = store.error
    store.error = null
    busy.value = false
  }
}
</script>

<template>
  <ModalShell width="580px" @close="emit('close')">
    <h3>What would change</h3>
    <p v-if="failure" class="bad">{{ failure }}</p>
    <p v-if="!scenes && !failure" class="muted">Checking the scenes…</p>
    <template v-if="scenes">
      <p class="muted">
        Untick a scene to leave it as it is. The scenes, their shots, text you wrote and all takes
        are kept.
      </p>
      <label v-for="s in scenes" :key="s.scene_id" class="item">
        <input v-model="chosen" type="checkbox" :value="s.scene_id" :disabled="!can(s)" />
        <span>
          <b>{{ s.name }}</b>
          <br />
          {{ detail(s) }}
        </span>
      </label>
    </template>
    <template #actions>
      <button type="button" class="msh-btn" @click="emit('close')">Cancel</button>
      <button
        type="button"
        class="msh-btn msh-btn--primary"
        :disabled="!scenes?.length || busy || store.story.running"
        @click="start"
      >
        {{ count ? `Rewrite ${many(count, 'scene')}` : 'Leave all scenes as they are' }}
      </button>
    </template>
  </ModalShell>
</template>

<style scoped>
h3 {
  margin-bottom: 8px;
  font-size: 18px;
}

p {
  margin-bottom: 10px;
  font-size: 13px;
  line-height: 1.5;
}

.muted {
  color: var(--text-color-secondary);
}

.bad {
  color: var(--danger-color);
}

.item {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 7px 0;
  border-top: 1px solid var(--surface-border);
  font-size: 13px;
  line-height: 1.45;
}

.item input {
  margin-top: 3px;
}
</style>
