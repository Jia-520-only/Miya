<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import API from '@/api/art'
import type { ArtGenerateParams, ArtProviderInfo, ArtReferenceRole } from '@/types/art'

const emit = defineEmits<{ generate: [params: ArtGenerateParams] }>()

const props = defineProps<{ generating: boolean }>()

const providers = ref<ArtProviderInfo[]>([])
const prompt = ref('')
const negativePrompt = ref('')
const selectedProvider = ref('')
const width = ref(1024)
const height = ref(1024)
const steps = ref(30)
const cfgScale = ref(7)
const seed = ref<number | null>(null)
const numImages = ref(1)
const style = ref('')
const showAdvanced = ref(false)

const referenceRoles: { role: ArtReferenceRole, label: string }[] = [
  { role: 'reference_image', label: '人物 · 脸、发型与瞳色' },
  { role: 'style_reference', label: '画风 · 用色、发丝与光影画法' },
  { role: 'scene_reference', label: '场景 · 空间与陈设' },
  { role: 'pose_reference', label: '姿势 · 动作与重心' },
]
const references = ref<Partial<Record<ArtReferenceRole, { file: File, preview: string }>>>({})
const hasReferences = computed(() => Object.keys(references.value).length > 0)
const localReference = computed(() => hasReferences.value && selectedProvider.value === 'comfyui')
const cloudReference = computed(() => hasReferences.value && selectedProvider.value === 'proxy_image')
const confirmReferenceUpload = ref(false)
const referenceError = ref('')
const preparing = ref(false)
const busy = computed(() => props.generating || preparing.value)
const canGenerate = computed(() => !!prompt.value.trim() && !busy.value && (!hasReferences.value
  || localReference.value || (cloudReference.value && confirmReferenceUpload.value)))

watch(selectedProvider, () => { confirmReferenceUpload.value = false })
watch(localReference, (local) => {
  if (!local && width.value === 768 && height.value === 896) selectSize(1024, 1024)
})
onBeforeUnmount(() => {
  for (const ref of Object.values(references.value)) URL.revokeObjectURL(ref.preview)
})

function clearReference(role: ArtReferenceRole) {
  const previous = references.value[role]
  if (previous) URL.revokeObjectURL(previous.preview)
  delete references.value[role]
  confirmReferenceUpload.value = false
  referenceError.value = ''
}

function setReference(role: ArtReferenceRole, event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  confirmReferenceUpload.value = false
  if (!file.size || file.size > 5 * 1024 * 1024) {
    referenceError.value = '请选择不超过 5 MiB 的参考图，原来的选图没有更改。'
    return
  }
  clearReference(role)
  references.value[role] = { file, preview: URL.createObjectURL(file) }
}

function encodeReference(file: File) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error('读取参考图失败，请重新选图。'))
    reader.onload = () => resolve(String(reader.result).split(',')[1] || '')
    reader.readAsDataURL(file)
  })
}

const sizePresets = [
  { label: '竖幅 (768×896)', w: 768, h: 896, localOnly: true },
  { label: '1:1 (1024)', w: 1024, h: 1024 },
  { label: '3:2 (1536)', w: 1536, h: 1024 },
  { label: '2:3 (1024)', w: 1024, h: 1536 },
  { label: '16:9 (1792)', w: 1792, h: 1024 },
  { label: '9:16 (1024)', w: 1024, h: 1792 },
]

const numImageOptions = [1, 2, 3, 4]

onMounted(async () => {
  try {
    const res = await API.getProviders()
    providers.value = res.providers || []
    const available = providers.value.find(p => p.available)
    if (available) selectedProvider.value = available.name
  } catch {}
})

