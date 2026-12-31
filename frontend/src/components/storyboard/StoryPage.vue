<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useDraft } from '../../composables/useDraft'
import { useStoryboardStore } from '../../stores/storyboard'
import {
  ASPECT_RATIOS,
  MAX_SHOTS,
  MIN_SHOTS,
  STORY_SCALES,
  STORY_SCALE_LABELS,
  type Outline,
  type OutlinePerson,
} from '../../types/storyboard'
import { errorText } from '../../utils/gpuBusy'
import CastCard from './CastCard.vue'
import FollowStoryDialog from './FollowStoryDialog.vue'
import TextField from './TextField.vue'

// What the story is about and who is in it. Keyed by the storyboard's id.
const emit = defineEmits<{ writing: []; written: []; 'import-script': [] }>()
const store = useStoryboardStore()
const board = computed(() => store.tree!)
const hasScenes = computed(() => board.value.scenes.length > 0)

let saving: Promise<unknown> = Promise.resolve()
function save(fields: Parameters<typeof store.patchStoryboardFields>[0]): void {
  saving = store.patchStoryboardFields(fields)
}

/** Empty: the length decides. */
function saveCount(field: HTMLInputElement): void {
  const n = field.valueAsNumber
  const count = Number.isNaN(n)
    ? null
    : Math.round(Math.min(MAX_SHOTS, Math.max(MIN_SHOTS, n)))
  field.value = String(count ?? '')
  if (count !== board.value.shot_count) save({ shot_count: count })
}

// ---- premise ---------------------------------------------------------------
const { text: premise, commit } = useDraft(
  () => board.value.source_text,
  (t) => save({ source_text: t || null }),
)
const field = ref<HTMLTextAreaElement | null>(null)
onMounted(() => {
  if (!premise.value && !hasScenes.value) field.value?.focus()
})

// ---- writing ---------------------------------------------------------------
const STAGES: Record<string, string> = {
  outline: 'Finding the story',
  scenes: 'Laying out the scenes',
  shots: 'Breaking the scenes into shots',
  beats: 'Writing the beats',
  dialogue: 'Writing the dialogue',
  replan: 'Rewriting the scenes',
}
const progress = computed(() => {
  const { stage, done, total } = store.story
  const text = STAGES[stage ?? ''] ?? 'Starting'
  return total > 1 ? `${text} (${done} of ${total})` : `${text}…`
})
/** A run that began here ends in the film. */
let mine = false
watch(
  () => store.story.running,
  (running) => {
    if (running || !mine) return
    mine = false
    // No stage: the user stopped it.
    if (store.story.stage && !store.story.error) emit('written')
  },
)

async function write(): Promise<void> {
  commit()
  await saving
  if (!board.value.source_text || store.story.running) return
  const stages = ['outline', 'scenes', 'shots', 'beats', 'dialogue'] as const
  const run = (confirm: boolean) => store.composeStory({ stages: [...stages], confirm })
  store.story.error = null
  try {
    // Without scenes there is nothing to lose but an outline nobody saw.
    if (hasScenes.value) await store.askFirst(run)
    else await run(true)
    if (!store.story.running) return
    mine = true
    emit('writing')
  } catch (e) {
    store.error = errorText(e)
  }
}

// ---- the story's course ----------------------------------------------------
const BEATS: Record<string, string> = {
  setup: 'Setup',
  rising: 'It builds',
  turn: 'The turn',
  climax: 'Climax',
  resolution: 'Resolution',
}
const outline = computed<Outline | null>(() => {
  try {
    const o = JSON.parse(board.value.outline ?? 'null')
    return o && typeof o === 'object' ? o : null
  } catch {
    return null
  }
})
function saveOutline(change: (o: Outline) => void): void {
  if (!outline.value) return
  const next = structuredClone(outline.value)
  change(next)
  save({ outline: JSON.stringify(next) })
}

const same = (a: string, b: string): boolean =>
  a.trim().toLowerCase() === b.trim().toLowerCase()
/** Everyone who can act in the story, with what the outline says of them. */
const people = computed<OutlinePerson[]>(() =>
  board.value.subjects
    .filter((s) => s.subject_type === 'character')
    .map((s) => ({
      ...outline.value?.people?.find((p) => same(p.name, s.name)),
      name: s.name,
    })),
)
const PERSON = [
  { key: 'role', label: 'In the story' },
  { key: 'wants', label: 'Wants' },
  { key: 'manner', label: 'Manner' },
] as const
function savePerson(name: string, key: (typeof PERSON)[number]['key'], text: string): void {
  saveOutline((o) => {
    o.people ??= []
    let person = o.people.find((p) => same(p.name, name))
    if (!person) o.people.push((person = { name }))
    person[key] = text || null
  })
}

