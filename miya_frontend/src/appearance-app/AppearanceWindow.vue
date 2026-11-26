<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue'
import AppearanceLayoutControls from '@/components/AppearanceLayoutControls.vue'
import { useAppearanceWindow } from '@/composables/useAppearanceWindow'
import { appearanceExpressions, type AppearanceMedia, type ExternalFollowStatus } from '@/types/appearance-window'

const { api, state, busy, error, run } = useAppearanceWindow()
const selected = computed(() => state.value?.temporary ?? state.value?.followedPicture ?? state.value?.media.find(item => item.id === state.value?.activeId))
const hasImageBase = computed(() => state.value?.media.some(item => item.id === state.value?.selectedId && item.kind === 'image'))
const mediaUrl = computed(() => selected.value ? `miya-appearance://media/${selected.value.id}` : undefined)
const presentationId = computed(() => state.value?.presentationId ?? null)
const failedId = ref<string>()
const failed = computed(() => Boolean(presentationId.value && failedId.value === presentationId.value))
// For the same base only, keep the previous image on screen while the next
// expression decodes. A temporary/authorized display never uses that layer.
type StillFrame = { id: string, media: AppearanceMedia, base: string | null }
const stillFrames = shallowRef<StillFrame[]>([])
const visibleStill = ref<string | null>(null)
const stillBase = computed(() => state.value?.temporary ? null : state.value?.selectedId ?? null)
watch([presentationId, selected, stillBase], ([id, media, base]) => {
  if (!id || media?.kind !== 'image') {
    stillFrames.value = []
    visibleStill.value = null
    return
  }
  const current = stillFrames.value.find(frame => frame.id === visibleStill.value)
  const keepCurrent = current && (current.id === id || (base && current.base === base))
  if (!keepCurrent)
    visibleStill.value = null
  const next = { id, media, base }
  stillFrames.value = keepCurrent && current.id !== id ? [current, next] : [next]
}, { immediate: true })
const framed = computed(() => state.value?.mode === 'framed')
const otherMode = computed(() => framed.value ? '桌面透明' : '完整画面')
const externalLabels = new Map([
  ['desktop', '桌面'], ['qqofficial', 'QQ'], ['lark', '飞书'], ['wecom', '企业微信'], ['weixin_ilink', '微信 iLink'],
])
const externalLabel = (source: string) => externalLabels.get(source) ?? source
const externalHints: Record<ExternalFollowStatus, string> = {
  off: '',
  follow_disabled: '请先打开「跟随弥娅」。',
  window_unavailable: '形象小窗可见时才会接收表情。',
  manual_display: '当前展示结束后恢复外端跟随。',
  no_expressions: '请在主窗口「设置 → 形象展示」给当前主立绘配至少一张可用的表情图。',
  connecting: '等待本机后端确认小窗已连接。',
  ready: '小窗已连接，等待你的外端文字私聊。弥娅可以选择表情，也可以保持原样。',
}
const settingsOpen = ref(false)
const mediaOpacity = computed(() => (state.value?.style.mediaOpacity ?? 100) / 100)
const background = computed(() => {
  if (!framed.value || !state.value)
    return 'transparent'
  const { backgroundColor, backgroundOpacity } = state.value.style
  return `${backgroundColor}${Math.round(backgroundOpacity * 255 / 100).toString(16).padStart(2, '0')}`
})

function canPresent(el: HTMLElement, id: string) {
  return el.isConnected && presentationId.value === id && failedId.value !== id
    && document.visibilityState === 'visible'
}

function imageLoaded(event: Event) {
  const el = event.currentTarget as HTMLImageElement
  const id = el.dataset.presentation
  if (!id || id !== presentationId.value || failedId.value === id || !el.naturalWidth || !el.naturalHeight)
    return
  visibleStill.value = id
  stillFrames.value = stillFrames.value.filter(frame => frame.id === id)
  // Loading/decoding alone isn't a paint opportunity. Give the visible window
  // a frame between callbacks, then check that this is still the same image.
  requestAnimationFrame(() => requestAnimationFrame(() => {
    if (canPresent(el, id))
      void api?.reportPresentation(id, 'image_paint_ready').catch(() => {})
  }))
}

const pendingVideoFrames = new WeakSet<HTMLVideoElement>()
function videoPlaying(event: Event) {
  const el = event.currentTarget as HTMLVideoElement
  const id = el.dataset.presentation
  if (!id || !el.requestVideoFrameCallback || pendingVideoFrames.has(el))
    return
  pendingVideoFrames.add(el)
  el.requestVideoFrameCallback(() => {
    pendingVideoFrames.delete(el)
    if (!el.paused && canPresent(el, id))
      void api?.reportPresentation(id, 'video_first_frame').catch(() => {})
  })
}