async function generate() {
  if (!canGenerate.value) return
  const params: ArtGenerateParams = {
    prompt: prompt.value.trim(),
    provider: selectedProvider.value,
    negativePrompt: negativePrompt.value.trim(),
    width: width.value,
    height: height.value,
    steps: steps.value,
    cfgScale: cfgScale.value,
    seed: seed.value,
    numImages: localReference.value ? 1 : numImages.value,
    style: localReference.value ? '' : style.value,
    confirmReferenceUpload: cloudReference.value && confirmReferenceUpload.value,
  }
  const selected = Object.entries(references.value) as [ArtReferenceRole, { file: File }][]
  if (!selected.length) {
    emit('generate', params)
    return
  }
  confirmReferenceUpload.value = false
  referenceError.value = ''
  preparing.value = true
  try {
    params.references = await Promise.all(selected.map(async ([role, { file }]) => ({ role, imageData: await encodeReference(file) })))
    emit('generate', params)
  }
  catch (error) {
    referenceError.value = error instanceof Error ? error.message : '读取参考图失败。'
  }
  finally {
    preparing.value = false
  }
}

function selectSize(w: number, h: number) {
  width.value = w
  height.value = h
}

const styleTags = ['写实', '动漫', '油画', '水彩', '素描', '像素', '赛博朋克', '水墨']
</script>

