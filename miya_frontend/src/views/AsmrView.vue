<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, toRaw, watch } from 'vue'
import { useRouter } from 'vue-router'
import { apiUrl } from '@/utils/api-url'

type Mode = 'whisper' | 'effects' | 'mixed'
type Effect = 'tap' | 'brush' | 'rub' | 'ear_cleaning' | 'custom'
type Provider = 'local_sovits' | 'speech_studio' | 'elevenlabs' | 'local_sample' | 'procedural'
type Phrasing = 'continuous' | 'sentences'
type SpatialMode = 'pan' | 'near_ear' | 'hrtf'
interface DeliveryProfile { id: string, speed?: number, phrasing?: Phrasing, sentence_gap_seconds?: number, sentence_motion?: 'continuous' | 'sentence_gaps' }
interface SampleMetadata { material: string, action: string, spatial_type: 'unspecified' | 'mono_dry' | 'stereo' | 'binaural', source: string, license: string }
interface Sample extends Partial<SampleMetadata> { id: string, title: string, sample_rate?: number, channels?: number, subtype?: string }
interface Feedback { comfort?: number | null, tingles?: number | null, note: string, at_seconds?: number | null }
interface FeedbackMark extends Feedback { id: string, created_at: string, at_seconds: number }
type ComparisonAxis = 'spatial' | 'silence' | 'effects'
interface ComparisonFeedback { preference: 'a' | 'b' | 'tie' | 'undecided', note: string }
interface Comparison {
  id: string
  axis: ComparisonAxis
  baseline_id: string
  a: Render
  b: Render
  feedback?: ComparisonFeedback
}
interface Scene { id: string, mode?: Mode, effect?: Effect, seconds?: number, repeats?: number, position?: string, layout?: string, gap_seconds?: number }
interface WorkbenchDefaults {
  gap_seconds?: number
  effect_mix?: number
  speed?: number
  delivery_profile?: string
  phrasing?: Phrasing
  sentence_gap_seconds?: number
  sentence_motion?: 'continuous' | 'sentence_gaps'
  detail_control?: boolean
  sample_playback?: 'loop' | 'gestures'
  delivery_profiles?: DeliveryProfile[]
  pan_curve?: 'linear' | 'smooth' | 'linger'
  stereo_mode?: 'preserve' | 'balance'
  spatial_mode?: SpatialMode
  proximity?: number
  follow_previous_motion?: boolean
  vary?: boolean
  layout?: string
  scenes?: Scene[]
}
interface Capabilities {
  enabled: boolean
  local_whisper_configured: boolean
  cloud_whisper_configured: boolean
  cloud_effect_configured: boolean
  studio_whisper_configured: boolean
  studio_voice: string
  studio_model: string
  samples: Sample[]
  sample_rate: number
  output_subtype: string
  min_motion_gap_seconds: number
  hrtf?: { available: boolean, experimental: boolean, reason: string }
  defaults?: WorkbenchDefaults
  ui?: Record<string, string | Record<string, string>>
  max_clips: number
  max_text_length: number
  max_duration_seconds: number
  max_audio_bytes: number
}
interface QualityNotice {
  code: string
  severity: 'info' | 'review'
  at_seconds: number
  end_seconds?: number
  count?: number
  period_seconds?: number
  duration_seconds?: number
  peak_dbfs?: number | null
}
interface Quality {
  sample_peak_dbfs: number | null
  oversampled_peak_dbfs: number | null
  rms_dbfs: number | null
  attenuation_db?: number
  analysis_version?: number
  true_peak_estimate_dbtp?: number | null
  integrated_lufs?: number | null
  loudness_status?: 'measured' | 'too_short' | 'below_gate'
  low_level_seconds?: number
  longest_low_level_seconds?: number
  notices?: QualityNotice[]
  notice_count?: number
  notices_truncated?: boolean
}
interface Render {
  id: string
  title: string
  duration_seconds: number
  created_at: string
  sample_rate?: number
  output_subtype?: string
  seed?: number
  quality?: Quality
  recipe?: RenderRequest
  feedback?: Feedback
  feedback_marks?: FeedbackMark[]
  comparison?: { id: string, axis: ComparisonAxis, variant: 'a' | 'b', paired_render_id: string }
  warnings?: string[]
  speech_cache?: { reused_segments: number, synthesized_segments: number, forced_segments: number }
  clips: { kind: string, provider: Provider, channels?: number, start_seconds: number, duration_seconds: number, sentence_count?: number, sentences?: { text: string, silent: boolean, start_seconds?: number }[], silent_warning?: boolean }[]
}
interface RenderRequest { title: string, clips: Clip[], seed?: number }
interface SessionChunk { index: number, render_id: string, duration_seconds: number, ready: boolean }
interface SessionState { id: string, title: string, status: 'queued' | 'generating' | 'ready' | 'complete' | 'cancelled' | 'error', total_blocks: number, ready_blocks: number, current_block: number | null, duration_seconds: number, max_duration_seconds: number, fade_after_seconds: number | null, fade_duration_seconds: number, chunks: SessionChunk[], error?: string | null }
interface Clip {
  kind: 'whisper' | 'effect'
  provider: Provider
  text?: string
  effect?: Effect
  sample_id?: string
  duration_seconds?: number
  pan_start: number
  pan_end: number
  gain: number
  gap_seconds: number
  model?: string
  voice?: string
  instructions?: string
  speed?: number
  phrasing?: Phrasing
  sentence_gap_seconds?: number
  sample_variants?: string[]
  vary?: boolean
  pan_curve?: 'linear' | 'smooth' | 'linger'
  stereo_mode?: 'preserve' | 'balance'
  spatial_mode?: SpatialMode
  proximity?: number
  placement?: 'after' | 'under_previous'
  follow_previous_motion?: boolean
  regenerate_sentences?: number[]
  source_ids?: string[]
  effect_source_id?: string
  sentence_motion?: 'continuous' | 'sentence_gaps'
  detail_control?: boolean
  sample_playback?: 'loop' | 'gestures'
}

