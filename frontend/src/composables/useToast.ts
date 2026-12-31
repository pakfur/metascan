import { ref } from 'vue'

interface ToastState {
  message: string
  kind: 'success' | 'warn' | 'info'
  action?: { label: string; run: () => void }
  /** Runs when the toast goes for any reason but its action: time, dismiss, or
   * another toast. */
  onClose?: () => void
}

// Single-slot toast — a second call replaces the first rather than queueing.
// Matches the prototype: brief, non-blocking confirmation.
const state = ref<ToastState | null>(null)
let hideTimer: ReturnType<typeof setTimeout> | null = null

export function useToast() {
  function show(message: string, kind: ToastState['kind'] = 'success', duration = 2200, more: Pick<ToastState, 'action' | 'onClose'> = {}) {
    dismiss()
    state.value = { message, kind, ...more }
    hideTimer = setTimeout(dismiss, duration)
  }

  function dismiss() {
    if (hideTimer) clearTimeout(hideTimer)
    hideTimer = null
    const closed = state.value
    state.value = null
    closed?.onClose?.()
  }

  function runAction() {
    const action = state.value?.action
    if (state.value) state.value.onClose = undefined
    dismiss()
    action?.run()
  }

  return { state, show, dismiss, runAction }
}
