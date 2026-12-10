import { ref } from 'vue'
import API from '@/api/core'
import { proxySetMouth, proxySetState } from '@/utils/live2dProxy'

const audio = ref<HTMLAudioElement | null>(null)
export const isPlaying = ref(false)
let abortController: AbortController | null = null
let currentObjectUrl: string | null = null
let finishPlayback: ((error?: Error) => void) | null = null
let playbackVersion = 0
let mouthSyncTimer: number | null = null
let mouthAudioCtx: AudioContext | null = null
let mouthSource: MediaElementAudioSourceNode | null = null

async function startMouthSync(el: HTMLAudioElement): Promise<void> {
  proxySetState('talking')
  let analyser: AnalyserNode | null = null
  try {
    const context = new AudioContext()
    mouthAudioCtx = context
    await context.resume()
    // Keep the element audible when Web Audio cannot start.
    if (context.state === 'running' && audio.value === el && !el.paused) {
      mouthSource = context.createMediaElementSource(el)
      analyser = context.createAnalyser()
      analyser.fftSize = 256
      mouthSource.connect(analyser)
      analyser.connect(context.destination)
    }
  }
  catch (error) { console.warn('[TTS] Mouth sync unavailable:', error) }
  if (audio.value !== el || el.paused)
    return
  const samples = new Float32Array(analyser?.frequencyBinCount ?? 1)
  let phase = 0
  function tick() {
    if (audio.value !== el || el.paused)
      return
    let amplitude = 0
    if (analyser) {
      analyser.getFloatTimeDomainData(samples)
      for (const sample of samples) amplitude += Math.abs(sample)
      amplitude = Math.min(1, amplitude / samples.length * 5)
    }
    else { amplitude = 0.3 + Math.abs(Math.sin(++phase * 0.3)) * 0.7 }
    proxySetMouth({ ParamMouthOpenY: amplitude })
    mouthSyncTimer = window.setTimeout(tick, 30)
  }
  tick()
}

function cleanup() {
  if (mouthSyncTimer !== null)
    window.clearTimeout(mouthSyncTimer)
  mouthSyncTimer = null
  try {
    mouthSource?.disconnect()
  }
  catch {}
  void mouthAudioCtx?.close().catch(() => {})
  mouthSource = null
  mouthAudioCtx = null
  proxySetState('idle')
  proxySetMouth({ ParamMouthOpenY: 0 })
  isPlaying.value = false
  if (audio.value) {
    audio.value.onplay = null
    audio.value.onended = null
    audio.value.onerror = null
    audio.value.pause()
    audio.value.removeAttribute('src')
    audio.value.load()
    audio.value = null
  }
  if (currentObjectUrl)
    URL.revokeObjectURL(currentObjectUrl)
  currentObjectUrl = null
}

function stopCurrent() {
  playbackVersion++
  abortController?.abort()
  abortController = null
  finishPlayback?.()
  finishPlayback = null
  cleanup()
}

const codeBlocks = /```[\s\S]*?```/g
const inlineCode = /`[^`]+`/g
const excessNewlines = /\n{3,}/g

function stripCodeBlocks(text: string): string {
  return text.replace(codeBlocks, '').replace(inlineCode, '').replace(excessNewlines, '\n\n').trim()
}

/** Resolve only after playback ends, so queued replies cannot interrupt one another. */
export async function speak(text: string, volume = 1): Promise<void> {
  stopCurrent()
  const cleanText = stripCodeBlocks(text)
  if (!cleanText)
    return
  const version = playbackVersion
  const controller = new AbortController()
  abortController = controller
  try {
    const response = await fetch(`${API.endpoint}/tts/speech`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      signal: controller.signal,
      body: JSON.stringify({ model: 'default', input: cleanText, response_format: 'mp3' }),
    })
    if (!response.ok)
      throw new Error(`TTS responded ${response.status}`)
    // The backend returns complete audio. Use its real MIME type, including WAV.
    const blob = await response.blob()
    if (controller.signal.aborted || version !== playbackVersion)
      return
    if (!blob.size || !blob.type.startsWith('audio/'))
      throw new Error('TTS returned invalid audio')
    currentObjectUrl = URL.createObjectURL(blob)
    const el = new Audio(currentObjectUrl)
    el.volume = Math.max(0, Math.min(1, volume))
    audio.value = el
    await new Promise<void>((resolve, reject) => {
      const finish = (error?: Error) => {
        if (finishPlayback !== finish)
          return
        finishPlayback = null
        if (error)
          reject(error)
        else resolve()
      }
      finishPlayback = finish
      el.onplay = () => {
        isPlaying.value = true
        void startMouthSync(el)
      }
      el.onended = () => finish()
      el.onerror = () => finish(new Error(`Audio playback failed (${el.error?.message || el.error?.code || 'decode error'})`))
      // Autoplay and device failures must reach the caller instead of disappearing.
      void el.play().catch(error => finish(error instanceof Error ? error : new Error(String(error))))
    })
  }
  catch (error) {
    if (!controller.signal.aborted && version === playbackVersion) {
      console.error('[TTS] Playback failed:', error)
      throw error
    }
  }
  finally {
    if (version === playbackVersion) {
      abortController = null
      cleanup()
    }
  }
}

const queue: Array<{ text: string, volume: number }> = []
let queueVersion = 0
let processingQueue = false

export function stop() {
  queue.length = 0
  queueVersion++
  processingQueue = false
  stopCurrent()
}

export function queueSpeak(text: string, volume = 1): void {
  const clean = stripCodeBlocks(text)
  if (!clean)
    return
  queue.push({ text: clean, volume })
  if (!processingQueue)
    void drainQueue()
}

export function clearSpeakQueue(): void {
  queue.length = 0
}

async function drainQueue(): Promise<void> {
  processingQueue = true
  const version = queueVersion
  try {
    while (queue.length) {
      if (version !== queueVersion)
        break
      const item = queue.shift()!
      try {
        await speak(item.text, item.volume)
      }
      catch (error) {
        window.dispatchEvent(new CustomEvent('miya-tts-error', { detail: error instanceof Error ? error.message : String(error) }))
      }
    }
  }
  finally {
    if (version === queueVersion)
      processingQueue = false
  }
}
