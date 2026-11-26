<script setup lang="ts">
import type { AppearanceStyle, AppearanceWindowState } from '@/types/appearance-window'

const props = defineProps<{ state: AppearanceWindowState, busy: boolean }>()
const emit = defineEmits<{
  style: [patch: Partial<AppearanceStyle>]
  size: [patch: Partial<AppearanceWindowState['size']>]
  center: []
  reset: []
}>()

function onSize(axis: 'width' | 'height', event: Event) {
  const input = event.target as HTMLInputElement
  if (Number.isFinite(input.valueAsNumber))
    emit('size', { [axis]: input.valueAsNumber })
  input.value = String(props.state.size[axis])
}

function onOpacity(key: 'backgroundOpacity' | 'mediaOpacity', event: Event) {
  emit('style', { [key]: (event.target as HTMLInputElement).valueAsNumber })
}
</script>

<template>
  <fieldset class="layout" :disabled="busy">
    <legend>窗口外观</legend>
    <div class="dimensions">
      <label>宽度 <input type="number" min="240" max="4096" step="1" :value="state.size.width" @change="onSize('width', $event)"></label>
      <label>高度 <input type="number" min="300" max="4096" step="1" :value="state.size.height" @change="onSize('height', $event)"></label>
    </div>
    <label>背景颜色 <input type="color" :disabled="state.mode !== 'framed'" :value="state.style.backgroundColor" @change="emit('style', { backgroundColor: ($event.target as HTMLInputElement).value })"></label>
    <label>背景不透明度 {{ state.style.backgroundOpacity }}%
      <input type="range" min="0" max="100" :disabled="state.mode !== 'framed'" :value="state.style.backgroundOpacity" @change="onOpacity('backgroundOpacity', $event)">
    </label>
    <label>素材不透明度 {{ state.style.mediaOpacity }}%
      <input type="range" min="10" max="100" :value="state.style.mediaOpacity" @change="onOpacity('mediaOpacity', $event)">
    </label>
    <small v-if="state.mode === 'transparent'">切到「完整画面」后可调背景。</small>
    <div class="actions">
      <button type="button" @click="emit('center')">移到屏幕中央</button>
      <button type="button" @click="emit('reset')">重置外观</button>
    </div>
  </fieldset>
</template>

<style scoped>
.layout { display: grid; gap: 8px; min-width: 0; margin: 0; padding: 8px; border: 1px solid #64748b80; border-radius: 7px; }
.layout label, .dimensions { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
input[type="number"] { width: 4.6rem; color: inherit; background: #64748b26; border: 1px solid #64748b80; border-radius: 4px; }
input[type="range"] { flex: 1; min-width: 56px; }
.actions { display: flex; flex-wrap: wrap; gap: 6px; }
.actions button { padding: 3px 6px; color: inherit; font: inherit; background: #64748b26; border: 1px solid #64748b80; border-radius: 4px; cursor: pointer; }
</style>
