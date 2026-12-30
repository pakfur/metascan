// What only the user can decide after an edit.
//
// The server works out what an edit leaves out of date (beats_stale,
// prompt_stale, rewrite_due on every tree load: metascan/core/
// storyboard_plan.py) and brings most of it up to date by itself. Two edits
// need asking, because the step they lead to replaces work: these.

export type DownstreamKind = 'dialogue' | 'shots'
export type DepEntity = 'scene' | 'beat'

/** What to offer after the given fields changed. */
export function downstreamFor(
  entity: DepEntity,
  changedFields: readonly string[],
  sceneHasTemplate: boolean,
): DownstreamKind[] {
  // The exchange is what the dialogue stage writes lines for.
  if (entity === 'beat') return changedFields.includes('exchange') ? ['dialogue'] : []
  // Another template, or a scene a template built: its shots are never
  // rewritten in place, only built again.
  const read = ['setting', 'location', 'mood', 'time_of_day', 'function', 'brief']
  const rebuild =
    changedFields.includes('template_id') ||
    (sceneHasTemplate && changedFields.some((f) => read.includes(f)))
  return rebuild ? ['shots'] : []
}