const router = useRouter()
const mode = ref<Mode>('effects')
const title = ref('弥娅的轻声时光')
const text = ref('亲爱的，今天辛苦了。现在，陪我一起慢慢放松下来吧。')
const voice = ref<Provider>('local_sovits')
const studioModel = ref('higgs')
const studioVoice = ref('')
const studioInstructions = ref('')
const studioVoices = ref<string[]>([])
const effectProvider = ref<Provider>('procedural')
const effect = ref<Effect>('brush')
const effectText = ref('')
const sampleId = ref('')
const seconds = ref(8)
const repeats = ref(3)
const position = ref('sweep')
const volume = ref(0.65)
const capabilities = ref<Capabilities | null>(null)
const history = ref<Render[]>([])
const selected = ref<Render | null>(null)
const loading = ref(true)
const generating = ref(false)
const uploading = ref(false)
const error = ref('')
const scene = ref('free')
const layout = ref('alternating')
const gap = ref(1.2)
const effectMix = ref(0.35)
const speed = ref(0.85)
const deliveryProfile = ref('custom')
const phrasing = ref<Phrasing>('continuous')
const sentenceGap = ref(0.65)
const panCurve = ref<'linear' | 'smooth' | 'linger'>('linger')
const preserveStereo = ref(true)
const spatialMode = ref<SpatialMode>('pan')
const proximity = ref(0.85)
const followVoice = ref(true)
const vary = ref(true)
const sampleVariants = ref<string[]>([])
const seed = ref('')
const sentenceMotion = ref<'continuous' | 'sentence_gaps'>('continuous')
const detailControl = ref(false)
const samplePlayback = ref<'loop' | 'gestures'>('loop')
const sampleMetadata = ref<SampleMetadata>({ material: '', action: '', spatial_type: 'unspecified', source: '', license: '' })
const metadataStatus = ref('')
const savingMetadata = ref(false)
const selectedSample = computed(() => capabilities.value?.samples.find(item => item.id === sampleId.value))
watch(selectedSample, (sample) => {
  sampleMetadata.value = { material: sample?.material ?? '', action: sample?.action ?? '', spatial_type: sample?.spatial_type ?? 'unspecified', source: sample?.source ?? '', license: sample?.license ?? '' }
  metadataStatus.value = ''
})
const comfort = ref<number | null>(null)
const tingles = ref<number | null>(null)
const feedbackTime = ref<number | null>(null)
const player = ref<HTMLAudioElement | null>(null)
const feedbackNote = ref('')
const feedbackStatus = ref('')
const savingFeedback = ref(false)
const analyzingQuality = ref(false)
const qualityError = ref('')
const comparison = ref<Comparison | null>(null)
const comparisonAxis = ref<ComparisonAxis>('spatial')
const comparisonSpatial = ref<SpatialMode>('pan')
const comparisonProximity = ref(0.85)
const comparisonGap = ref(0.35)
const comparisonEffectLevel = ref(0)
const comparisonPreference = ref<ComparisonFeedback['preference']>('undecided')
const comparisonNote = ref('')
const comparisonStatus = ref('')
const savingComparison = ref(false)
const pendingSeek = ref<number | null>(null)
const session = ref<SessionState | null>(null)
const sessionTimer = ref<number | null>(null)
const sessionFadeTimer = ref<number | null>(null)
const sessionFade = ref<number | null>(null)
const sessionDurationMinutes = ref(30)
const sessionPlayer = ref<HTMLAudioElement | null>(null)
const sessionPlaybackEnabled = ref(false)
const sessionPlayingIndex = ref<number | null>(null)
const sessionLoadedIndex = ref<number | null>(null)
const sessionPlayed = ref<number[]>([])
const sessionPlaybackStartedAt = ref<number | null>(null)
const sessionPlaybackFinished = ref(false)
const sessionFadeOptions = computed(() => [30, 60, 300, 600, 1200].filter(seconds => seconds <= sessionDurationMinutes.value * 60))
const sortedMarks = computed(() => [...(selected.value?.feedback_marks ?? [])].sort((a, b) => a.at_seconds - b.at_seconds))
watch(sessionDurationMinutes, (minutes) => {
  if (sessionFade.value && sessionFade.value > minutes * 60)
    sessionFade.value = null
})
const comparisonBlocked = computed(() => {
  const recipe = selected.value?.recipe
  if (!recipe)
    return label('comparison_missing_recipe')
  if (recipe.clips.some(clip => clip.kind === 'whisper' ? !clip.source_ids?.length : !clip.effect_source_id))
    return label('comparison_legacy')
  if (comparisonAxis.value === 'silence' && !recipe.clips.some(clip => clip.kind === 'whisper' && (clip.source_ids?.length ?? 0) > 1))
    return label('comparison_needs_sentences')
  if (comparisonAxis.value === 'effects' && !recipe.clips.some(clip => clip.kind === 'effect' && clip.gain > 0))
    return label('comparison_needs_effects')
  if (comparisonAxis.value === 'spatial' && !selected.value?.clips.some(clip => clip.channels === 1))
    return label('comparison_needs_mono')
  if (comparisonAxis.value === 'spatial' && comparisonSpatial.value === 'hrtf' && !capabilities.value?.hrtf?.available)
    return label('hrtf_unavailable') + (capabilities.value?.hrtf?.reason ?? '')
  return ''
})
function label(key: string): string {
  const value = capabilities.value?.ui?.[key]
  return typeof value === 'string' ? value : ''
}
function labelWith(key: string, values: Record<string, string | number>) {
  return Object.entries(values).reduce((value, [name, replacement]) => value.replace(`{${name}}`, String(replacement)), label(key))
}
watch(selected, (record) => {
  player.value?.pause()
  pendingSeek.value = null
  comfort.value = record?.feedback?.comfort ?? null
  tingles.value = record?.feedback?.tingles ?? null
  feedbackTime.value = record?.feedback?.at_seconds ?? null
  feedbackNote.value = record?.feedback?.note ?? ''
  feedbackStatus.value = ''
  qualityError.value = ''
  if (record?.recipe && !record.comparison) {
    const monoIndex = record.clips.findIndex(clip => clip.channels === 1)
    const mono = record.recipe.clips[monoIndex]
    comparisonSpatial.value = mono?.spatial_mode === 'near_ear' ? 'pan' : 'near_ear'
    comparisonProximity.value = mono?.proximity ?? 0.85
    const sentenceClip = record.recipe.clips.find(clip => (clip.source_ids?.length ?? 0) > 1)
    comparisonGap.value = sentenceClip?.sentence_gap_seconds === 0.35 ? 0.65 : 0.35
  }
})
watch(() => selected.value?.comparison?.id, async (id) => {
  comparisonStatus.value = ''
  if (!id) {
    comparison.value = null
    return
  }
  if (comparison.value?.id === id)
    return
  comparison.value = null
  try {
    const group = await request<Comparison>(`/comparisons/${id}`)
    if (selected.value?.comparison?.id === id)
      comparison.value = group
  }
  catch (e) {
    if (selected.value?.comparison?.id === id)
      error.value = e instanceof Error ? e.message : label('comparison_failed')
  }
})
watch(comparison, (group) => {
  comparisonPreference.value = group?.feedback?.preference ?? 'undecided'
  comparisonNote.value = group?.feedback?.note ?? ''
})
const paragraphBreak = /\n+/
const seedPattern = /^\d+$/
const sentenceBoundary = /[。！？!?；;]+["'”’」』）)]*/g
const paragraphs = computed(() => text.value.split(paragraphBreak).map(line => line.trim()).filter(Boolean))
const sentenceCount = computed(() => {
  if (phrasing.value !== 'sentences')
    return 1
  return text.value.match(sentenceBoundary)?.length || (text.value.trim() ? 1 : 0)
})
const hasWhisper = computed(() => mode.value !== 'effects')
const hasEffects = computed(() => mode.value !== 'whisper')
const effectOptions = computed(() => {
  const options: { value: Effect, label: string }[] = [
    { value: 'tap', label: '轻敲' },
    { value: 'brush', label: '刷拭' },
    { value: 'rub', label: '摩擦' },
  ]
  if (effectProvider.value === 'elevenlabs')
    options.push({ value: 'ear_cleaning', label: '模拟掏耳' }, { value: 'custom', label: '自定义声音' })
  return options
})
const blocked = computed(() => {
  const caps = capabilities.value
  if (!caps)
    return '正在连接声音工作台。'
  if (!caps.enabled)
    return 'ASMR 功能尚未启用。'
  if (seed.value.trim() && (!seedPattern.test(seed.value.trim()) || Number(seed.value) > 4294967295))
    return label('seed_invalid')
  if (!Number.isFinite(gap.value) || gap.value < 0 || gap.value > 10
    || !Number.isFinite(effectMix.value) || effectMix.value < 0 || effectMix.value > 1
    || !Number.isFinite(speed.value) || speed.value < 0.5 || speed.value > 1.5 || sampleVariants.value.length > 8
    || !Number.isFinite(proximity.value) || proximity.value < 0 || proximity.value > 1) {
    return label('settings_invalid')
  }
  if (hasWhisper.value) {
    if (!Number.isFinite(sentenceGap.value) || sentenceGap.value < 0 || sentenceGap.value > 2)
      return label('settings_invalid')
    if (sentenceMotion.value === 'sentence_gaps' && sentenceCount.value > 1
      && sentenceGap.value < caps.min_motion_gap_seconds) {
      return labelWith('sentence_motion_gap_invalid', { seconds: caps.min_motion_gap_seconds })
    }
    if (!paragraphs.value.length)
      return '写下想让弥娅轻声说的话。'
    if (paragraphs.value.some(line => line.length > caps.max_text_length))
      return '单段台词过长，请换行分段。'
    if (voice.value === 'local_sovits' && !caps.local_whisper_configured)
      return '本地耳语待配置：请设置弥娅的耳语参考音频。'
    if (voice.value === 'speech_studio' && (!caps.studio_whisper_configured || !studioVoice.value.trim()))
      return '请先在声音配置中启用 Speech Studio，并选择声音库中的声音。'
    if (voice.value === 'elevenlabs' && !caps.cloud_whisper_configured)
      return '云端耳语待配置：请设置 API Key 和音色编号。'
  }
  if (hasEffects.value) {
    if (!Number.isFinite(seconds.value) || seconds.value < 0.5 || seconds.value > 30)
      return '每段音效请设置为 0.5–30 秒。'
    if (mode.value === 'effects' && (!Number.isInteger(repeats.value) || repeats.value < 1))
      return '片段数量请填写正整数。'
    if (effectProvider.value === 'elevenlabs' && !caps.cloud_effect_configured)
      return '云端音效待配置：请设置 API Key。'
    if (effectProvider.value === 'local_sample' && !sampleId.value)
      return '导入或选择一段 WAV 音效素材。'
    if (effectProvider.value === 'elevenlabs' && effect.value === 'custom' && !effectText.value.trim())
      return '描述想生成的声音。'
    if (effectProvider.value === 'procedural' && !['tap', 'brush', 'rub'].includes(effect.value))
      return '请选择轻敲、刷拭或摩擦。'
  }
  const count = mode.value === 'effects' ? repeats.value : paragraphs.value.length * (mode.value === 'mixed' ? 2 : 1)
  if (count > caps.max_clips)
    return `最多安排 ${caps.max_clips} 个声音片段，请减少分段。`
  if (hasEffects.value && (mode.value === 'effects' ? repeats.value : paragraphs.value.length) * (seconds.value + gap.value) > caps.max_duration_seconds)
    return '音效总时长超过作品上限，请减少片段或缩短音效。'
  return ''
})
const usesCloud = computed(() => (hasWhisper.value && voice.value === 'elevenlabs') || (hasEffects.value && effectProvider.value === 'elevenlabs'))
const sourceLabels: Record<Provider, string> = {
  local_sovits: '本地参考音频引导耳语',
  speech_studio: 'Speech Studio 本地耳语',
  elevenlabs: '云端 AI 生成',
  local_sample: '本地音效素材',
  procedural: '程序合成预览',
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(apiUrl(`/api/asmr${path}`), init)
  const data = await response.json()
  if (!response.ok)
    throw new Error(typeof data.detail === 'string' ? data.detail : '声音请求失败，请检查输入和后端服务。')
  return data as T
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [caps, records] = await Promise.all([
      request<Capabilities>('/capabilities'),
      request<{ renders: Render[] }>('/renders'),
    ])
    capabilities.value = caps
    const defaults = caps.defaults
    if (defaults) {
      gap.value = defaults.gap_seconds ?? gap.value
      effectMix.value = defaults.effect_mix ?? effectMix.value
      speed.value = defaults.speed ?? speed.value
      deliveryProfile.value = defaults.delivery_profile ?? deliveryProfile.value
      phrasing.value = defaults.phrasing ?? phrasing.value
      sentenceGap.value = defaults.sentence_gap_seconds ?? sentenceGap.value
      sentenceMotion.value = defaults.sentence_motion ?? sentenceMotion.value
      detailControl.value = defaults.detail_control ?? detailControl.value
      samplePlayback.value = defaults.sample_playback ?? samplePlayback.value
      panCurve.value = defaults.pan_curve ?? panCurve.value
      preserveStereo.value = defaults.stereo_mode !== 'balance'
      spatialMode.value = defaults.spatial_mode ?? spatialMode.value
      if (spatialMode.value === 'hrtf' && !caps.hrtf?.available)
        spatialMode.value = 'near_ear'
      proximity.value = defaults.proximity ?? proximity.value
      followVoice.value = defaults.follow_previous_motion ?? followVoice.value
      vary.value = defaults.vary ?? vary.value
      layout.value = defaults.layout ?? layout.value
    }
    studioModel.value = caps.studio_model || 'higgs'
    studioVoice.value = caps.studio_voice || ''
    if (caps.studio_whisper_configured && !caps.local_whisper_configured)
      voice.value = 'speech_studio'
    history.value = records.renders
    sampleId.value = caps.samples[0]?.id || ''
    selected.value = records.renders[0] || null
    try {
      const response = await fetch(apiUrl('/tts/speech-studio'))
      if (response.ok) {
        const status = await response.json() as { voices: { name: string }[] }
        studioVoices.value = status.voices.map(item => item.name)
      }
    }
    catch { /* The configured voice remains usable when library discovery is unavailable. */ }
  }
  catch (e) { error.value = e instanceof Error ? e.message : '声音工作台连接失败。' }
  finally { loading.value = false }
}

