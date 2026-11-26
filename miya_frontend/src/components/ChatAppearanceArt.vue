<script lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'

interface Draft { busy: boolean, message: string }
interface ImageStatus {
  generation_status: string
  generation_active: boolean
  save_status: string
  saved_path: string | null
  presentation_status: string
  artifact_id: string | null
}

// Keep an in-flight click bound to the original tab. Durable facts come from
// the life journal, not this cache, so they are visible after restarting.
const drafts = reactive(new Map<string, Draft>())
const saveLabels: Record<string, string> = {
  saved: '已保存', save_failed: '保存失败', missing: '保存的文件不在原位置', not_saved: '没有保存记录',
}
const presentationLabels: Record<string, string> = {
  not_requested: '未展示', authorized: '已授权，等待呈现回执', presented: '已在形象窗呈现',
  load_failed: '形象窗加载失败，未呈现', unknown_timeout: '没有收到呈现确认',
  unknown_after_restart: '曾授权展示，但未收到呈现确认',
  closed_before_presentation: '关窗前没有确认呈现', replaced_before_presentation: '切换前没有确认呈现',
  interrupted_before_presentation: '中断前没有确认呈现', closed_after_presentation: '已呈现，后来关闭',
  replaced_after_presentation: '已呈现，后来切换', interrupted_after_presentation: '已呈现，后来中断',
}
</script>

<script setup lang="ts">
import { apiUrl } from '@/utils/api-url'
import { CONFIG } from '@/utils/config'

const props = defineProps<{ sessionId: string }>()
const emit = defineEmits<{ close: [] }>()
const prompt = ref('')
const scope = computed(() => ({
  session_id: props.sessionId || 'default',
  user_id: CONFIG.value.ui?.owner_id || '1523878699',
  usg_id: CONFIG.value.ui?.desktop_usg_id || 'desktop_user',
}))
const key = computed(() => JSON.stringify(scope.value))
const draft = computed(() => drafts.get(key.value))
const status = ref<ImageStatus>()
const statusError = ref('')
const generationLabel = computed(() => {
  switch (status.value?.generation_status) {
    case 'generated': return '已生成'
    case 'requested': return status.value?.generation_active ? '生成中，等待 ComfyUI' : '已请求，但没有收到生成确认'
    case 'output_unconfirmed': return '未取得可展示的 PNG'
    case 'not_requested': return '本对话还没有绘图记录'
    default: return '无法确认'
  }
})
let revision = 0
let inFlight = false
let statusPoll: ReturnType<typeof setInterval> | undefined
let unmounted = false

async function request<T>(action: 'generate' | 'authorize' | 'status', body: object): Promise<T> {
  const response = await fetch(apiUrl(`/api/desktop/appearance/chat/${action}`), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(action === 'generate' ? 600_000 : 6000),
  })
  if (response.status === 404 && action === 'status')
    throw new Error('当前后端未提供回执查询，请确认已重启弥娅后端。')
  const result = await response.json()
  if (!response.ok)
    throw new Error(typeof result.detail === 'string' ? result.detail : '本机绘图服务暂时不可用。')
  return result
}

async function refresh(force = false) {
  if (unmounted || (inFlight && !force))
    return
  inFlight = true
  const turn = ++revision
  const original = key.value
  try {
    const next = await request<ImageStatus>('status', scope.value)
    if (turn === revision && key.value === original) {
      status.value = next
      statusError.value = ''
    }
  }
  catch (error) {
    if (turn === revision && key.value === original) {
      statusError.value = error instanceof Error ? error.message : '暂时无法读取回执。'
      status.value = undefined
    }
  }
  finally {
    if (turn === revision)
      inFlight = false
  }
}

onMounted(() => {
  void refresh()
  statusPoll = setInterval(() => {
    if (draft.value?.busy || status.value?.generation_active || ['authorized', 'presented'].includes(status.value?.presentation_status ?? ''))
      void refresh()
  }, 2000)
})
onUnmounted(() => {
  unmounted = true
  revision++
  if (statusPoll !== undefined) clearInterval(statusPoll)
})
watch(key, () => {
  status.value = undefined
  statusError.value = ''
  prompt.value = ''
  void refresh(true)
})

