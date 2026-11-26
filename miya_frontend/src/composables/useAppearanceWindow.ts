import type { AppearanceWindowState } from '@/types/appearance-window'
import { onMounted, onUnmounted, ref } from 'vue'

export function useAppearanceWindow() {
  const api = window.appearanceWindow
  const state = ref<AppearanceWindowState>()
  const busy = ref(false)
  const error = ref('')
  let unsubscribe: (() => void) | undefined
  let disposed = false

  async function run(action: () => Promise<void>) {
    if (busy.value)
      return
    busy.value = true
    error.value = ''
    try {
      await action()
    }
    catch {
      error.value = '形象展示操作失败，请重试。'
    }
    finally {
      busy.value = false
    }
  }

  onMounted(() => {
    if (!api)
      return
    unsubscribe = api.onChange((next) => {
      state.value = next
    })
    void run(async () => {
      const initial = await api.getState()
      if (!disposed && !state.value)
        state.value = initial
    })
  })
  onUnmounted(() => {
    disposed = true
    unsubscribe?.()
  })

  return { api, state, busy, error, run }
}