function pan(index: number): { pan_start: number, pan_end: number } {
  if (position.value === 'center')
    return { pan_start: 0, pan_end: 0 }
  if (position.value === 'alternate') {
    const side = index % 2 ? 0.8 : -0.8
    return { pan_start: side, pan_end: side }
  }
  return index % 2 ? { pan_start: 0.85, pan_end: -0.85 } : { pan_start: -0.85, pan_end: 0.85 }
}

function applyScene() {
  const preset = capabilities.value?.defaults?.scenes?.find(item => item.id === scene.value)
  if (!preset)
    return
  if (preset.mode)
    mode.value = preset.mode
  if (preset.effect)
    effect.value = preset.effect
  if (preset.seconds !== undefined)
    seconds.value = preset.seconds
  if (preset.repeats !== undefined)
    repeats.value = preset.repeats
  if (preset.position)
    position.value = preset.position
  if (preset.layout)
    layout.value = preset.layout
  if (preset.gap_seconds !== undefined)
    gap.value = preset.gap_seconds
  const scripts = capabilities.value?.ui?.scripts
  const script = scripts && typeof scripts === 'object' ? scripts[scene.value] : undefined
  if (script)
    text.value = script
}

function applyDeliveryProfile() {
  const preset = capabilities.value?.defaults?.delivery_profiles?.find(item => item.id === deliveryProfile.value)
  if (!preset || preset.id === 'custom')
    return
  if (preset.speed !== undefined && voice.value !== 'elevenlabs')
    speed.value = preset.speed
  phrasing.value = preset.phrasing ?? 'continuous'
  sentenceGap.value = preset.sentence_gap_seconds ?? sentenceGap.value
  sentenceMotion.value = preset.sentence_motion ?? 'continuous'
}

async function generate() {
  if (blocked.value || generating.value)
    return
  const clips: Clip[] = []
  function add(kind: 'whisper' | 'effect', words = '') {
    const underlay = mode.value === 'mixed' && kind === 'effect' && layout.value === 'underlay'
    const pairIndex = mode.value === 'mixed' ? Math.floor(clips.length / 2) : clips.length
    clips.push({
      kind,
      provider: kind === 'whisper' ? voice.value : effectProvider.value,
      ...(kind === 'whisper' && voice.value === 'speech_studio'
        ? {
            model: studioModel.value,
            voice: studioVoice.value,
            instructions: studioInstructions.value,
          }
        : {}),
      ...(kind === 'whisper'
        ? {
            text: words,
            phrasing: phrasing.value,
            sentence_gap_seconds: sentenceGap.value,
            sentence_motion: phrasing.value === 'sentences' ? sentenceMotion.value : 'continuous',
            detail_control: detailControl.value,
            ...(voice.value !== 'elevenlabs' ? { speed: speed.value } : {}),
          }
        : {
            effect: effect.value,
            text: effectText.value,
            sample_id: sampleId.value,
            duration_seconds: seconds.value,
            ...(effectProvider.value === 'local_sample' ? { sample_variants: sampleVariants.value, vary: vary.value, sample_playback: samplePlayback.value } : {}),
          }),
      ...pan(pairIndex),
      pan_curve: panCurve.value,
      stereo_mode: preserveStereo.value ? 'preserve' : 'balance',
      spatial_mode: spatialMode.value,
      proximity: proximity.value,
      placement: underlay ? 'under_previous' : 'after',
      follow_previous_motion: underlay && followVoice.value,
      gain: volume.value * (mode.value === 'mixed' && kind === 'effect' ? effectMix.value : 1),
      gap_seconds: underlay ? 0 : gap.value,
    })
  }
  if (mode.value === 'effects') {
    for (let i = 0; i < repeats.value; i++) add('effect')
  }
  else {
    for (const paragraph of paragraphs.value) {
      add('whisper', paragraph)
      if (mode.value === 'mixed')
        add('effect')
    }
  }
  await renderRequest({ title: title.value.trim() || '弥娅的 ASMR', clips, ...(seed.value.trim() ? { seed: Number(seed.value) } : {}) })
}

async function renderRequest(body: RenderRequest) {
  if (generating.value)
    return
  generating.value = true
  error.value = ''
  try {
    const record = await request<Render>('/renders', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    history.value.unshift(record)
    selected.value = record
  }
  catch (e) { error.value = e instanceof Error ? e.message : '声音生成失败。' }
  finally { generating.value = false }
}

function sessionBody(): RenderRequest {
  const clips: Clip[] = []
  function add(kind: 'whisper' | 'effect', words = '') {
    const underlay = mode.value === 'mixed' && kind === 'effect' && layout.value === 'underlay'
    const pairIndex = mode.value === 'mixed' ? Math.floor(clips.length / 2) : clips.length
    clips.push({
      kind,
      provider: kind === 'whisper' ? voice.value : effectProvider.value,
      ...(kind === 'whisper' && voice.value === 'speech_studio' ? { model: studioModel.value, voice: studioVoice.value, instructions: studioInstructions.value } : {}),
      ...(kind === 'whisper' ? { text: words, phrasing: phrasing.value, sentence_gap_seconds: sentenceGap.value, sentence_motion: phrasing.value === 'sentences' ? sentenceMotion.value : 'continuous', detail_control: detailControl.value, ...(voice.value !== 'elevenlabs' ? { speed: speed.value } : {}) } : { effect: effect.value, text: effectText.value, sample_id: sampleId.value, duration_seconds: seconds.value, ...(effectProvider.value === 'local_sample' ? { sample_variants: sampleVariants.value, vary: vary.value, sample_playback: samplePlayback.value } : {}) }),
      ...pan(pairIndex),
      pan_curve: panCurve.value,
      stereo_mode: preserveStereo.value ? 'preserve' : 'balance',
      spatial_mode: spatialMode.value,
      proximity: proximity.value,
      placement: underlay ? 'under_previous' : 'after',
      follow_previous_motion: underlay && followVoice.value,
      gain: volume.value * (mode.value === 'mixed' && kind === 'effect' ? effectMix.value : 1),
      gap_seconds: underlay ? 0 : gap.value,
    })
  }
  if (mode.value === 'effects') {
    for (let i = 0; i < repeats.value; i++) add('effect')
  }
  else {
    for (const paragraph of paragraphs.value) {
      add('whisper', paragraph)
      if (mode.value === 'mixed')
        add('effect')
    }
  }
  return { title: title.value.trim() || '弥娅陪你待一会儿', clips, ...(seed.value.trim() ? { seed: Number(seed.value) } : {}) }
}

async function startSession() {
  if (generating.value || ['queued', 'generating', 'ready'].includes(session.value?.status || ''))
    return
  try {
    const body = sessionBody()
    const maxDurationSeconds = sessionDurationMinutes.value * 60
    const created = await request<SessionState>('/sessions', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({
      ...body,
      max_duration_seconds: maxDurationSeconds,
      block_duration_seconds: 120,
      fade_after_seconds: sessionFade.value === null ? null : maxDurationSeconds - sessionFade.value,
      fade_duration_seconds: sessionFade.value ?? 8,
    }) })
    stopSessionPlayback()
    session.value = created
    sessionPlaybackEnabled.value = false
    sessionPlayingIndex.value = null
    sessionLoadedIndex.value = null
    sessionPlayed.value = []
    sessionPlaybackStartedAt.value = null
    sessionPlaybackFinished.value = false
    pollSession()
  }
  catch (e) { error.value = e instanceof Error ? e.message : '实时陪伴启动失败。' }
}

async function playSessionChunk(index: number) {
  if (sessionPlaybackFinished.value || session.value?.status === 'cancelled')
    return
  const id = session.value?.id
  const chunk = session.value?.chunks.find(item => item.index === index && item.ready)
  const audio = sessionPlayer.value
  if (!chunk || !audio)
    return
  sessionPlaybackEnabled.value = true
  sessionPlayingIndex.value = index
  sessionLoadedIndex.value = index
  audio.src = apiUrl(`/api/asmr/renders/${chunk.render_id}/audio`)
  audio.load()
  try {
    await audio.play()
    if (session.value?.id !== id || sessionPlaybackFinished.value)
      return
    sessionPlayed.value = [...new Set([...sessionPlayed.value, index])]
    if (sessionPlaybackStartedAt.value === null)
      sessionPlaybackStartedAt.value = performance.now()
  }
  catch {
    if (session.value?.id !== id || sessionPlaybackFinished.value)
      return
    sessionPlaybackEnabled.value = false
    sessionPlayingIndex.value = null
    error.value = '浏览器阻止了自动播放，请点击“开始播放”。'
  }
  scheduleSessionFade()
}