<template>
  <div class="p-3 space-y-3">
    <!-- Provider -->
    <div>
      <label class="text-xs text-gray-500 mb-1 block">绘画引擎</label>
      <select v-model="selectedProvider" :disabled="busy" class="art-select text-sm">
        <option value="">自动选择</option>
        <option v-for="p in providers" :key="p.name" :value="p.name">
          {{ p.displayName }}{{ p.model ? ` · ${p.model}` : '' }}
          <template v-if="p.available !== undefined"> {{ p.available ? '✓' : '✗' }}</template>
        </option>
      </select>
    </div>

    <!-- Prompt -->
    <div>
      <label class="text-xs text-gray-500 mb-1 block">画面描述 (Prompt)</label>
      <textarea
        v-model="prompt"
        class="art-input h-24 resize-none text-sm"
        placeholder="描述你想要的画面...&#10;&#10;例如: 一只白猫坐在屋顶, 星空背景, 吉卜力风格"
        @keydown.ctrl.enter="generate"
      />
    </div>

    <!-- Negative -->
    <div>
      <label class="text-xs text-gray-500 mb-1 block">负面提示词</label>
      <input
        v-model="negativePrompt"
        class="art-input text-sm"
        placeholder="不想要的元素, 用逗号分隔"
      >
    </div>

    <!-- Style quick tags -->
    <div v-if="!localReference">
      <label class="text-xs text-gray-500 mb-1 block">风格</label>
      <div class="flex flex-wrap gap-1">
        <button
          v-for="tag in styleTags"
          :key="tag"
          class="px-2 py-0.5 rounded text-xs transition-colors"
          :class="style === tag
            ? 'bg-blue-600 text-white'
            : 'bg-gray-800 text-gray-400 hover:bg-gray-700'"
          @click="style = style === tag ? '' : tag"
        >
          {{ tag }}
        </button>
      </div>
    </div>

    <fieldset class="space-y-2 rounded border border-gray-700 p-2" :disabled="busy">
      <legend class="px-1 text-xs text-gray-400">参考图（可选）</legend>
      <p class="text-xs text-gray-400">按用途选图，不选姿势时不锁动作。PNG／JPEG／WebP／BMP，每张最多 5 MiB。</p>
      <div v-for="slot in referenceRoles" :key="slot.role" class="space-y-1">
        <label class="block text-xs text-gray-400">
          {{ slot.label }}
          <input type="file" class="block w-full text-xs" accept=".png,.jpg,.jpeg,.webp,.bmp" @change="setReference(slot.role, $event)">
        </label>
        <div v-if="references[slot.role]" class="flex items-center gap-2 text-xs">
          <img :src="references[slot.role]?.preview" alt="参考图预览" class="h-8 w-8 rounded object-cover">
          <span class="truncate" :title="references[slot.role]?.file.name">{{ references[slot.role]?.file.name }}</span>
          <button type="button" class="shrink-0 text-blue-400" @click="clearReference(slot.role)">移除</button>
        </div>
      </div>
      <p v-if="referenceError" role="alert" class="text-xs text-red-400">{{ referenceError }}</p>
      <p v-if="localReference" class="text-xs text-gray-400">
        只在本机处理。未选人物图时使用弥娅默认主图；每次生成一张，步数与 CFG 使用参考图工作流的设置。
      </p>
      <label v-if="cloudReference" class="flex gap-2 items-start text-xs text-amber-400">
        <input v-model="confirmReferenceUpload" type="checkbox">
        允许把这次选中的参考图上传到已配置的中转站。本次有效；不会发送默认主图或其他收藏。
      </label>
      <p v-else-if="hasReferences && !localReference" class="text-xs text-amber-400">请明确选择 ComfyUI 或中转站绘图，参考图不会通过自动选择发送。</p>
    </fieldset>

    <!-- Size presets -->
    <div>
      <label class="text-xs text-gray-500 mb-1 block">尺寸</label>
      <div class="flex flex-wrap gap-1">
        <button
          v-for="preset in sizePresets.filter(item => !item.localOnly || localReference)"
          :key="preset.label"
          class="px-2 py-0.5 rounded text-xs transition-colors"
          :class="width === preset.w && height === preset.h
            ? 'bg-blue-600 text-white'
            : 'bg-gray-800 text-gray-400 hover:bg-gray-700'"
          @click="selectSize(preset.w, preset.h)"
        >
          {{ preset.label }}
        </button>
      </div>
    </div>

    <!-- Num images -->
    <div v-if="!localReference">
      <label class="text-xs text-gray-500 mb-1 block">生成数量</label>
      <div class="flex gap-1">
        <button
          v-for="n in numImageOptions"
          :key="n"
          class="w-8 h-7 rounded text-xs transition-colors"
          :class="numImages === n
            ? 'bg-blue-600 text-white'
            : 'bg-gray-800 text-gray-400 hover:bg-gray-700'"
          @click="numImages = n"
        >
          {{ n }}
        </button>
      </div>
    </div>

    <!-- Advanced toggle -->
    <button
      class="text-xs text-gray-500 hover:text-gray-300 transition-colors"
      @click="showAdvanced = !showAdvanced"
    >
      {{ showAdvanced ? '收起高级选项 ▲' : '展开高级选项 ▼' }}
    </button>

    <!-- Advanced -->
    <div v-if="showAdvanced" class="space-y-2">
      <div v-if="!localReference">
        <label class="text-xs text-gray-500 block">Steps: {{ steps }}</label>
        <input v-model.number="steps" type="range" min="10" max="100" class="w-full accent-blue-500">
      </div>
      <div v-if="!localReference">
        <label class="text-xs text-gray-500 block">CFG Scale: {{ cfgScale }}</label>
        <input v-model.number="cfgScale" type="range" min="1" max="20" step="0.5" class="w-full accent-blue-500">
      </div>
      <div>
        <label class="text-xs text-gray-500 block">Seed</label>
        <input
          v-model.number="seed"
          type="number"
          class="art-input text-sm"
          placeholder="留空随机"
        >
      </div>
    </div>

    <!-- Generate button -->
    <button
      class="w-full py-2.5 rounded-lg text-sm font-medium transition-all duration-200"
      :class="busy
        ? 'bg-gray-700 text-gray-400 cursor-wait'
        : 'bg-blue-600 hover:bg-blue-500 text-white'"
      :disabled="!canGenerate"
      @click="generate"
    >
      <template v-if="busy">
        <span class="inline-block w-4 h-4 border-2 border-gray-400 border-t-transparent rounded-full animate-spin align-middle mr-2" />
        {{ preparing ? '读取参考图…' : '生成中…' }}
      </template>
      <template v-else>
        生成图片 ⌘↵
      </template>
    </button>
  </div>
</template>
