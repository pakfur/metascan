import { computed, onMounted, type ComputedRef } from 'vue'
import { useModelsStore } from '../stores/models'

// The prompt writer's model for the T2I / I2V Writer menus: an adapter built
// on another model is listed disabled (a base-only writer such as Qwen4
// serves none). Null until GET /api/vlm/roles answers, so nothing is
// disabled on a guess; the menus follow a writer change made in Config.

export interface WriterModel {
  writerModel: ComputedRef<string | null>
  /** A model id's display name, once the model rows are loaded; else the id. */
  modelName: (id: string) => string
}

export function useWriterModel(): WriterModel {
  const models = useModelsStore()
  onMounted(() => {
    if (!models.vlmRoles) void models.loadVlmRoles()
  })
  return {
    writerModel: computed(() => models.vlmRoles?.writer.model_id ?? null),
    modelName: (id: string) => models.models.find((r) => r.id === id)?.name ?? id,
  }
}