async function startSessionPlayback() {
  if (!session.value || sessionPlaybackFinished.value || session.value.status === 'cancelled')
    return
  const next = session.value.chunks.find(chunk => chunk.ready && !sessionPlayed.value.includes(chunk.index))
    ?? session.value.chunks.find(chunk => chunk.ready)
  if (next)
    await playSessionChunk(next.index)
}

function onSessionChunkEnded() {
  sessionPlayingIndex.value = null
  if (sessionPlaybackFinished.value)
    return
  const next = session.value?.chunks.find(chunk => chunk.ready && !sessionPlayed.value.includes(chunk.index))
  if (next && sessionPlaybackEnabled.value) {
    void playSessionChunk(next.index)
  }
  else if (session.value?.status === 'complete' || session.value?.status === 'cancelled' || session.value?.status === 'error') {
    stopSessionPlayback()
  }
}

function pollSession() {
  if (sessionTimer.value)
    window.clearTimeout(sessionTimer.value)
  const id = session.value?.id
  if (!id)
    return
  request<SessionState>(`/sessions/${id}`).then((state) => {
    if (session.value?.id !== id)
      return
    if (sessionPlaybackFinished.value && state.status !== 'cancelled' && session.value.status === 'cancelled')
      return
    session.value = state
    if (sessionPlaybackEnabled.value && sessionPlayingIndex.value === null) {
      const next = state.chunks.find(chunk => chunk.ready && !sessionPlayed.value.includes(chunk.index))
      if (next)
        void playSessionChunk(next.index)
    }
    if (!['complete', 'cancelled', 'error'].includes(state.status))
      sessionTimer.value = window.setTimeout(pollSession, 700)
  }).catch(() => {
    if (session.value?.id === id) {
      error.value = '实时陪伴状态读取失败。'
      sessionTimer.value = window.setTimeout(pollSession, 2000)
    }
  })
}

async function cancelSession() {
  const id = session.value?.id
  if (!id)
    return
  stopSessionPlayback()
  try {
    const state = await request<SessionState>(`/sessions/${id}/cancel`, { method: 'POST' })
    if (session.value?.id !== id)
      return
    session.value = state
    if (sessionTimer.value)
      window.clearTimeout(sessionTimer.value)
  }
  catch (e) { error.value = e instanceof Error ? e.message : '实时陪伴取消失败。' }
}

function stopSessionPlayback() {
  sessionPlaybackFinished.value = true
  sessionPlaybackEnabled.value = false
  sessionPlayingIndex.value = null
  sessionPlayer.value?.pause()
  if (sessionFadeTimer.value !== null) {
    window.clearTimeout(sessionFadeTimer.value)
    sessionFadeTimer.value = null
  }
}

function scheduleSessionFade() {
  if (!session.value || !sessionPlayer.value || sessionPlaybackStartedAt.value === null)
    return
  if (sessionFadeTimer.value)
    window.clearTimeout(sessionFadeTimer.value)
  const duration = session.value.fade_duration_seconds
  const fadeStart = session.value.fade_after_seconds ?? session.value.max_duration_seconds
  const tick = () => {
    const audio = sessionPlayer.value
    const started = sessionPlaybackStartedAt.value
    if (!audio || started === null || !sessionPlaybackEnabled.value)
      return
    const elapsed = (performance.now() - started) / 1000
    if (elapsed >= session.value!.max_duration_seconds) {
      void cancelSession()
      return
    }
    audio.volume = session.value!.fade_after_seconds === null
      || elapsed < fadeStart
      ? 1
      : Math.max(0, 1 - (elapsed - fadeStart) / duration)
    sessionFadeTimer.value = window.setTimeout(tick, 200)
  }
  tick()
}

function sessionAudioLoaded() {
  scheduleSessionFade()
}

function onSessionPlay() {
  if (sessionPlaybackFinished.value || session.value?.status === 'cancelled') {
    sessionPlayer.value?.pause()
    return
  }
  sessionPlaybackEnabled.value = true
  sessionPlayingIndex.value = sessionLoadedIndex.value
  if (sessionPlaybackStartedAt.value === null)
    sessionPlaybackStartedAt.value = performance.now()
  if (sessionLoadedIndex.value !== null)
    sessionPlayed.value = [...new Set([...sessionPlayed.value, sessionLoadedIndex.value])]
  scheduleSessionFade()
}

async function rerenderSentence(clipIndex: number, sentenceIndex: number) {
  if (!selected.value?.recipe || generating.value)
    return
  const recipe = structuredClone(toRaw(selected.value.recipe)) as RenderRequest
  const clip = recipe.clips[clipIndex]
  if (!clip || clip.kind !== 'whisper' || clip.phrasing !== 'sentences' || !clip.source_ids?.length)
    return
  clip.regenerate_sentences = [sentenceIndex]
  await renderRequest(recipe)
}

async function createComparison() {
  const record = selected.value
  if (!record || generating.value || comparisonBlocked.value)
    return
  generating.value = true
  error.value = ''
  try {
    const group = await request<Comparison>('/comparisons', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ baseline_id: record.id, axis: comparisonAxis.value, spatial_mode: comparisonSpatial.value, proximity: comparisonProximity.value, sentence_gap_seconds: comparisonGap.value, effect_level: comparisonEffectLevel.value }),
    })
    history.value.unshift(group.b, group.a)
    comparison.value = group
    selected.value = group.a
  }
  catch (e) { error.value = e instanceof Error ? e.message : label('comparison_failed') }
  finally { generating.value = false }
}

async function playComparison(variant: 'a' | 'b') {
  const record = comparison.value?.[variant]
  if (!record)
    return
  player.value?.pause()
  pendingSeek.value = 0
  selected.value = record
  await nextTick()
  if (selected.value?.id !== record.id)
    return
  seekTo(0)
  try {
    await player.value?.play()
  }
  catch { error.value = label('playback_failed') }
}

function seekTo(seconds: number) {
  const audio = player.value
  if (!audio || audio.readyState === 0) {
    pendingSeek.value = seconds
    return
  }
  audio.currentTime = Math.max(0, Math.min(seconds, audio.duration || 0))
  pendingSeek.value = null
}

function restoreSeek() {
  if (pendingSeek.value !== null)
    seekTo(pendingSeek.value)
}

function qualityNoticeText(notice: QualityNotice) {
  return labelWith(`quality_notice_${notice.code}`, {
    count: notice.count ?? 0,
    period: (notice.period_seconds ?? 0).toFixed(2),
    duration: ((notice.end_seconds ?? notice.at_seconds) - notice.at_seconds).toFixed(2),
    seconds: (notice.duration_seconds ?? 0).toFixed(2),
    peak: notice.peak_dbfs?.toFixed(1) ?? '—',
  }) || notice.code
}

function inspectQualityNotice(notice: QualityNotice) {
  seekTo(Math.max(0, notice.at_seconds - 0.15))
  feedbackTime.value = Math.floor(notice.at_seconds * 100) / 100
}

async function analyzeQuality() {
  const record = selected.value
  if (!record || analyzingQuality.value)
    return
  analyzingQuality.value = true
  qualityError.value = ''
  try {
    const quality = await request<Quality>(`/renders/${record.id}/quality`, { method: 'POST' })
    record.quality = quality
    for (const other of [selected.value, comparison.value?.a, comparison.value?.b, ...history.value]) {
      if (other?.id === record.id)
        other.quality = quality
    }
  }
  catch (e) {
    if (selected.value?.id === record.id)
      qualityError.value = e instanceof Error ? e.message : label('quality_failed')
  }
  finally { analyzingQuality.value = false }
}

async function saveComparison() {
  const group = comparison.value
  if (!group || savingComparison.value)
    return
  savingComparison.value = true
  comparisonStatus.value = ''
  try {
    const feedback = await request<ComparisonFeedback>(`/comparisons/${group.id}/feedback`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ preference: comparisonPreference.value, note: comparisonNote.value }),
    })
    group.feedback = feedback
    if (comparison.value?.id === group.id)
      comparisonStatus.value = label('comparison_saved')
  }
  catch {
    if (comparison.value?.id === group.id)
      comparisonStatus.value = label('feedback_failed')
  }
  finally { savingComparison.value = false }
}

async function saveFeedback() {
  const record = selected.value
  if (!record || savingFeedback.value)
    return
  savingFeedback.value = true
  feedbackStatus.value = ''
  try {
    const isMark = feedbackTime.value !== null
    const feedback = await request<Feedback | FeedbackMark>(`/renders/${record.id}/${isMark ? 'marks' : 'feedback'}`, {
      method: isMark ? 'POST' : 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ comfort: comfort.value, tingles: tingles.value, note: feedbackNote.value, at_seconds: feedbackTime.value }),
    })
    if (isMark && 'id' in feedback)
      record.feedback_marks = [...(record.feedback_marks ?? []), feedback]
    else
      record.feedback = feedback
    // History and the A/B panel can hold separate instances after reopening a saved comparison.
    for (const other of [comparison.value?.a, comparison.value?.b, ...history.value]) {
      if (other?.id === record.id) {
        other.feedback = record.feedback
        other.feedback_marks = record.feedback_marks
      }
    }
    if (selected.value?.id === record.id)
      feedbackStatus.value = label('feedback_saved')
  }
  catch (e) {
    if (selected.value?.id === record.id)
      feedbackStatus.value = e instanceof Error ? e.message : label('feedback_failed')
  }
  finally { savingFeedback.value = false }
}

