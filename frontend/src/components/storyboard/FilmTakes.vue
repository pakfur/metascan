<script setup lang="ts">
import { computed, ref } from 'vue'
import { thumbnailUrl } from '../../api/client'
import { useStoryboardStore } from '../../stores/storyboard'
import type { Media } from '../../types/media'
import type { PanelVideo } from '../../types/storyboard'
import MediaViewer from '../viewer/MediaViewer.vue'
import StateDot from './StateDot.vue'

// The selected shot's clip: its state, why, and its takes.
const store = useStoryboardStore()
const panel = computed(() => store.selectedPanel)
const number = computed(() => store.shotNumbers.get(panel.value?.id ?? -1) ?? 0)
const status = computed(() => store.shotStatus.get(panel.value?.id ?? -1) ?? null)
const heading = computed(() => {
  const text = status.value?.text ?? ''
  if (status.value?.state !== 'busy') return text.toLowerCase()
  return status.value.filming ? 'filming' : 'not filming yet'
})
const failed = computed(() => store.shotErrors.get(panel.value?.id ?? -1) ?? null)
const canFilm = computed(() => !!store.tree?.video_target && !!store.tree?.video_preset_id)

const why = computed(() => {
  const p = panel.value
  if (!p || !status.value) return ''
  switch (status.value.state) {
    case 'busy':
      return status.value.text
    case 'up_to_date':
      return 'This clip matches the story.'
    case 'out_of_date':
      return p.film.reason ?? 'This take was made from an older version of the shot.'
    default:
      if (!canFilm.value) return 'Choose a video workflow in Advanced settings (⋯) to film it.'
      return p.beats.length || p.action.trim() ? 'The script is ready.' : 'It has no text yet.'
  }
})

// What else to know about the shot's text, and the one thing to do about it.
const note = computed<{ text: string; label?: string; run?: () => void; later?: () => void } | null>(
  () => {
    const p = panel.value
    if (!p || status.value?.state === 'busy' || store.story.running) return null
    const { join } = p
    const before = number.value - 1
    const talk = store.downstreamPromptsFor('dialogue', p.id)[0]
    if (talk)
      return {
        text: 'You changed what they want when they talk. The lines are still the old ones.',
        label: 'Rewrite the dialogue',
        run: () => void store.rewriteShot(p.id, { only: 'dialogue' }),
        later: () => store.dismissDownstream(talk.key),
      }
    if (p.rewrite_due)
      return {
        text: 'The shots after this one do not follow your change yet.',
        label: 'Rewrite them',
        run: () => void store.rewriteForward({ panel_id: p.id }),
      }
    if (join.continues && join.new_framing && !join.new_place && p.beats.length)
      return {
        text:
          join.previous_framing && join.framing && join.previous_framing !== join.framing
            ? `Shot ${before} ends on a ${join.previous_framing} and this one opens on a ${join.framing}, so it starts with a cut.`
            : 'This shot continues the one before it, but opens with a cut.',
        label: 'Open on the same framing',
        run: () => void store.matchFraming(p.id),
      }
    if (p.beats_stale)
      return {
        text:
          join.continues && !join.new_place
            ? `The beats do not carry on from how shot ${before} ends.`
            : 'The beats were written for an older version of the story.',
        label: 'Rewrite the beats',
        run: () => void store.rewriteShot(p.id, { only: 'shot' }),
      }
    if (join.conflict)
      return { text: `Shot ${before}'s take ends differently from what this shot needs: ${join.conflict}` }
    if (join.rebeat)
      return {
        text: `Filming first writes the beats again from how shot ${before}'s take really ends. Edit a beat to keep them.`,
      }
    return null
  },
)

function tooltip(v: PanelVideo): string {
  const parts = [`Use take ${v.variant_index + 1}`]
  if (v.continued_from_video_id !== null) parts.push('continues the shot before it')
  if (v.latent_path === null) parts.push('cannot be continued from')
  if (v.stale) parts.push('made from an older version of the shot')
  return parts.join(', ')
}

async function remove(v: PanelVideo): Promise<void> {
  if (
    confirm(
      `Delete take ${v.variant_index + 1}?\nThis removes it from the library and moves the file to the trash.`,
    )
  )
    await store.removePanelVideo(v.id)
}

const viewing = ref<number | null>(null)
const media = computed(
  () =>
    (panel.value?.videos ?? []).map((v) => ({
      file_path: v.file_path,
      is_favorite: false,
      is_video: true,
      playback_speed: null,
      width: 0,
      height: 0,
      file_size: 0,
      frame_rate: null,
      duration: null,
    })) as unknown as Media[],
)
</script>

