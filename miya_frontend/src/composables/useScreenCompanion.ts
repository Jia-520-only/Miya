import type { CompanionInvitationReply } from '@/api/core'
import type { CaptureSource } from '@/electron'
import { computed, ref, watch } from 'vue'
import API from '@/api/core'
import { CURRENT_SESSION_ID, MESSAGES, saveMessages } from '@/utils/session'

// Renderer-scoped sharing: navigation doesn't revoke consent, closing the
// renderer does. Never restore a window share from saved preferences.
const companionSources = ref<Pick<CaptureSource, 'id' | 'name'>[]>([])
const canCaptureWindow = !!window.electronAPI?.capture
const canListWindows = !!window.electronAPI?.capture?.listWindows
let activeSource: Pick<CaptureSource, 'id' | 'name'> | null = null
let invitedRoom: string | null = null
const companionSourceId = ref('')
const companionSessionId = ref<string | null>(null)
const companionBusy = ref(false)
const companionSourcesBusy = ref(false)
const companionProactive = ref(false)
const companionQuestion = ref('')
const companionResult = ref('')
const companionError = ref('')
const companionFrameError = ref('')
const companionCaptions = ref<string[]>([])
const companionSampling = ref(false)
const companionResultLabel = ref('陪看状态')
let companionLoopTimer: number | null = null
let companionRunToken = 0

const companionRunning = computed(() => !!companionSessionId.value)
const companionSourceName = computed(() =>
  (companionSessionId.value && activeSource?.name) || companionSources.value.find(source => source.id === companionSourceId.value)?.name || '已选窗口',
)

async function refreshCompanionSources() {
  if (!window.electronAPI?.capture || companionSourcesBusy.value) return
  companionSourcesBusy.value = true
  companionError.value = ''
  try {
    const capture = window.electronAPI.capture
    const found = canListWindows ? await capture.listWindows() : await capture.getSources()
    if (!Array.isArray(found)) {
      companionSources.value = []
      companionError.value = '系统没有返回可用的窗口。请检查屏幕录制权限。'
      return
    }
    companionSources.value = found.filter(source => source.id.startsWith('window:')).map(({ id, name }) => ({ id, name }))
    if (!companionSources.value.some(source => source.id === companionSourceId.value)) {
      companionSourceId.value = ''
    }
    if (!companionSources.value.length) companionError.value = '没有找到可选的桌面窗口。'
  } catch (err: any) {
    companionError.value = err?.message || '读取窗口列表失败'
  } finally {
    companionSourcesBusy.value = false
  }
}

function loadImage(dataUrl: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const image = new Image()
    image.onload = () => resolve(image)
    image.onerror = () => reject(new Error('窗口缩略图无法读取'))
    image.src = dataUrl
  })
}

async function prepareCompanionFrame(dataUrl: string): Promise<string> {
  const image = await loadImage(dataUrl)
  const scale = Math.min(1, 1600 / image.naturalWidth, 1080 / image.naturalHeight)
  const canvas = document.createElement('canvas')
  canvas.width = Math.max(1, Math.round(image.naturalWidth * scale))
  canvas.height = Math.max(1, Math.round(image.naturalHeight * scale))
  const context = canvas.getContext('2d')
  if (!context) throw new Error('无法处理窗口画面。')
  context.drawImage(image, 0, 0, canvas.width, canvas.height)
  let quality = 0.82
  let encoded = canvas.toDataURL('image/jpeg', quality)
  while (encoded.length > 1_850_000 && quality > 0.52) {
    quality -= 0.08
    encoded = canvas.toDataURL('image/jpeg', quality)
  }
  if (encoded.length > 1_850_000) throw new Error('所选窗口画面过大。')
  return encoded
}

function clearCompanionLoop() {
  if (companionLoopTimer !== null) {
    window.clearTimeout(companionLoopTimer)
    companionLoopTimer = null
  }
}

async function endCompanionSession(message = '') {
  const sessionId = companionSessionId.value
  companionRunToken += 1
  clearCompanionLoop()
  companionSessionId.value = null
  activeSource = null
  invitedRoom = null
  companionBusy.value = false
  companionSampling.value = false
  companionCaptions.value = []
  companionQuestion.value = ''
  companionResult.value = message
  companionResultLabel.value = '陪看状态'
  companionError.value = ''
  companionFrameError.value = ''
  if (sessionId) {
    try { await API.endScreenCompanion(sessionId) } catch { /* session expiry is harmless */ }
  }
}

watch(CURRENT_SESSION_ID, session => {
  if (invitedRoom && invitedRoom !== (session || 'default')) void endCompanionSession()
}, { flush: 'sync' })

function scheduleCompanionFrame(token: number) {
  if (token !== companionRunToken || !companionSessionId.value || companionBusy.value) return
  companionLoopTimer = window.setTimeout(() => {
    companionLoopTimer = null
    void sampleCompanionFrame(token)
  }, 2500)
}