function sampleLabel(sample: Sample) {
  return `${sample.title}${sample.sample_rate ? ` · ${sample.sample_rate / 1000} kHz · ${sample.channels}ch` : ''}`
}

async function saveSampleMetadata() {
  const sample = selectedSample.value
  if (!sample || savingMetadata.value)
    return
  savingMetadata.value = true
  metadataStatus.value = ''
  try {
    const saved = await request<Sample>(`/samples/${sample.id}/metadata`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(sampleMetadata.value),
    })
    Object.assign(sample, saved)
    metadataStatus.value = label('sample_metadata_saved')
  }
  catch (e) { error.value = e instanceof Error ? e.message : label('feedback_failed') }
  finally { savingMetadata.value = false }
}

function db(value: number | null | undefined) {
  return value == null ? '—' : `${value.toFixed(1)} dBFS`
}

function timelineStyle(clip: Render['clips'][number], record: Render) {
  return {
    left: `${clip.start_seconds / record.duration_seconds * 100}%`,
    width: `${clip.duration_seconds / record.duration_seconds * 100}%`,
    top: clip.kind === 'whisper' ? '0' : '28px',
  }
}

async function importSample(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file || uploading.value)
    return
  error.value = ''
  if (capabilities.value && file.size > capabilities.value.max_audio_bytes) {
    error.value = '素材文件过大，请缩短后重新导入。'
    input.value = ''
    return
  }
  uploading.value = true
  try {
    const item = await request<Sample>(`/samples?title=${encodeURIComponent(file.name.slice(0, 80))}`, {
      method: 'POST',
      headers: { 'Content-Type': 'audio/wav' },
      body: file,
    })
    capabilities.value?.samples.push(item)
    sampleId.value = item.id
    effectProvider.value = 'local_sample'
  }
  catch (e) { error.value = e instanceof Error ? e.message : '素材导入失败。' }
  finally {
    uploading.value = false
    input.value = ''
  }
}

function audioUrl(record: Render, download = false) {
  return apiUrl(`/api/asmr/renders/${record.id}/audio${download ? '?download=true' : ''}`)
}
function sources(record: Render) {
  return [...new Set(record.clips.map(clip => sourceLabels[clip.provider]))].join(' · ')
}
function needsCloud(recipe?: RenderRequest) {
  return recipe?.clips.some(clip => clip.provider === 'elevenlabs'
    && (clip.kind === 'whisper' ? !clip.source_ids?.length || !!clip.regenerate_sentences?.length : !clip.effect_source_id))
}
onMounted(load)
onUnmounted(() => {
  if (sessionTimer.value)
    window.clearTimeout(sessionTimer.value)
  if (sessionFadeTimer.value)
    window.clearTimeout(sessionFadeTimer.value)
  sessionPlayer.value?.pause()
})
</script>