// ---- cast ------------------------------------------------------------------
const cast = ref<HTMLElement | null>(null)
async function addSubject(): Promise<void> {
  const { subjects } = board.value
  try {
    await store.addSubject({
      name: 'New character',
      description: '',
      sort_order: Math.max(-1, ...subjects.map((s) => s.sort_order)) + 1,
    })
    await nextTick()
    const names = cast.value?.querySelectorAll<HTMLTextAreaElement>('.name textarea')
    const last = names?.[names.length - 1]
    last?.focus()
    last?.select()
  } catch (e) {
    store.error = errorText(e)
  }
}

// ---- the story changed -----------------------------------------------------
const reviewing = ref(false)
const changed = computed(() => board.value.scenes.some((s) => s.story_changed))
function started(): void {
  mine = true
}
</script>

<template>
  <div class="page" data-testid="story-page">
    <div class="column">
      <section>
        <h2>What is the story?</h2>
        <textarea
          ref="field"
          v-model="premise"
          class="premise"
          rows="3"
          aria-label="Premise"
          placeholder="A few sentences. Who is it about, and what goes wrong?"
          :disabled="store.story.running && !hasScenes"
          @change="commit"
          @blur="commit"
        />
        <div class="cells">
          <TextField
            :value="board.name"
            label="Title"
            line
            required
            @save="save({ name: $event })"
          />
          <label class="cell">
            <span>Length</span>
            <select
              :value="board.story_scale"
              :disabled="board.shot_count !== null"
              :title="board.shot_count !== null ? 'The number of shots decides' : undefined"
              @change="save({ story_scale: ($event.target as HTMLSelectElement).value })"
            >
              <option v-for="s in STORY_SCALES" :key="s" :value="s">
                {{ STORY_SCALE_LABELS[s] }}
              </option>
            </select>
          </label>
          <label class="cell">
            <span>Number of shots</span>
            <input
              type="number"
              data-testid="shot-count"
              placeholder="By length"
              :min="MIN_SHOTS"
              :max="MAX_SHOTS"
              :value="board.shot_count ?? ''"
              @change="saveCount($event.target as HTMLInputElement)"
            />
          </label>
          <label class="cell">
            <span>Aspect ratio</span>
            <select
              :value="board.aspect_ratio"
              @change="save({ aspect_ratio: ($event.target as HTMLSelectElement).value })"
            >
              <option v-for="a in ASPECT_RATIOS" :key="a" :value="a">{{ a }}</option>
            </select>
          </label>
        </div>
        <TextField
          :value="board.style_block"
          label="Look, used for every shot"
          placeholder="Cinematic, live action"
          @save="save({ style_block: $event || null })"
        />

        <div v-if="!hasScenes || (store.story.running && store.story.stage !== 'replan')" class="write">
          <p v-if="store.story.running" class="progress" role="status">
            <i class="pi pi-spin pi-spinner" /> {{ progress }}
          </p>
          <template v-else>
            <button
              type="button"
              class="btn primary"
              data-testid="write-story"
              :disabled="!premise.trim()"
              @click="write"
            >
              Write the story
            </button>
            <span class="muted">You can change everything afterwards.</span>
            <span class="grow" />
            <button type="button" class="btn" @click="emit('import-script')">
              Start from a script…
            </button>
          </template>
        </div>
        <div v-else class="write">
          <button
            type="button"
            class="btn"
            data-testid="rebuild-story"
            :disabled="!premise.trim() || store.story.running"
            @click="write"
          >
            Rebuild the story…
          </button>
          <span class="muted">
            For another length or number of shots. It writes all scenes and shots anew; the
            cast stays.
          </span>
        </div>
      </section>

      <section v-if="outline && hasScenes">
        <h2>Story arc</h2>
        <div class="arc">
          <TextField
            :value="outline.logline"
            label="In one line"
            @save="saveOutline((o) => (o.logline = $event))"
          />
          <TextField :value="outline.tone" label="Tone" @save="saveOutline((o) => (o.tone = $event))" />
          <TextField
            v-for="(a, i) in outline.arc ?? []"
            :key="`${i}-${a.beat}`"
            :value="a.summary"
            :label="BEATS[a.beat] ?? a.beat"
            @save="saveOutline((o) => (o.arc![i].summary = $event))"
          />
        </div>
      </section>

      <section v-if="outline && hasScenes && people.length" data-testid="story-people">
        <h2>What drives them</h2>
        <div class="arc">
          <TextField
            :value="outline.speech"
            label="How they talk"
            placeholder="Who speaks to whom, how much, and in what way"
            @save="saveOutline((o) => (o.speech = $event || null))"
          />
        </div>
        <div v-for="p in people" :key="p.name" class="arc person">
          <h3>{{ p.name }}</h3>
          <TextField
            v-for="f in PERSON"
            :key="f.key"
            :value="p[f.key]"
            :label="f.label"
            @save="savePerson(p.name, f.key, $event)"
          />
        </div>
      </section>

      <section v-if="hasScenes || board.subjects.length">
        <header>
          <h2>Cast, places and objects</h2>
          <button type="button" class="btn" @click="addSubject">+ Add</button>
        </header>
        <div ref="cast" class="cast">
          <CastCard v-for="s in board.subjects" :key="s.id" :subject="s" />
        </div>
      </section>
    </div>

    <div v-if="changed && !store.story.running" class="bar" role="status" data-testid="story-changed">
      <span><b>The story changed.</b> The scenes still follow the old version.</span>
      <button v-if="board.story_undo" type="button" class="btn" @click="store.undoStory()">
        Undo my change
      </button>
      <button type="button" class="btn primary" @click="reviewing = true">
        See what would change
      </button>
    </div>
    <div v-else-if="store.story.running && store.story.stage === 'replan'" class="bar" role="status">
      <span><i class="pi pi-spin pi-spinner" /> {{ progress }}</span>
    </div>

    <FollowStoryDialog v-if="reviewing" @started="started" @close="reviewing = false" />
  </div>
