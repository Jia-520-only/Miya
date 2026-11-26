<script setup lang="ts">
import type { CaptureSource } from '@/electron'
import type { DesktopDisplayReceipt, Message } from '@/utils/session'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import API from '@/api/core'
import { useScreenCompanion } from '@/composables/useScreenCompanion'
import { CURRENT_SESSION_ID } from '@/utils/session'

const props = defineProps<{
  receipt: DesktopDisplayReceipt
  invitation: NonNullable<Message['companionInvitation']>
}>()
const { beginCompanion, canListWindows, companionRunning, companionBusy, companionError, companionResult, companionFrameError } = useScreenCompanion()
const windows = ref<Pick<CaptureSource, 'id' | 'name'>[]>([])
const selection = ref('')
const opened = ref(false)
const loading = ref(false)
const responding = ref(false)
const expired = ref(false)
const notice = ref('')
let live = true
let viewToken = 0
let expiryTimer: number | undefined

const inRoom = computed(() => props.receipt.sessionId === (CURRENT_SESSION_ID.value || 'default'))
const available = computed(() => !companionRunning.value && !companionBusy.value && !responding.value)
const visible = () => live && inRoom.value && document.visibilityState === 'visible'
const inviteKey = () => ({ sessionId: props.receipt.sessionId, replyId: props.receipt.replyId })

function closePicker() {
  viewToken++
  opened.value = false
  selection.value = ''
  windows.value = []
  loading.value = false
}

function expire() {
  expired.value = true
  if (opened.value && !responding.value) notice.value = '邀请已经过期，可以再叫弥娅一起看。'
  if (!responding.value) closePicker()
}

function onVisibilityChange() {
  if (!visible()) closePicker()
}

onMounted(() => {
  const remaining = props.invitation.expiresAt - Date.now()
  if (remaining <= 0) expire()
  else expiryTimer = window.setTimeout(expire, remaining)
  document.addEventListener('visibilitychange', onVisibilityChange)
})
watch(inRoom, onVisibilityChange, { flush: 'sync' })
onBeforeUnmount(() => {
  live = false
  window.clearTimeout(expiryTimer)
  document.removeEventListener('visibilitychange', onVisibilityChange)
  closePicker()
})

async function openPicker() {
  if (!visible() || !available.value || Date.now() >= props.invitation.expiresAt || opened.value) return
  const token = ++viewToken
  opened.value = true
  loading.value = true
  notice.value = ''
  try {
    const found = await window.electronAPI?.capture.listWindows()
    if (token !== viewToken || !visible()) return
    if (Array.isArray(found)) windows.value = found.filter(source => source.id.startsWith('window:'))
    if (!windows.value.length) {
      opened.value = false
      notice.value = Array.isArray(found) ? '没有找到可选的桌面窗口。' : '无法列出窗口，请检查屏幕录制权限。'
    }
  } catch {
    if (token === viewToken && visible()) {
      opened.value = false
      notice.value = '这次没能列出窗口。'
    }
  } finally {
    if (token === viewToken) loading.value = false
  }
}

async function accept() {
  if (!opened.value || !visible() || !available.value || Date.now() >= props.invitation.expiresAt) return
  const source = windows.value.find(item => item.id === selection.value)
  if (!source) return
  const token = viewToken
  responding.value = true
  notice.value = ''
  try {
    const sampled = await beginCompanion(source, inviteKey(), () => visible() && token === viewToken)
    if (token === viewToken && visible()) {
      notice.value = sampled
        ? companionFrameError.value
        : companionError.value || companionResult.value || '这次没能开始共享，没有继续采样。'
    }
  } finally {
    props.invitation.dismissed = true
    responding.value = false
    closePicker()
  }
}

async function decline() {
  if (!visible() || responding.value || Date.now() >= props.invitation.expiresAt) return
  closePicker()
  responding.value = true
  notice.value = ''
  try {
    await API.declineScreenCompanion(inviteKey())
    props.invitation.dismissed = true
  } catch (error: any) {
    if (error?.response?.status === 404) expire()
    else if (visible()) notice.value = '没能记录这次选择；窗口仍未共享。'
  } finally {
    responding.value = false
  }
}
</script>

<template>
  <div
    v-if="canListWindows && inRoom && ((!expired && !invitation.dismissed) || notice || responding)"
    class="companion-invitation"
    @click.stop
  >
    <template v-if="!expired && !invitation.dismissed">
      <template v-if="opened">
        <label>
          <span>{{ loading ? '正在列出窗口…' : '只共享你选的这个窗口，不含声音。' }}</span>
          <select v-if="windows.length" v-model="selection" :disabled="!available">
            <option disabled value="">选一个窗口</option>
            <option v-for="source in windows" :key="source.id" :value="source.id">{{ source.name }}</option>
          </select>
        </label>
        <button v-if="windows.length" type="button" :disabled="!selection || !available" @click="accept">确认共享</button>
      </template>
      <button v-else-if="!responding" type="button" :disabled="!available" @click="openPicker">选择窗口</button>
      <button v-if="!responding" type="button" class="secondary" @click="decline">暂不</button>
    </template>
    <span v-if="responding" role="status">正在确认你的选择…</span>
    <span v-else-if="notice" role="status">{{ notice }}</span>
  </div>
</template>

<style scoped>
.companion-invitation {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 12px;
  font-size: 0.875em;
}
.companion-invitation label {
  flex-basis: 100%;
  display: grid;
  gap: 5px;
  margin-bottom: 2px;
}
button, select {
  padding: 5px 9px;
  background: var(--miya-bg-void, #14223a);
  border: 1px solid var(--role-color, #719de6);
  border-radius: 6px;
  color: inherit;
}
button:not(:disabled) { cursor: pointer; }
button.secondary { background: transparent; border-color: transparent; }
select { min-width: 0; max-width: 100%; }
</style>