<template>
  <div class="asmr-page">
    <header>
      <div>
        <p class="eyebrow">
          MIYA · SOUND STUDIO
        </p><h1>轻声时光</h1><p class="muted">
          把耳语与细小的声音，编成一段陪伴。
        </p>
      </div>
      <div>
        <button class="quiet" @click="load">
          刷新配置
        </button><button class="quiet" @click="router.push('/config')">
          声音配置
        </button><button class="quiet" @click="router.push('/hub')">
          返回中枢
        </button>
      </div>
    </header>
    <div v-if="error" class="error" role="alert">
      {{ error }} <button v-if="!capabilities" @click="load">
        重新连接
      </button>
    </div>
    <div class="workspace">
      <section class="editor">
        <div class="modes" role="group" aria-label="声音类型">
          <button v-for="item in ([['whisper', '贴耳耳语'], ['effects', '纯音效'], ['mixed', '耳语与音效']] as const)" :key="item[0]" :class="{ active: mode === item[0] }" :aria-pressed="mode === item[0]" @click="mode = item[0]">
            {{ item[1] }}
          </button>
        </div>
        <label>作品名称<input v-model="title" maxlength="80"></label>
        <label v-if="capabilities?.defaults?.scenes?.length">{{ label('scene') }}<select v-model="scene" @change="applyScene"><option v-for="preset in capabilities.defaults.scenes" :key="preset.id" :value="preset.id">{{ label(`scene_${preset.id}`) }}</option></select></label>
        <template v-if="hasWhisper">
          <label>耳语来源<select v-model="voice"><option value="speech_studio">本地 · Speech Studio</option><option value="local_sovits">本地 · GPT-SoVITS 参考音色</option><option value="elevenlabs">云端 · ElevenLabs</option></select></label>
          <template v-if="voice === 'speech_studio'">
            <label>工作室引擎<select v-model="studioModel"><option value="higgs">Higgs</option><option value="drama3">Drama 3</option></select></label>
            <label>声音库名称<input v-model="studioVoice" list="studio-voices" maxlength="160"><datalist id="studio-voices"><option v-for="name in studioVoices" :key="name" :value="name" /></datalist></label>
            <label v-if="studioModel === 'drama3'">本段表演指示<textarea v-model="studioInstructions" rows="2" maxlength="1200" placeholder="例如：温柔、慢一点，在耳边轻声安慰。" /></label>
          </template>
          <p class="hint">
            {{ voice === 'speech_studio' ? '通过本机工作室合成，自动加入对应引擎的耳语标记；表演效果请试听确认。' : voice === 'local_sovits' ? '由耳语参考音频引导发声；自然度与音色需要试听确认。' : '使用配置的云端音色生成耳语。' }}
          </p>
          <label>想轻声说的话<textarea v-model="text" rows="5" placeholder="每段换行；混合模式会在每段耳语之后加入音效。" /></label>
          <template v-if="capabilities?.defaults?.delivery_profiles?.length">
            <label>{{ label('delivery') }}<select v-model="deliveryProfile" @change="applyDeliveryProfile"><option v-for="profile in capabilities.defaults.delivery_profiles" :key="profile.id" :value="profile.id">{{ label(`delivery_${profile.id}`) }}</option></select></label>
            <p class="hint">
              {{ voice === 'elevenlabs' ? label('delivery_cloud_hint') : label('delivery_hint') }}
            </p>
          </template>
          <label v-if="voice !== 'elevenlabs'">{{ label('speed') }} · {{ speed.toFixed(2) }}×<input v-model.number="speed" type="range" min="0.5" max="1.5" step="0.05" @input="deliveryProfile = 'custom'"></label>
          <div v-if="capabilities?.ui" class="pair">
            <label>{{ label('phrasing') }}<select v-model="phrasing" @change="deliveryProfile = 'custom'"><option value="continuous">{{ label('phrasing_continuous') }}</option><option value="sentences">{{ label('phrasing_sentences') }}</option></select></label>
            <label v-if="phrasing === 'sentences'">{{ label('sentence_gap') }}<input v-model.number="sentenceGap" type="number" min="0" max="2" step="0.05" @input="deliveryProfile = 'custom'"></label>
          </div>
          <p v-if="phrasing === 'sentences'" class="hint">
            {{ label('phrasing_hint') }}
          </p>
          <label v-if="phrasing === 'sentences'">{{ label('sentence_motion') }}<select v-model="sentenceMotion"><option value="continuous">{{ label('sentence_motion_continuous') }}</option><option value="sentence_gaps">{{ label('sentence_motion_gaps') }}</option></select></label>
          <p v-if="phrasing === 'sentences' && sentenceMotion === 'sentence_gaps'" class="hint">
            {{ label('sentence_motion_hint') }}
          </p>
          <label class="check"><input v-model="detailControl" type="checkbox">{{ label('detail_control') }}</label>
          <p class="hint">
            {{ label('detail_control_hint') }}
          </p>
        </template>
        <template v-if="hasEffects">
          <label>音效来源<select v-model="effectProvider" @change="effect = 'brush'"><option value="procedural">本地 · 程序合成预览</option><option value="local_sample">本地 · 音效素材</option><option value="elevenlabs">云端 · AI 音效生成</option></select></label>
          <p v-if="effectProvider === 'procedural'" class="hint">
            用于试听节奏与左右耳移动的近似声音，由程序合成。
          </p>
          <template v-if="effectProvider === 'local_sample'">
            <label>音效素材<select v-model="sampleId"><option value="" disabled>请选择或导入素材</option><option v-for="sample in capabilities?.samples" :key="sample.id" :value="sample.id">{{ sampleLabel(sample) }}</option></select></label>
            <label class="import">{{ uploading ? '正在导入…' : '＋ 导入 WAV 素材' }}<input type="file" accept=".wav,audio/wav" :disabled="uploading" @change="importSample"></label>
            <p class="hint">
              {{ label('original_sample') }}
            </p>
            <template v-if="selectedSample">
              <audio :key="sampleId" :src="apiUrl(`/api/asmr/samples/${sampleId}/audio`)" controls preload="metadata" :aria-label="label('sample_preview')" />
              <div class="pair">
                <label>{{ label('sample_material') }}<input v-model="sampleMetadata.material" maxlength="80"></label>
                <label>{{ label('sample_action') }}<input v-model="sampleMetadata.action" maxlength="80"></label>
              </div>
              <label>{{ label('sample_spatial') }}<select v-model="sampleMetadata.spatial_type"><option value="unspecified">{{ label('sample_unspecified') }}</option><option value="mono_dry">{{ label('sample_mono_dry') }}</option><option value="stereo">{{ label('sample_stereo') }}</option><option value="binaural">{{ label('sample_binaural') }}</option></select></label>
              <label>{{ label('sample_source') }}<input v-model="sampleMetadata.source" maxlength="500"></label>
              <label>{{ label('sample_license') }}<input v-model="sampleMetadata.license" maxlength="300"></label>
              <button class="quiet" :disabled="savingMetadata" @click="saveSampleMetadata">
                {{ label('sample_metadata_save') }}
              </button>
              <p class="hint" role="status">
                {{ metadataStatus }}
              </p>
            </template>
            <label>{{ label('sample_playback') }}<select v-model="samplePlayback"><option value="loop">{{ label('sample_playback_loop') }}</option><option value="gestures">{{ label('sample_playback_gestures') }}</option></select></label>
            <p v-if="samplePlayback === 'gestures'" class="hint">
              {{ label('gestures_hint') }}
            </p>
            <template v-if="vary && (capabilities?.samples.length || 0) > 1">
              <label>{{ label('variants') }}<select v-model="sampleVariants" multiple size="3"><option v-for="sample in capabilities?.samples.filter(item => item.id !== sampleId)" :key="sample.id" :value="sample.id">{{ sample.title }}</option></select></label>
              <p class="hint">
                {{ label('variants_hint') }}
              </p>
            </template>
          </template>
          <label v-else>声音动作<select v-model="effect"><option v-for="item in effectOptions" :key="item.value" :value="item.value">{{ item.label }}</option></select></label>
          <label v-if="effectProvider === 'elevenlabs' && effect === 'custom'">声音描述<textarea v-model="effectText" rows="3" :maxlength="capabilities?.max_text_length || 1200" placeholder="例如：安静房间里，指尖缓慢划过细密的梳齿，没有音乐和说话声。" /></label>
          <div class="pair">
            <label>每段音效<input v-model.number="seconds" type="number" min="0.5" max="30" step="0.5"><span class="hint">秒</span></label>
            <label v-if="mode === 'effects'">片段数量<input v-model.number="repeats" type="number" min="1" :max="capabilities?.max_clips || 24" step="1"></label>
          </div>
        </template>
        <div class="pair">
          <label>左右耳位置<select v-model="position"><option value="sweep">缓慢左右移动</option><option value="alternate">左右交替</option><option value="center">居中</option></select></label>
          <label>混音音量 · {{ Math.round(volume * 100) }}%<input v-model.number="volume" type="range" min="0.1" max="1" step="0.05"></label>
        </div>
        <template v-if="capabilities?.ui">
          <div class="pair">
            <label>{{ label('spatial') }}<select v-model="spatialMode"><option value="pan">{{ label('spatial_pan') }}</option><option value="near_ear">{{ label('spatial_near_ear') }}</option><option value="hrtf" :disabled="!capabilities?.hrtf?.available">{{ label('spatial_hrtf') }}</option></select></label>
            <label v-if="spatialMode === 'near_ear'">{{ label('proximity') }} · {{ Math.round(proximity * 100) }}%<input v-model.number="proximity" type="range" min="0" max="1" step="0.05"></label>
          </div>
          <p v-if="spatialMode === 'near_ear'" class="hint">
            {{ label('spatial_hint') }}
          </p>
          <p v-if="spatialMode === 'hrtf'" class="hint">
            {{ label('hrtf_hint') }} {{ label('hrtf_credit') }}
          </p>
          <p v-if="capabilities?.hrtf && !capabilities.hrtf.available" class="hint">
            {{ label('hrtf_unavailable') }}{{ capabilities.hrtf.reason }}
          </p>
          <div v-if="mode === 'mixed'" class="pair">
            <label>{{ label('layout') }}<select v-model="layout"><option value="alternating">{{ label('layout_alternating') }}</option><option value="underlay">{{ label('layout_underlay') }}</option></select></label>
            <label>{{ label('effect_mix') }} · {{ Math.round(effectMix * 100) }}%<input v-model.number="effectMix" type="range" min="0" max="1" step="0.05"></label>
          </div>
          <label v-if="mode === 'mixed' && layout === 'underlay'" class="check"><input v-model="followVoice" type="checkbox">{{ label('follow_previous_motion') }}</label>
          <div class="pair">
            <label>{{ label('motion') }}<select v-model="panCurve"><option value="linear">{{ label('motion_linear') }}</option><option value="smooth">{{ label('motion_smooth') }}</option><option value="linger">{{ label('motion_linger') }}</option></select></label>
            <label>{{ label('gap') }}<input v-model.number="gap" type="number" min="0" max="10" step="0.1"></label>
          </div>
          <label v-if="hasEffects && effectProvider === 'local_sample'" class="check"><input v-model="preserveStereo" type="checkbox">{{ label('preserve_stereo') }}</label>
          <label v-if="hasEffects && effectProvider === 'local_sample'" class="check"><input v-model="vary" type="checkbox">{{ label('vary') }}</label>
          <label>{{ label('seed') }}<input v-model="seed" inputmode="numeric" maxlength="10"></label>
          <p class="hint">
            {{ label('seed_hint') }}
          </p>
        </template>
        <p v-if="usesCloud" class="hint">
          本次会把台词或音效描述发送至 ElevenLabs，并按账号套餐计费。
        </p>
        <p v-if="blocked && !loading" class="hint status">
          {{ blocked }}
        </p>
        <button class="generate" :disabled="loading || generating || uploading || !!blocked" @click="generate">
          {{ generating ? '正在编织声音，请稍候…' : '生成一段 ASMR' }}
        </button>
        <div class="details live-session">
          <h3>实时陪伴</h3>
          <p class="hint">
            先生成一小段，准备好就开始播放；后续片段会在播放期间继续准备。可以把安慰、一起做件小事和安静入睡写成连续段落。
          </p>
          <div class="pair">
            <label>场景时长<select v-model.number="sessionDurationMinutes"><option :value="5">5 分钟</option><option :value="15">15 分钟</option><option :value="30">30 分钟</option><option :value="60">60 分钟</option></select></label>
            <label>结束前淡出<select v-model.number="sessionFade"><option :value="null">不自动淡出</option><option v-for="fadeSeconds in sessionFadeOptions" :key="fadeSeconds" :value="fadeSeconds">最后 {{ fadeSeconds >= 60 ? `${fadeSeconds / 60} 分钟` : `${fadeSeconds} 秒` }}</option></select></label>
          </div>
          <div class="pair">
            <button class="generate" :disabled="!!blocked || ['queued', 'generating', 'ready'].includes(session?.status || '')" @click="startSession">
              {{ session?.status === 'complete' || session?.status === 'cancelled' || session?.status === 'error' ? '再开始一段陪伴' : '开始实时陪伴' }}
            </button>
            <button class="quiet" :disabled="!session || (!['queued', 'generating', 'ready'].includes(session.status) && (sessionPlaybackFinished || !session.ready_blocks))" @click="cancelSession">
              取消陪伴
            </button>
          </div>
          <p v-if="session" class="hint" role="status">
            {{ session.status === 'queued' ? '正在准备第一段…' : session.status === 'generating' ? `正在准备第 ${session.ready_blocks + 1} / ${session.total_blocks} 段` : session.status === 'complete' ? '所有声音片段已经准备好。' : session.status === 'cancelled' ? '陪伴已取消。' : session.status === 'error' ? session.error || '陪伴生成失败。' : '第一段已经准备好，可以开始播放。' }}
            <span v-if="session.ready_blocks"> · 已准备 {{ session.ready_blocks }} / {{ session.total_blocks }} 段</span>
            <span v-if="sessionPlaybackFinished"> · 这段陪伴已结束。</span>
          </p>
          <button v-if="session && session.ready_blocks && sessionPlayingIndex === null && !sessionPlaybackFinished" class="quiet" @click="startSessionPlayback">
            {{ sessionPlayed.length ? '继续播放' : '开始播放' }}
          </button>
          <audio v-if="session" ref="sessionPlayer" class="session-audio" controls preload="auto" aria-label="实时陪伴播放队列" @ended="onSessionChunkEnded" @play="onSessionPlay" @timeupdate="scheduleSessionFade" @loadedmetadata="sessionAudioLoaded" />
        </div>
        <p class="hint">
          {{ capabilities ? `最长 ${capabilities.max_duration_seconds} 秒，生成后可试听并下载双声道 WAV。` : '正在读取声音配置…' }}
        </p>
      </section>
      <section class="listening">
        <div class="preview">
          <div class="sound-mark" aria-hidden="true">
            ◖ ≋ ◗
          </div>
          <template v-if="selected">
            <p class="eyebrow">
              准备好了，戴上耳机听听
            </p>
            <h2>{{ selected.title }}</h2>
            <p class="muted">
              {{ selected.duration_seconds.toFixed(1) }} 秒 · {{ (selected.sample_rate || 24000) / 1000 }} kHz · {{ selected.output_subtype || 'PCM_16' }} WAV
            </p>
            <audio :key="selected.id" ref="player" :src="audioUrl(selected)" controls preload="metadata" aria-label="ASMR 试听" @loadedmetadata="restoreSeek" @error="error = label('playback_failed')" />
            <p class="hint">
              {{ sources(selected) }}
            </p>
            <a class="download" :href="audioUrl(selected, true)">下载音频 ↓</a>
            <button v-if="selected.recipe" class="quiet" :disabled="generating" @click="renderRequest(selected.recipe)">
              {{ label('rerender') }}
            </button>
            <p v-if="needsCloud(selected.recipe)" class="hint">
              {{ label('rerender_cloud') }}
            </p>
          </template>
          <template v-else>
            <h2>给声音留一点空间</h2><p class="muted">
              先试试本地刷拭预览，感受声音从左耳慢慢移向右耳。
            </p>
          </template>
        </div>
        <div v-if="selected?.recipe" class="details comparison-panel">
          <h3>{{ label('comparison_title') }}</h3>
          <p class="hint">
            {{ label('comparison_hint') }}
          </p>
          <label>{{ label('comparison_axis') }}<select v-model="comparisonAxis" :disabled="generating"><option v-for="axis in (['spatial', 'silence', 'effects'] as const)" :key="axis" :value="axis">{{ label(`comparison_${axis}`) }}</option></select></label>
          <template v-if="comparisonAxis === 'spatial'">
            <label>{{ label('comparison_b_spatial') }}<select v-model="comparisonSpatial"><option value="pan">{{ label('spatial_pan') }}</option><option value="near_ear">{{ label('spatial_near_ear') }}</option><option value="hrtf" :disabled="!capabilities?.hrtf?.available">{{ label('spatial_hrtf') }}</option></select></label>
            <label v-if="comparisonSpatial === 'near_ear'">{{ label('comparison_b_proximity') }} · {{ comparisonProximity.toFixed(2) }}<input v-model.number="comparisonProximity" type="range" min="0" max="1" step="0.05"></label>
            <p v-if="comparisonSpatial === 'hrtf'" class="hint">
              {{ label('hrtf_hint') }} {{ label('hrtf_credit') }}
            </p>
          </template>
          <label v-else-if="comparisonAxis === 'silence'">{{ label('comparison_b_gap') }}<input v-model.number="comparisonGap" type="number" min="0" max="2" step="0.05"></label>
          <label v-else>{{ label('comparison_b_effects') }} · {{ Math.round(comparisonEffectLevel * 100) }}%<input v-model.number="comparisonEffectLevel" type="range" min="0" max="1" step="0.05"></label>
          <p v-if="comparisonBlocked" class="hint status">
            {{ comparisonBlocked }}
          </p>
          <button class="quiet comparison-create" :disabled="generating || !!comparisonBlocked" @click="createComparison">
            {{ generating ? label('comparison_working') : label('comparison_create') }}
          </button>
          <template v-if="comparison && selected.comparison?.id === comparison.id">
            <p class="hint">
              {{ label(`comparison_${comparison.axis}`) }} · {{ label('comparison_play_hint') }}
            </p>
            <div class="comparison-versions" role="group" :aria-label="label('comparison_versions')">
              <button v-for="version in (['a', 'b'] as const)" :key="version" :aria-pressed="selected.id === comparison[version].id" :class="{ active: selected.id === comparison[version].id }" @click="playComparison(version)">
                {{ label(`comparison_play_${version}`) }} · {{ comparison[version].duration_seconds.toFixed(1) }}s
              </button>
            </div>
            <form class="comparison-feedback" @submit.prevent="saveComparison">
              <label>{{ label('comparison_preference') }}<select v-model="comparisonPreference"><option v-for="preference in (['undecided', 'a', 'b', 'tie'] as const)" :key="preference" :value="preference">{{ label(`comparison_prefer_${preference}`) }}</option></select></label>
              <label>{{ label('comparison_note') }}<textarea v-model="comparisonNote" rows="2" maxlength="300" /></label>
              <button class="quiet" :disabled="savingComparison" type="submit">
                {{ label('comparison_save') }}
              </button>
              <p class="hint" role="status">
                {{ comparisonStatus }}
              </p>
            </form>
          </template>
        </div>
        <div v-if="selected" class="details quality-panel">
          <div class="quality-heading">
            <h3>{{ label('quality') }}</h3>
            <button class="quiet" :disabled="analyzingQuality || generating" @click="analyzeQuality">
              {{ label(analyzingQuality ? 'quality_analyzing' : selected.quality?.analysis_version ? 'quality_recheck' : 'quality_check') }}
            </button>
          </div>
          <p v-if="qualityError" class="warning" role="alert">
            {{ qualityError }}
          </p>
          <dl v-if="selected.quality" class="levels">
            <div><dt>{{ label('sample_peak') }}</dt><dd>{{ db(selected.quality.sample_peak_dbfs) }}</dd></div>
            <div><dt>{{ label(selected.quality.analysis_version ? 'true_peak_estimate' : 'estimated_peak') }}</dt><dd>{{ selected.quality.analysis_version ? `${selected.quality.true_peak_estimate_dbtp?.toFixed(1) ?? '—'} dBTP` : db(selected.quality.oversampled_peak_dbfs) }}</dd></div>
            <div><dt>{{ label('average_level') }}</dt><dd>{{ db(selected.quality.rms_dbfs) }}</dd></div>
            <div><dt>{{ label('attenuation') }}</dt><dd>{{ (selected.quality.attenuation_db ?? 0).toFixed(1) }} dB</dd></div>
            <template v-if="selected.quality.analysis_version">
              <div><dt>{{ label('integrated_loudness') }}</dt><dd>{{ selected.quality.integrated_lufs === null || selected.quality.integrated_lufs === undefined ? label(`quality_loudness_${selected.quality.loudness_status}`) : `${selected.quality.integrated_lufs.toFixed(1)} LUFS` }}</dd></div>
              <div><dt>{{ label('low_level_total') }}</dt><dd>{{ selected.quality.low_level_seconds?.toFixed(2) }}s</dd></div>
              <div><dt>{{ label('low_level_longest') }}</dt><dd>{{ selected.quality.longest_low_level_seconds?.toFixed(2) }}s</dd></div>
            </template>
          </dl>
          <p class="hint">
            {{ label('quality_hint') }}
          </p>
          <p v-if="!selected.quality?.analysis_version" class="hint">
            {{ label('quality_legacy') }}
          </p>
          <template v-else>
            <details class="quality-method">
              <summary>{{ label('quality_rules') }}</summary>
              <p class="hint">
                {{ label('quality_loudness_hint') }}
              </p>
              <p class="hint">
                {{ label('quality_threshold_hint') }}
              </p>
            </details>
            <p class="quality-summary" role="status">
              {{ selected.quality.notice_count ? labelWith('quality_review_count', { count: selected.quality.notice_count }) : label('quality_no_notices') }}
            </p>
            <div class="quality-notices">
              <div v-for="(notice, index) in selected.quality.notices" :key="index" class="quality-notice" :class="notice.severity">
                <span class="quality-severity">{{ label(`quality_severity_${notice.severity}`) }}</span>
                <span>{{ qualityNoticeText(notice) }}</span>
                <button class="quiet" @click="inspectQualityNotice(notice)">
                  {{ label('quality_seek') }} · {{ notice.at_seconds.toFixed(2) }}s
                </button>
              </div>
            </div>
            <p v-if="selected.quality.notices_truncated" class="hint">
              {{ label('quality_truncated') }}
            </p>
          </template>
          <h3>{{ label('timeline') }}</h3>
          <div class="timeline" role="img" :aria-label="label('timeline')">
            <span v-for="(clip, index) in selected.clips" :key="index" class="timeline-bar" :class="clip.kind" :style="timelineStyle(clip, selected)" :title="`${clip.start_seconds.toFixed(1)}s · ${clip.duration_seconds.toFixed(1)}s`">{{ label(clip.kind === 'whisper' ? 'voice_track' : 'effect_track') }}</span>
          </div>
          <p class="hint">
            {{ label('seed') }} · {{ selected.seed }}
          </p>
          <p v-for="warning in selected.warnings" :key="warning" class="warning" role="status">
            {{ warning }}
          </p>
          <p v-if="selected.speech_cache" class="hint">
            {{ label('cache_summary') }}
            · {{ selected.speech_cache.reused_segments }} / {{ selected.speech_cache.synthesized_segments }}
          </p>
          <div v-if="selected.recipe" class="sentence-list">
            <p v-if="selected.recipe.clips.some(clip => clip.kind === 'whisper' && clip.provider === 'elevenlabs')" class="hint">
              {{ label('rerender_sentence_cloud') }}
            </p>
            <template v-for="(clip, clipIndex) in selected.clips" :key="clipIndex">
              <div v-if="clip.kind === 'whisper' && clip.sentences?.length" class="sentence-group">
                <p class="hint">
                  {{ clipIndex + 1 }} · {{ Math.round(clip.start_seconds * 10) / 10 }}s
                </p>
                <div v-for="(sentence, sentenceIndex) in clip.sentences" :key="sentenceIndex" class="sentence-row">
                  <span :class="{ silent: sentence.silent }">{{ sentence.text }}</span>
                  <span v-if="sentence.silent" class="warning-inline">{{ label('silent_warning') }}</span>
                  <button v-if="sentence.start_seconds !== undefined" class="quiet sentence-seek" @click="seekTo(clip.start_seconds + sentence.start_seconds)">
                    {{ label('sentence_seek') }} · {{ (clip.start_seconds + sentence.start_seconds).toFixed(2) }}s
                  </button>
                  <button class="quiet sentence-action" :disabled="generating || !selected.recipe?.clips[clipIndex]?.source_ids?.length" :title="label(selected.recipe?.clips[clipIndex]?.source_ids?.length ? 'rerender_sentence_hint' : 'legacy_source_hint')" @click="rerenderSentence(clipIndex, sentenceIndex)">
                    {{ labelWith('rerender_sentence', { index: sentenceIndex + 1 }) }}
                  </button>
                </div>
              </div>
            </template>
          </div>
        </div>
        <form v-if="selected && capabilities?.ui" class="details feedback" @submit.prevent="saveFeedback">
          <h3>{{ label('feedback') }}</h3>
          <div class="pair">
            <label>{{ label('comfort') }}<select v-model="comfort"><option :value="null">{{ label('unrated') }}</option><option v-for="score in 5" :key="score" :value="score">{{ score }}/5</option></select></label>
            <label>{{ label('tingles') }}<select v-model="tingles"><option :value="null">{{ label('unrated') }}</option><option v-for="score in 5" :key="score" :value="score">{{ score }}/5</option></select></label>
          </div>
          <button class="quiet" type="button" @click="feedbackTime = Math.floor((player?.currentTime ?? 0) * 100) / 100">
            {{ label('feedback_mark') }}
          </button>
          <template v-if="feedbackTime !== null">
            <label>{{ label('feedback_position') }}<input v-model.number="feedbackTime" type="number" min="0" :max="selected.duration_seconds" step="0.01"></label>
            <button class="quiet" type="button" @click="feedbackTime = null">
              {{ label('feedback_clear_mark') }}
            </button>
          </template>
          <label>{{ label('feedback_note') }}<textarea v-model="feedbackNote" rows="2" maxlength="300" /></label>
          <button class="quiet" type="submit" :disabled="savingFeedback || (comfort === null && tingles === null && !feedbackNote.trim())">
            {{ label(feedbackTime !== null ? 'feedback_save_mark' : 'feedback_save') }}
          </button>
          <p class="hint" role="status">
            {{ feedbackStatus }}
          </p>
          <div v-if="sortedMarks.length" class="feedback-marks">
            <h3>{{ label('feedback_marks') }}</h3>
            <div v-for="mark in sortedMarks" :key="mark.id" class="feedback-mark">
              <button class="quiet" type="button" @click="seekTo(mark.at_seconds)">
                {{ mark.at_seconds.toFixed(2) }}s
              </button>
              <span>{{ mark.note }}<small v-if="mark.comfort || mark.tingles">{{ label('comfort') }} {{ mark.comfort ?? '—' }} / {{ label('tingles') }} {{ mark.tingles ?? '—' }}</small></span>
            </div>
          </div>
        </form>
        <div class="history">
          <h3>声音收藏 <span>{{ history.length }}</span></h3>
          <p v-if="!history.length" class="hint">
            生成的作品会保存在这里。
          </p>
          <button v-for="record in history" :key="record.id" :class="{ chosen: selected?.id === record.id }" @click="selected = record">
            <span><strong>{{ record.title }}</strong><small>{{ sources(record) }}<template v-if="record.comparison"> · {{ label(`comparison_${record.comparison.axis}`) }} {{ record.comparison.variant.toUpperCase() }}</template></small></span><span>{{ Math.round(record.duration_seconds) }}s</span>
          </button>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.asmr-page { height: 100%; overflow: auto; padding: 30px clamp(20px, 4vw, 64px); color: var(--miya-text); background: radial-gradient(ellipse at 85% 10%, #26364a66, transparent 60%); }
header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 26px; gap: 20px; }
h1 { font-family: 'Noto Serif SC', serif; font-size: 30px; font-weight: 400; letter-spacing: .14em; margin: 8px 0; }
h2 { font-size: 21px; font-weight: 400; overflow-wrap: anywhere; }
h3 { font-size: 14px; font-weight: 400; } h3 span { color: var(--miya-text-dim); margin-left: 8px; }
.eyebrow { color: #91b5c8; font-size: 10px; letter-spacing: .22em; }
.muted, .hint { color: var(--miya-text-dim); font-size: 12px; line-height: 1.9; }
.hint { margin: 7px 0 13px; } .status { color: #d5c19a; }
.workspace { display: grid; grid-template-columns: minmax(280px, 440px) minmax(260px, 1fr); gap: 30px; max-width: 1180px; margin: 0 auto; }
.editor, .preview, .history { border: 1px solid #8aa7c329; background: #10203888; border-radius: 18px; padding: 24px; }
.details { border: 1px solid #8aa7c329; background: #10203888; border-radius: 18px; padding: 20px 24px; margin-top: 20px; }
.live-session h3 { margin: 0 0 8px; } .session-audio { margin-top: 10px; }
.check { flex-direction: row; align-items: center; line-height: 1.6; } .check input { width: auto; accent-color: #91b5c8; }
.levels { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin: 16px 0; } .levels dt { font-size: 11px; color: var(--miya-text-dim); } .levels dd { font-size: 14px; margin: 6px 0 0; font-variant-numeric: tabular-nums; }
.timeline { position: relative; height: 54px; background: #091526; border-radius: 6px; margin-top: 12px; overflow: hidden; }
.timeline-bar { position: absolute; height: 23px; min-width: 1px; background: #4a6b82; border-radius: 3px; font-size: 10px; line-height: 23px; text-align: center; color: #e0ecf7; overflow: hidden; white-space: nowrap; } .timeline-bar.effect { background: #496d60; }
.modes { display: flex; gap: 5px; margin-bottom: 22px; background: #091526; padding: 4px; border-radius: 10px; }
button, a { cursor: pointer; transition: background .15s; } button:disabled { opacity: .5; cursor: default; }
.modes button { flex: 1; background: transparent; color: var(--miya-text-dim); padding: 10px 5px; border-radius: 7px; font-size: 12px; }
.modes .active { background: #30445b; color: #e0ecf7; }
label { display: flex; flex-direction: column; gap: 8px; font-size: 12px; color: #bfcede; margin-bottom: 16px; }
input, select, textarea { width: 100%; min-width: 0; background: #09172b; border: 1px solid #8aa7c32e; color: var(--miya-text); border-radius: 8px; padding: 11px; font-size: 13px; }
textarea { resize: vertical; line-height: 1.8; } input[type=range] { padding: 8px 0; accent-color: #91b5c8; border: 0; }
.pair { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; } .pair .hint { margin: -5px 0 0; }
.import { border: 1px dashed #8aa7c34a; padding: 12px; text-align: center; cursor: pointer; border-radius: 8px; } .import input { padding: 0; font-size: 11px; border: 0; background: none; }
.generate { width: 100%; padding: 14px; border-radius: 9px; background: #92b5c9; color: #101e2b; font-size: 13px; }
.quiet { background: transparent; color: #b8cadd; font-size: 12px; padding: 12px; }
.preview { text-align: center; min-height: 310px; display: flex; flex-direction: column; justify-content: center; align-items: center; }
.sound-mark { font-size: 42px; letter-spacing: .25em; color: #92b5c9; padding: 22px; font-weight: 300; }
audio { width: 100%; margin: 18px 0 4px; } .download { color: #b4d3e3; font-size: 12px; text-decoration: none; padding: 12px; }
.history { margin-top: 20px; } .history button { width: 100%; display: flex; justify-content: space-between; gap: 12px; align-items: center; color: #bfcede; background: transparent; text-align: left; padding: 14px 10px; border-bottom: 1px solid #8aa7c31c; border-radius: 6px; }
.history button:hover, .history .chosen { background: #92b5c914; } strong { display: block; font-size: 13px; font-weight: 400; overflow-wrap: anywhere; } small { display: block; font-size: 10px; color: var(--miya-text-dim); margin-top: 6px; }
.error { background: #7f354330; border: 1px solid #c5757555; color: #efbbbb; border-radius: 10px; padding: 14px; font-size: 12px; margin-bottom: 18px; } .error button { background: transparent; color: inherit; text-decoration: underline; }
.warning, .warning-inline { color: #e6bf83; font-size: 12px; line-height: 1.7; }
.quality-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.quality-heading h3 { margin: 0; }
.quality-summary { font-size: 12px; line-height: 1.7; }
.quality-method { color: var(--miya-text-dim); font-size: 12px; line-height: 1.7; }
.quality-method summary { cursor: pointer; }
.quality-notices { display: grid; gap: 8px; }
.quality-notice { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; padding: 10px; border-radius: 8px; background: rgba(255,255,255,.035); font-size: 12px; line-height: 1.7; overflow-wrap: anywhere; }
.quality-notice > span:nth-child(2) { flex: 1 1 180px; }
.quality-notice.review .quality-severity { color: #e6bf83; }
.quality-severity { opacity: .8; }
.sentence-list { margin-top: 18px; text-align: left; }
.sentence-group { border-top: 1px solid #8aa7c329; padding-top: 8px; }
.sentence-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 4px 12px; align-items: center; padding: 8px 0; font-size: 12px; }
.sentence-row > span:first-child { overflow-wrap: anywhere; }
.sentence-row > span.silent { color: #e6bf83; }
.sentence-action { padding: 6px 4px; white-space: nowrap; }
.sentence-seek { grid-column: 1; justify-self: start; padding: 4px 0; font-variant-numeric: tabular-nums; }
.comparison-create { border: 1px solid #8aa7c34a; border-radius: 8px; width: 100%; }
.comparison-versions { display: flex; gap: 10px; margin: 12px 0 20px; }
.comparison-versions button { flex: 1; border: 1px solid #8aa7c34a; border-radius: 8px; padding: 12px; background: #091526; color: #bfcede; }
.comparison-versions button.active { background: #30445b; border-color: #92b5c9; }
.comparison-feedback { border-top: 1px solid #8aa7c329; padding-top: 18px; }
.feedback-mark { display: flex; gap: 12px; align-items: center; border-top: 1px solid #8aa7c329; font-size: 12px; }
.feedback-mark button { flex-shrink: 0; font-variant-numeric: tabular-nums; }
.feedback-mark span { overflow-wrap: anywhere; }
.warning-inline { grid-column: 1; }
@media (max-width: 820px) { .workspace { grid-template-columns: 1fr; } .asmr-page { padding: 20px; } }
</style>