</template>

<style scoped>
.page {
  position: relative;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  scrollbar-gutter: stable;
}

.column {
  display: flex;
  flex-direction: column;
  gap: 26px;
  max-width: 980px;
  margin: 0 auto;
  padding: 26px 20px 40px;
}

section {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

section header {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

h2 {
  margin: 0;
  font-size: 17px;
}

.premise {
  width: 100%;
  min-height: 84px;
  max-height: 60vh;
  padding: 10px 12px;
  border: 1px solid var(--surface-border);
  border-radius: 8px;
  background: var(--surface-card);
  color: var(--text-color);
  font: inherit;
  font-size: 15px;
  line-height: 1.5;
  resize: vertical;
  field-sizing: content;
}

.premise:focus-visible {
  outline: 2px solid var(--primary-color);
  outline-offset: -1px;
}

.cells {
  display: grid;
  grid-template-columns: minmax(0, 2fr) minmax(0, 2fr) minmax(0, 1fr) minmax(0, 1fr);
  gap: 12px;
}

.cell span {
  display: block;
  margin-bottom: 3px;
  color: var(--text-color-secondary);
  font-size: 12px;
}

.cell select,
.cell input {
  width: 100%;
  height: 32px;
  padding: 0 6px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font: inherit;
  font-size: 13px;
}

.cell select:disabled {
  opacity: 0.5;
}

.write {
  display: flex;
  align-items: center;
  gap: 12px;
}

.progress {
  margin: 0;
  font-size: 14px;
}

.grow {
  flex: 1;
}

.muted {
  color: var(--text-color-secondary);
  font-size: 13px;
}

.btn {
  flex: none;
  padding: 6px 14px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}

.btn:hover:not(:disabled) {
  background: var(--surface-hover);
}

.btn.primary,
.btn.primary:hover:not(:disabled) {
  border-color: var(--primary-color);
  background: var(--primary-color);
  color: var(--surface-card);
}

.btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.arc {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

h3 {
  margin: 0;
  font-size: 14px;
}

.person {
  margin-top: 4px;
}

.arc :deep(.tf) {
  display: grid;
  grid-template-columns: 120px minmax(0, 1fr);
  align-items: baseline;
  gap: 10px;
}

.cast {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
  align-items: start;
  gap: 12px;
}

.bar {
  position: sticky;
  bottom: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  padding: 10px 20px;
  border-top: 1px solid var(--surface-border);
  background: var(--surface-section);
  box-shadow: 0 -6px 18px rgba(0, 0, 0, 0.12);
  font-size: 13px;
}
</style>