async function generate() {
  const text = prompt.value.trim()
  if (!text || draft.value?.busy || status.value?.generation_active)
    return
  const original = key.value
  const source = scope.value
  if (drafts.size >= 20 && !drafts.has(original)) {
    const removable = [...drafts].find(([, value]) => !value.busy)
    if (removable)
      drafts.delete(removable[0])
  }
  const job = reactive<Draft>({ busy: true, message: '正在提交绘图请求；不会自动打开形象窗。' })
  drafts.set(original, job)
  try {
    await request('generate', { ...source, prompt: text })
    job.message = ''
  }
  catch (error) {
    job.message = error instanceof Error ? error.message : '这次没有取得生成回执。'
  }
  finally {
    job.busy = false
    if (key.value === original) await refresh(true)
  }
}

async function show() {
  const original = key.value
  const api = window.appearanceWindow
  const artifactId = status.value?.artifact_id
  if (!api || !artifactId || draft.value?.busy)
    return
  const job = reactive<Draft>({ busy: true, message: '正在交给形象窗…' })
  drafts.set(original, job)
  try {
    const { grant_id } = await request<{ grant_id: string }>('authorize', { ...scope.value, artifact_id: artifactId })
    if (unmounted || key.value !== original) {
      job.message = '已离开原对话，本次没有打开形象窗。'
      return
    }
    await api.showAuthorized(grant_id)
    job.message = ''
  }
  catch (error) {
    job.message = error instanceof Error ? error.message : '本次展示无法确认。'
  }
  finally {
    job.busy = false
    if (key.value === original) await refresh(true)
  }
}
</script>

<template>
  <form class="chat-art" aria-label="在本对话绘图" @submit.prevent="generate">
    <header><strong>在本对话绘图 · ComfyUI</strong><button type="button" @click="emit('close')">收起</button></header>
    <label>
      绘图提示词
      <textarea v-model="prompt" rows="2" maxlength="2000" placeholder="描写你想生成的画面" />
    </label>
    <div class="actions">
      <button type="button" @click="refresh(true)">刷新回执</button>
      <button type="submit" :disabled="!prompt.trim() || draft?.busy || status?.generation_active">生成图片</button>
      <button v-if="status?.artifact_id" type="button" :disabled="draft?.busy" @click="show">仅这次展示</button>
    </div>
    <p v-if="draft?.message" role="status">{{ draft.message }}</p>
    <p v-if="statusError" role="status">{{ statusError }}</p>
    <dl v-else-if="status" class="receipts" aria-live="polite">
      <dt>生成</dt><dd>{{ generationLabel }}</dd>
      <dt>文件</dt><dd>{{ saveLabels[status.save_status] ?? '无法确认' }}<code v-if="status.saved_path">{{ status.saved_path }}</code></dd>
      <dt>窗口</dt><dd>{{ presentationLabels[status.presentation_status] ?? '无法确认呈现' }}</dd>
    </dl>
    <p v-else>正在读取本对话回执…</p>
    <p v-if="status?.saved_path && !status.artifact_id">可从「形象展示 → 仅这次展示」打开已保存的文件；这是手动展示，不会补记到对话。</p>
  </form>
</template>

<style scoped>
.chat-art { display: grid; gap: 7px; padding: 10px; margin-bottom: 8px; border-radius: 8px; border: 1px solid #7093c26b; background: var(--miya-panel, #182338); color: var(--miya-text, #e9f1ff); }
header, .actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
header { justify-content: space-between; }
label { display: grid; gap: 4px; }
textarea { width: 100%; box-sizing: border-box; resize: vertical; color: inherit; background: #64748b26; border: 1px solid #7093c26b; border-radius: 4px; padding: 6px; }
button { color: inherit; font: inherit; border: 1px solid #7093c26b; border-radius: 4px; padding: 4px 8px; background: #64748b26; cursor: pointer; }
button:disabled { opacity: 0.5; cursor: default; }
p { margin: 0; font-size: 0.85rem; }
.receipts { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 4px 10px; margin: 0; font-size: 0.85rem; }
.receipts dt { font-weight: 600; }
.receipts dd { margin: 0; }
.receipts code { display: block; overflow-wrap: anywhere; user-select: text; }
</style>