function mediaFailed(event: Event) {
  const el = event.currentTarget as HTMLElement
  const id = el.dataset.presentation
  if (id && el.isConnected && id === presentationId.value) {
    failedId.value = id
    void api?.reportPresentation(id, 'load_failed').catch(() => {})
  }
}

function toggleMode() {
  if (api)
    void run(() => api.setMode(framed.value ? 'transparent' : 'framed'))
}

function hide() {
  if (api)
    void run(() => api.setVisible(false))
}
</script>

<template>
  <main class="viewport" :style="{ backgroundColor: background, '--media-opacity': mediaOpacity }">
    <img
      v-for="frame in stillFrames"
      v-show="visibleStill === frame.id && (!failed || frame.id !== presentationId)"
      :key="frame.id"
      :data-presentation="frame.id"
      class="media"
      :src="`miya-appearance://media/${frame.media.id}`"
      :alt="frame.media.name"
      draggable="false"
      @load="imageLoaded"
      @error="mediaFailed"
    >
    <video
      v-if="selected?.kind === 'video' && presentationId && !failed"
      :key="presentationId"
      :data-presentation="presentationId"
      class="media"
      :src="mediaUrl"
      :aria-label="selected.name"
      autoplay loop muted playsinline
      @playing="videoPlaying"
      @error="mediaFailed"
    />

    <div v-else-if="(state || error) && (!stillFrames.length || (failed && (!visibleStill || visibleStill === presentationId)))" class="empty">
      <strong>{{ failed ? '无法播放这份素材' : '弥娅 · 形象展示' }}</strong>
      <p v-if="failed">
        文件可能已移动，或无法解码。
      </p>
      <button v-if="api && state" type="button" :disabled="busy" @click="run(api.showTemporary)">
        仅这次展示
      </button>
    </div>

    <div v-if="state && api" class="controls" :class="{ expanded: settingsOpen }">
      <div class="drag" title="拖动小窗">
        ⠿ <span>形象窗</span>
      </div>
      <button type="button" :aria-expanded="settingsOpen" @click="settingsOpen = !settingsOpen">
        设置
      </button>
      <button type="button" :disabled="busy" aria-label="关闭形象展示" title="关闭形象展示" @click="hide">
        ×
      </button>
    </div>
    <div v-if="state?.frameStatus === 'presented' && (state.followedPicture || state.externalSource)" class="follow-source">
      {{ state.followedPicture ? '弥娅画下的此刻' : `${externalLabel(state.externalSource!)}私聊 · 弥娅的表情` }}
    </div>
    <section v-if="settingsOpen && state && api" class="settings" aria-label="形象小窗设置">
      <div class="settings-actions">
        <button type="button" :disabled="busy" @click="toggleMode">{{ otherMode }}</button>
        <button type="button" :disabled="busy" @click="run(api.showTemporary)">仅这次展示…</button>
        <button v-if="state.temporary" type="button" :disabled="busy" @click="run(api.clearTemporary)">返回常驻形象</button>
      </div>
      <div class="follow-control">
        <button v-if="!state.managedByMiya" type="button" :aria-pressed="state.followPictures" :disabled="busy || !state.followMiya" @click="run(() => api!.setFollowPictures(!state!.followPictures))">
          {{ state.followPictures ? '展示她分享的新画 · 已开启' : '展示她分享的新画 · 未开启' }}
        </button>
        <button type="button" :aria-pressed="state.managedByMiya" :disabled="busy" @click="run(() => api!.setManagedByMiya(!state!.managedByMiya))">
          {{ state.managedByMiya ? '由弥娅管理 · 收回' : '把小窗交给弥娅' }}
        </button>
        <button type="button" :aria-pressed="state.followExternal" :disabled="busy || (!state.followMiya && !state.managedByMiya)" @click="run(() => api!.setFollowExternal(!state!.followExternal))">
          {{ state.followExternal ? '跟随我的外端私聊 · 已开启' : '跟随我的外端私聊 · 未开启' }}
        </button>
        <small v-if="state.externalUsesOwnerIdentity">沿用弥娅已识别的主人账号，无需为小窗另绑 ID。私聊可以影响本机小窗，平台照常收到文字。</small>
        <small v-if="state.externalFollowStatus !== 'off'" role="status">{{ state.managedByMiya && state.externalFollowStatus === 'ready' ? '弥娅可以随私聊自己画、分享新画和管理小窗。' : externalHints[state.externalFollowStatus] }}</small>
        <small v-if="state.externalLastSource">最近一次外端建议：{{ externalLabel(state.externalLastSource) }}。</small>
        <button type="button" :aria-pressed="state.followMiya" :disabled="busy" @click="run(() => api!.setFollowMiya(!state!.followMiya))">
          {{ state.followMiya ? '跟随弥娅 · 已开启' : '跟随弥娅 · 未开启' }}
        </button>
        <small v-if="state.temporary && state.followMiya">本次手动展示期间不跟随。</small>
        <small v-else-if="state.followMiya && !Object.keys(state.variants).length">请先为主立绘配置表情图。</small>
        <small v-else>她可随桌面聊天挑选已有表情；手动切换会退出跟随。</small>
      </div>
      <small v-if="state.temporary" class="temporary">本次展示：{{ state.temporary.name }}</small>
      <div v-if="hasImageBase && !state.temporary" class="expressions" role="group" aria-label="试切表情">
        <button type="button" :aria-pressed="state.expression === null" :disabled="busy" @click="run(() => api!.previewExpression(null))">主立绘</button>
        <button v-for="item in appearanceExpressions" :key="item.key" type="button" :aria-pressed="state.expression === item.key" :disabled="busy" @click="run(() => api!.previewExpression(item.key))">{{ item.label }}</button>
      </div>
      <small v-if="state.expressionFallback" role="status">表情素材不可用，已回退到主立绘。</small>
      <AppearanceLayoutControls
        :state="state" :busy="busy"
        @style="patch => run(() => api!.setStyle(patch))"
        @size="patch => run(() => api!.setSize(patch))"
        @center="run(api.centerWindow)" @reset="run(api.resetLayout)"
      />
    </section>
    <p v-if="error" class="error" role="alert">
      {{ error }}
    </p>
  </main>
