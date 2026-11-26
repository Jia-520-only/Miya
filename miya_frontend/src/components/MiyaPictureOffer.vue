<script setup lang="ts">
import type { DesktopDisplayReceipt, Message } from '@/utils/session'
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { apiUrl } from '@/utils/api-url'
import { creativeResponse, creativeUserId } from '@/utils/miya-creative'
import { CURRENT_SESSION_ID } from '@/utils/session'

const props = defineProps<{
  receipt: DesktopDisplayReceipt
  offer: NonNullable<Message['pictureOffer']>
}>()
const emit = defineEmits<{ change: [offer: NonNullable<Message['pictureOffer']>] }>()
const controller = new AbortController()
const preview = ref('')
const busy = ref(false)
const error = ref('')
const inRoom = computed(() => props.receipt.sessionId === (CURRENT_SESSION_ID.value || 'default')
  && props.offer.userId === creativeUserId())
let timer: number | undefined

async function request(action: 'start' | 'status' | 'image') {
  return creativeResponse(await fetch(apiUrl(`/api/desktop/creative/offers/${props.offer.id}/${action}`), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    signal: controller.signal,
    body: JSON.stringify({ session_id: props.receipt.sessionId, user_id: props.offer.userId, reply_id: props.receipt.replyId }),
  }))
}

function stopTimer() {
  window.clearTimeout(timer)
  timer = undefined
}

function closeImage() {
  if (preview.value)
    URL.revokeObjectURL(preview.value)
  preview.value = ''
}

function schedulePoll() {
  stopTimer()
  if (!inRoom.value || controller.signal.aborted || props.offer.state !== 'drawing')
    return
  timer = window.setTimeout(() => void update('status'), 3000)
}

async function update(action: 'start' | 'status') {
  if (busy.value || !inRoom.value || controller.signal.aborted)
    return
  busy.value = true
  error.value = ''
  try {
    const status = await (await request(action)).json()
    emit('change', { ...props.offer, state: status.state, message: status.message })
    await nextTick()
  }
  catch (cause) {
    if (!controller.signal.aborted)
      error.value = cause instanceof Error ? cause.message : '无法连接本机绘图服务。'
  }
  finally {
    busy.value = false
    if (!error.value)
      schedulePoll()
  }
}

async function showImage() {
  if (preview.value)
    return closeImage()
  if (busy.value || !inRoom.value || document.visibilityState !== 'visible')
    return
  busy.value = true
  error.value = ''
  try {
    const blob = await (await request('image')).blob()
    if (inRoom.value && !controller.signal.aborted)
      preview.value = URL.createObjectURL(blob)
  }
  catch (cause) {
    if (!controller.signal.aborted)
      error.value = cause instanceof Error ? cause.message : '无法打开这张图。'
  }
  finally {
    busy.value = false
  }
}

function start() {
  if (document.visibilityState === 'visible')
    void update('start')
}

watch(inRoom, (current) => {
  if (current) {
    schedulePoll()
  }
  else {
    stopTimer()
    closeImage()
  }
}, { immediate: true, flush: 'sync' })
onBeforeUnmount(() => {
  controller.abort()
  stopTimer()
  closeImage()
})
</script>

<template>
  <aside v-if="inRoom && !offer.dismissed" class="picture-offer" aria-label="弥娅的递图卡">
    <strong>弥娅想画给你看</strong>
    <p class="idea">
      {{ offer.prompt }}
    </p>
    <div v-if="offer.state === 'offered'" class="actions">
      <button type="button" :disabled="busy" @click="start">
        让她画 · 本机
      </button>
      <button type="button" :disabled="busy" @click="emit('change', { ...offer, dismissed: true })">
        先不用
      </button>
    </div>
    <p v-else-if="offer.state === 'drawing'" aria-live="polite">
      正在本机排队或绘制；你可以继续聊天。
    </p>
    <div v-else-if="offer.state === 'ready'" class="actions">
      <button type="button" :disabled="busy" @click="showImage">
        {{ preview ? '收起图片' : '点开看图' }}
      </button>
    </div>
    <p v-else-if="offer.message" role="status">
      {{ offer.message }}
    </p>
    <p v-if="error" role="alert">
      {{ error }}
    </p>
    <button v-if="error && offer.state === 'drawing'" type="button" :disabled="busy" @click="update('status')">
      查看状态
    </button>
    <img v-if="preview" :src="preview" alt="弥娅本次绘制的画面" @error="closeImage(); error = '这张图暂时无法显示。'">
  </aside>
</template>

<style scoped>
.picture-offer { margin: 8px 0; padding: 10px; border: 1px solid #789ff955; border-radius: 10px; background: #789ff913; }
.picture-offer p { margin: 5px 0; }
.idea { white-space: pre-wrap; overflow-wrap: anywhere; }
.actions { display: flex; flex-wrap: wrap; gap: 8px; }
button { padding: 4px 8px; border: 1px solid #789ff977; border-radius: 6px; background: #789ff923; color: inherit; cursor: pointer; }
button:disabled { opacity: .6; cursor: default; }
img { display: block; max-width: min(100%, 500px); max-height: 600px; margin-top: 8px; border-radius: 6px; object-fit: contain; }
</style>
