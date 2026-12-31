import { onBeforeUnmount, ref, watch } from 'vue'

/** The text in a field that is saved when the user leaves it.
 *
 * A refresh in mid-typing leaves it alone; a field with nothing unsaved takes the
 * server's value over, or the next blur would write the old text back. `value` is
 * read from the store, `save` gets the trimmed text. With `required`, an emptied
 * field goes back to what it was. */
export function useDraft(
  value: () => string | null | undefined,
  save: (text: string) => void,
  required = false,
) {
  const text = ref(value() ?? '')
  let known = text.value.trim() // the server's, or what it was just sent

  watch(value, (next) => {
    const server = next ?? ''
    if (text.value.trim() === known && server.trim() !== known) text.value = server
    known = server.trim()
  })

  function commit(): void {
    const now = text.value.trim()
    if (now === known) return
    if (required && !now) {
      text.value = value() ?? ''
      return
    }
    known = now
    save(now)
  }
  // Nothing blurs a field that is taken off the page.
  onBeforeUnmount(commit)

  return { text, commit }
}