function showCompanionSpeech(message: string, deliveryId?: string, question?: string) {
  if (deliveryId && MESSAGES.value.some(item => item.messageId === deliveryId)) return
  if (question) MESSAGES.value.push({ role: 'user', content: question, platform: 'desktop' })
  MESSAGES.value.push({ role: 'assistant', content: message, sender: '弥娅', platform: 'desktop', messageId: deliveryId })
  saveMessages()
}

async function sampleCompanionFrame(token: number) {
  const sessionId = companionSessionId.value
  const sourceId = activeSource?.id
  if (!sessionId || !sourceId || token !== companionRunToken || companionBusy.value) return
  companionSampling.value = true
  try {
    const captured = await window.electronAPI?.capture.captureWindow(sourceId)
    if (token !== companionRunToken || !companionSessionId.value) return
    if (!captured) {
      void endCompanionSession('所选窗口已不可用，陪看已结束。')
      return
    }
    const frame = await prepareCompanionFrame(captured)
    if (token !== companionRunToken) return
    const response = await API.sendScreenCompanionFrame(sessionId, frame)
    if (token !== companionRunToken || companionSessionId.value !== sessionId) return
    companionCaptions.value = response.captions || []
    companionFrameError.value = response.message || ''
    if (response.reaction) {
      companionResultLabel.value = '弥娅的短评'
      companionResult.value = response.reaction
      showCompanionSpeech(response.reaction, response.deliveryId)
    }
    return true
  } catch (err: any) {
    if (token !== companionRunToken || companionSessionId.value !== sessionId) return
    void endCompanionSession(err?.response?.data?.detail || '窗口采样中断，陪看已结束。')
  } finally {
    if (token === companionRunToken && companionSessionId.value === sessionId) {
      companionSampling.value = false
      scheduleCompanionFrame(token)
    }
  }
}

async function startCompanionSession() {
  if (companionRunning.value) {
    await endCompanionSession('陪看已结束。')
    return
  }
  const source = companionSources.value.find(source => source.id === companionSourceId.value)
  if (source) await beginCompanion(source)
}

async function beginCompanion(
  source: Pick<CaptureSource, 'id' | 'name'>,
  invitation?: CompanionInvitationReply,
  stillInView = () => true,
) {
  if (companionRunning.value || companionBusy.value || !canCaptureWindow || !source.id.startsWith('window:') || !stillInView())
    return false
  invitedRoom = invitation?.sessionId ?? null
  const token = ++companionRunToken
  companionBusy.value = true
  companionError.value = ''
  companionResult.value = ''
  let startedSessionId: string | null = null
  try {
    const session = await API.startScreenCompanion(invitation ? { invitation } : { proactive: companionProactive.value })
    if (token !== companionRunToken || !stillInView()) {
      await API.endScreenCompanion(session.sessionId)
      return false
    }
    activeSource = source
    companionSourceId.value = source.id
    companionSessionId.value = session.sessionId
    startedSessionId = session.sessionId
  } catch (err: any) {
    if (token === companionRunToken) companionError.value = err?.response?.data?.detail || err?.message || '陪看启动失败'
  } finally {
    if (token === companionRunToken) {
      companionBusy.value = false
      if (!startedSessionId) invitedRoom = null
    }
  }
  if (!startedSessionId || token !== companionRunToken || companionSessionId.value !== startedSessionId) return false
  return Boolean(await sampleCompanionFrame(token))
}

async function askCompanion() {
  const sessionId = companionSessionId.value
  if (!sessionId || companionBusy.value || companionSampling.value) return
  const token = companionRunToken
  const question = companionQuestion.value.trim()
  clearCompanionLoop()
  companionBusy.value = true
  companionError.value = ''
  try {
    const captured = activeSource && await window.electronAPI?.capture.captureWindow(activeSource.id)
    if (token !== companionRunToken) return
    if (!captured) {
      void endCompanionSession('所选窗口已不可用，陪看已结束。')
      return
    }
    const frame = await prepareCompanionFrame(captured)
    if (token !== companionRunToken) return
    const response = await API.askScreenCompanion(sessionId, frame, question)
    if (token !== companionRunToken) return
    companionResult.value = response.message
    companionResultLabel.value = response.kind === 'captions' ? '陪看状态' : '弥娅的回答'
    if (response.kind === 'reply' && response.message) {
      showCompanionSpeech(response.message, response.deliveryId, question || '你怎么看刚才这一段？')
    }
    companionQuestion.value = ''
  } catch (err: any) {
    if (token === companionRunToken) {
      companionError.value = err?.response?.data?.detail || err?.message || '这次提问没有得到回答'
    }
  } finally {
    if (token === companionRunToken) {
      companionBusy.value = false
      scheduleCompanionFrame(token)
    }
  }
}

export function useScreenCompanion() {
  return {
    canCaptureWindow, canListWindows, companionSources, companionSourceId, companionSessionId, companionRunning, companionSourceName,
    companionBusy, companionSourcesBusy, companionProactive, companionQuestion, companionResult,
    companionResultLabel, companionError, companionFrameError, companionCaptions, companionSampling,
    refreshCompanionSources, startCompanionSession, beginCompanion, endCompanionSession, askCompanion,
  }
}
