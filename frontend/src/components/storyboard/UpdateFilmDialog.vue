<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { fetchFilmPlan } from '../../api/storyboard'
import { useStoryboardStore } from '../../stores/storyboard'
import type { FilmPlan, FilmPlanShot } from '../../types/storyboard'
import { errorText } from '../../utils/gpuBusy'
import ModalShell from './ModalShell.vue'

const emit = defineEmits<{ close: [] }>()
const store = useStoryboardStore()

const plan = ref<FilmPlan | null>(null)
const failure = ref<string | null>(null)
const chosen = ref<number[]>([])

onMounted(async () => {
  try {
    // As if the user agreed to film their own older prompts; they do by ticking.
    const got = await fetchFilmPlan(store.tree!.id, { confirm: true })
    chosen.value = got.shots.filter((s) => can(s) && !s.own_prompt).map((s) => s.panel_id)
    plan.value = got
  } catch (e) {
    failure.value = errorText(e)
  }
})

const can = (s: FilmPlanShot) => s.blockers.length === 0
const states = { not_filmed: 'not filmed', out_of_date: 'out of date', up_to_date: 'up to date' }

function detail(s: FilmPlanShot): string {
  if (!can(s)) return `Cannot be filmed: ${s.blockers.join('; ')}.`
  const why = s.reason ?? store.panelById(s.panel_id)?.action ?? ''
  return s.own_prompt
    ? `${why} You wrote its video prompt for an older version of the story. Tick it to film that prompt as it is.`
    : why
}

const count = computed(() => chosen.value.length)
function start(): void {
  const picked = plan.value!.shots.filter((s) => chosen.value.includes(s.panel_id))
  void store.updateFilm(
    picked.map((s) => s.panel_id),
    { confirm: picked.some((s) => s.own_prompt) },
  )
  emit('close')
}
</script>

<template>
  <ModalShell width="560px" @close="emit('close')">
    <h3>Update film</h3>
    <p v-if="failure" class="bad">{{ failure }}</p>
    <p v-else-if="!plan" class="muted">Checking the shots…</p>
    <template v-else>
      <p v-if="plan.problem" class="bad">{{ plan.problem }}</p>
      <p v-if="plan.shots.length" class="muted">
        These clips are missing or no longer match the story. Existing takes are kept.
      </p>
      <p v-else class="muted">Nothing needs filming.</p>
      <label v-for="s in plan.shots" :key="s.panel_id" class="item">
        <input v-model="chosen" type="checkbox" :value="s.panel_id" :disabled="!can(s) || !!plan.problem" />
        <span>
          <b>Shot {{ s.number }}</b> <span class="muted">{{ states[s.state] }}</span>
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
        :disabled="!count || !!plan?.problem"
        @click="start"
      >
        Film {{ count }} clip{{ count === 1 ? '' : 's' }}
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