</template>

<style>
html, body, #app { width: 100%; height: 100%; margin: 0; background: transparent; overflow: hidden; }
</style>

<style scoped>
.follow-source { position: absolute; inset: auto 8px 8px; width: max-content; max-width: calc(100% - 16px); padding: 3px 7px; border-radius: 6px; background: #202036cc; color: #fff; font-size: 11px; pointer-events: none; }
.viewport {
  position: relative;
  display: grid;
  height: 100%;
  place-items: center;
  box-sizing: border-box;
  color: #e7eefc;
  font: 13px/1.45 system-ui, sans-serif;
}
.media { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; user-select: none; opacity: var(--media-opacity); }
.empty {
  display: grid;
  justify-items: center;
  gap: 10px;
  padding: 20px 24px;
  background: #121928;
  border: 1px solid #364562;
  border-radius: 10px;
}
.empty p { margin: 0; color: #b7c5de; }
.controls {
  position: absolute;
  top: 8px;
  right: 8px;
  left: 8px;
  display: flex;
  gap: 4px;
  padding: 3px;
  border: 1px solid #364562;
  border-radius: 7px;
  background: #121928ee;
  opacity: 0;
}
.viewport:hover .controls, .controls:focus-within, .controls.expanded, .viewport:has(.empty) .controls { opacity: 1; }
.drag { display: flex; flex: 1; align-items: center; gap: 8px; padding-inline: 8px; user-select: none; -webkit-app-region: drag; }
.settings { position: absolute; inset: 50px 8px auto; max-height: calc(100% - 58px); overflow: auto; padding: 8px; box-sizing: border-box; border: 1px solid #364562; border-radius: 7px; background: #121928; }
.settings-actions { display: flex; flex-wrap: wrap; gap: 4px; margin-bottom: 6px; }
.follow-control { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin: 8px 0; }
.follow-control button[aria-pressed='true'] { border-color: #98b9ff; }
.follow-control small { color: #bdcbe5; }
.expressions { display: flex; flex-wrap: wrap; gap: 4px; margin: 8px 0; }
.expressions button[aria-pressed='true'] { border-color: #98b9ff; }
.temporary { display: block; overflow-wrap: anywhere; }
button {
  font: inherit;
  min-width: 28px;
  min-height: 28px;
  padding: 3px 7px;
  border: 1px solid transparent;
  border-radius: 4px;
  color: inherit;
  background: #22304b;
  cursor: pointer;
}
.controls button { background: transparent; }
button:hover, .controls button:hover { background: #2c3b5b; }
button:focus-visible { outline: 2px solid #98b9ff; }
button:disabled { opacity: 0.6; cursor: default; }
.error { position: absolute; bottom: 8px; margin: 0; padding: 6px 10px; background: #1b2437; border-radius: 6px; }
</style>