<template>
  <div class="takes" data-testid="film-takes">
    <p v-if="!panel || !status" class="muted">Select a shot to see its takes.</p>
    <template v-else>
      <div class="state">
        <StateDot :state="status.state" :filming="status.filming" />
        <div>
          <b>
            Shot {{ number }}:
            {{ heading }}
          </b>
          <div class="muted">{{ why }}</div>
          <div v-if="note" class="note">
            {{ note.text }}
            <button v-if="note.run" type="button" @click="note.run">{{ note.label }}</button>
            <button v-if="note.later" type="button" @click="note.later">Not now</button>
          </div>
          <div v-if="failed" class="failed">Not filmed: {{ failed }}</div>
        </div>
      </div>
      <div class="acts">
        <button
          type="button"
          :disabled="status.state === 'busy' || !canFilm"
          @click="store.filmShot(panel.id)"
        >
          {{ panel.videos.length ? 'New take' : 'Film this shot' }}
        </button>
        <button
          v-if="status.state === 'out_of_date'"
          type="button"
          title="Stop marking this clip as out of date"
          @click="store.keepTake(panel.id)"
        >
          Keep this clip anyway
        </button>
      </div>
      <div v-if="panel.videos.length" class="tiles">
        <div
          v-for="(v, i) in panel.videos"
          :key="v.id"
          class="tile"
          :class="{ on: v.id === panel.join.chosen_video_id }"
        >
          <button
            type="button"
            class="use"
            :title="tooltip(v)"
            :aria-pressed="v.id === panel.join.chosen_video_id"
            @click="store.chooseTake(panel.id, v.id)"
          >
            <img :src="thumbnailUrl(v.file_path)" alt="" />
            <span>
              Take {{ v.variant_index + 1
              }}{{ v.id === panel.join.chosen_video_id ? ', in film' : ''
              }}{{ v.stale ? ' (older)' : '' }}
            </span>
          </button>
          <button
            type="button"
            class="corner play"
            title="View large"
            :aria-label="`View take ${v.variant_index + 1} large`"
            @click="viewing = i"
          >
            <i class="pi pi-window-maximize" />
          </button>
          <button
            type="button"
            class="corner"
            title="Delete take"
            :aria-label="`Delete take ${v.variant_index + 1}`"
            @click="remove(v)"
          >
            ×
          </button>
        </div>
      </div>
    </template>
    <Teleport to="body">
      <MediaViewer
        v-if="viewing !== null"
        :media-list="media"
        :initial-index="viewing"
        :allow-destructive="false"
        @close="viewing = null"
      />
    </Teleport>
  </div>
</template>

<style scoped>
.takes {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
  overflow-y: auto;
  font-size: 13px;
}

.muted {
  color: var(--text-color-secondary);
}

.state {
  display: flex;
  gap: 8px;
  line-height: 1.4;
}

.note {
  margin-top: 4px;
}

.note button {
  margin-right: 10px;
  padding: 0;
  border: none;
  background: none;
  color: var(--primary-color);
  font: inherit;
  cursor: pointer;
}

.note button:hover {
  text-decoration: underline;
}

.failed {
  color: var(--danger-color);
  overflow-wrap: anywhere;
}

.acts,
.tiles {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.acts button {
  padding: 4px 10px;
  border: 1px solid var(--surface-border);
  border-radius: 6px;
  background: var(--surface-card);
  color: var(--text-color);
  font-size: 12px;
  cursor: pointer;
}

.acts button:hover:not(:disabled) {
  background: var(--surface-hover);
}

.acts button:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.tile {
  position: relative;
  width: 112px;
  overflow: hidden;
  border: 2px solid var(--surface-border);
  border-radius: 6px;
}

.tile.on {
  border-color: var(--primary-color);
}

.use {
  display: block;
  width: 100%;
  padding: 0;
  border: none;
  background: none;
  color: var(--text-color);
  text-align: left;
  cursor: pointer;
}

.use img {
  display: block;
  width: 100%;
  aspect-ratio: 16 / 9;
  object-fit: cover;
  background: #05070c;
}

.use span {
  display: block;
  padding: 2px 5px;
  font-size: 11px;
}

.corner {
  position: absolute;
  top: 3px;
  right: 3px;
  width: 20px;
  height: 20px;
  padding: 0;
  border: none;
  border-radius: 4px;
  background: rgba(0, 0, 0, 0.67);
  color: #fff;
  font-size: 12px;
  line-height: 20px;
  opacity: 0;
  cursor: pointer;
}

.corner.play {
  right: 26px;
}

.corner .pi {
  font-size: 10px;
}

.tile:hover .corner,
.tile:focus-within .corner {
  opacity: 1;
}
</style>
