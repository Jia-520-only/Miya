<script setup lang="ts">
import type { CreativePreset } from '@/utils/miya-creative'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { allowMiyaAutonomousDrawing, allowMiyaPictureOffers, creativeResponse, creativeUserId, libraryUrl } from '@/utils/miya-creative'

const emit = defineEmits<{ close: [] }>()
const kind = ref<CreativePreset['kind']>('outfit')
const entries = ref<CreativePreset[]>([])
const filtered = computed(() => entries.value.filter(item => item.kind === kind.value))
const hints = {
  outfit: '画图时只使用穿搭描述，衣服图留在本机预览。',
  place: '你可以只存地点描述，也可导入场景图；选中此地点绘画时，场景图只发给本机 ComfyUI。',
  style: '可替换弥娅画「此刻」时用的画风图。只参考画法，不锁背景、衣服或姿势；只发给本机 ComfyUI。删除后回到本机默认画风设置。',
}
const examples = {
  outfit: ['添加一套穿搭', '例如：燕麦色针织开衫', '颜色、材质，适合什么时候穿？'],
  place: ['添加一个地点', '例如：下雨时的窗边', '空间、陈设，什么光线好看？'],
  style: ['设置偏好画风', '例如：收藏里的柔和银蓝画风', '留一条选图备注（可选）'],
}
const userId = creativeUserId()
const controller = new AbortController()
const busy = ref(false)
const error = ref('')
const editing = ref<CreativePreset | null>(null)
const name = ref('')
const description = ref('')
const file = ref<File | null>(null)
const clearImage = ref(false)
const fileField = ref<HTMLInputElement | null>(null)
const preview = ref('')
const previewId = ref('')
const removing = ref('')

function closePreview() {
  if (preview.value)
    URL.revokeObjectURL(preview.value)
  preview.value = ''
  previewId.value = ''
}

onBeforeUnmount(() => {
  controller.abort()
  closePreview()
})

async function run(action: () => Promise<void>) {
  if (busy.value)
    return
  busy.value = true
  error.value = ''
  try {
    await action()
  }
  catch (cause) {
    if (!controller.signal.aborted)
      error.value = cause instanceof Error ? cause.message : '本机素材库暂不可用。'
  }
  finally {
    busy.value = false
  }
}

async function request(suffix = '', init: RequestInit = {}) {
  return creativeResponse(await fetch(libraryUrl(suffix, userId), { ...init, signal: controller.signal }))
}

async function refresh() {
  const response = await request()
  entries.value = (await response.json()).entries
}

function edit(item: CreativePreset | null = null) {
  editing.value = item
  name.value = item?.name || ''
  description.value = item?.description || ''
  clearImage.value = false
  file.value = null
  removing.value = ''
  closePreview()
  if (fileField.value)
    fileField.value.value = ''
}

function selectImage(event: Event) {
  const input = event.target as HTMLInputElement
  file.value = input.files?.[0] || null
  if (file.value)
    clearImage.value = false
}

async function encodedImage(selected: File) {
  if (selected.size > 5 * 1024 * 1024)
    throw new Error('参考图最多 5 MiB。')
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error('读取参考图失败。'))
    reader.onload = () => resolve(String(reader.result).split(',')[1] || '')
    reader.readAsDataURL(selected)
  })
}

function save() {
  void run(async () => {
    const image = file.value ? await encodedImage(file.value) : clearImage.value ? '' : undefined
    if (!name.value.trim() || (kind.value !== 'style' && !description.value.trim()))
      throw new Error('请填写名称和描述。')
    if (kind.value === 'style' && !file.value && !editing.value?.has_image)
      throw new Error('请为画风参考选择一张图片。')
    await request('', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: editing.value?.id, kind: kind.value, name: name.value, description: description.value.trim() || '仅参考画法，不复制这张图里的服装、背景或姿势。', image_data: image }),
    })
    edit()
    await refresh()
  })
}

function remove(item: CreativePreset) {
  void run(async () => {
    await request(`/${item.id}`, { method: 'DELETE' })
    if (editing.value?.id === item.id)
      edit()
    if (previewId.value === item.id)
      closePreview()
    removing.value = ''
    await refresh()
  })
}

function viewImage(item: CreativePreset) {
  if (previewId.value === item.id)
    return closePreview()
  void run(async () => {
    closePreview()
    const blob = await (await request(`/${item.id}/image`)).blob()
    if (!controller.signal.aborted) {
      preview.value = URL.createObjectURL(blob)
      previewId.value = item.id
    }
  })
}

watch(kind, () => {
  edit()
  error.value = ''
})
void run(refresh)
</script>

<template>
  <section class="creative-library" aria-label="弥娅的创作库">
    <header>
      <strong>弥娅的创作库</strong>
      <button type="button" @click="emit('close')">
        关闭
      </button>
    </header>
    <label class="offer-toggle">
      <input v-model="allowMiyaPictureOffers" type="checkbox">
      允许弥娅偶尔在桌面私聊递图
    </label>
    <p class="hint">
      「递图」要你点「让她画」；衣服、地点也可以不选，让她自由发挥。
    </p>
    <label class="offer-toggle">
      <input v-model="allowMiyaAutonomousDrawing" type="checkbox">
      允许弥娅顺着桌面聊天自己画
    </label>
    <p class="hint">
      只在当前私聊回复确认显示后开画，最多每 24 小时尝试一张，只用本机 ComfyUI。她可以留作私稿，也可以分享给你。不离线画、不自动改用云端。
    </p>
    <div class="actions" aria-label="素材分类">
      <button type="button" :aria-pressed="kind === 'outfit'" :disabled="busy" @click="kind = 'outfit'">
        衣柜
      </button>
      <button type="button" :aria-pressed="kind === 'place'" :disabled="busy" @click="kind = 'place'">
        地点库
      </button>
      <button type="button" :aria-pressed="kind === 'style'" :disabled="busy" @click="kind = 'style'">
        画风参考
      </button>
    </div>
    <p class="hint">
      {{ hints[kind] }}
    </p>
    <p v-if="!filtered.length && !busy" class="hint">
      {{ kind === 'style' ? '未设置个人画风图，弥娅会用本机默认设置。' : '这里还是空的，可以从一条日常灵感开始。' }}
    </p>
    <ul v-else class="presets">
      <li v-for="item in filtered" :key="item.id">
        <strong>{{ item.name }}</strong>
        <p>{{ item.description }}</p>
        <div class="actions">
          <button v-if="item.has_image" type="button" :disabled="busy" @click="viewImage(item)">
            {{ previewId === item.id ? '收起图片' : '预览图片' }}
          </button>
          <button type="button" :disabled="busy" @click="edit(item)">
            编辑
          </button>
          <button v-if="removing !== item.id" type="button" :disabled="busy" @click="removing = item.id">
            删除
          </button>
          <template v-else>
            <button type="button" :disabled="busy" @click="remove(item)">
              确认删除
            </button>
            <button type="button" :disabled="busy" @click="removing = ''">
              取消
            </button>
          </template>
        </div>
        <img v-if="previewId === item.id && preview" :src="preview" :alt="`${item.name}的参考图`">
      </li>
    </ul>
    <form v-if="kind !== 'style' || editing || !filtered.length" @submit.prevent="save">
      <fieldset :disabled="busy">
        <legend>{{ editing ? `编辑：${editing.name}` : examples[kind][0] }}</legend>
        <label>名称<input v-model="name" maxlength="60" required :placeholder="examples[kind][1]"></label>
        <label>描述<textarea v-model="description" rows="2" maxlength="600" :required="kind !== 'style'" :placeholder="examples[kind][2]" /></label>
        <label>{{ kind === 'style' ? '画风参考图' : '可选参考图' }} · 5 MiB 内<input ref="fileField" type="file" accept="image/png,image/jpeg,image/webp,image/bmp" :disabled="clearImage" @change="selectImage"></label>
        <label v-if="kind !== 'style' && editing?.has_image && !file" class="offer-toggle"><input v-model="clearImage" type="checkbox">移除原图</label>
        <div class="actions">
          <button type="submit">
            {{ busy ? '处理中…' : '保存到本机' }}
          </button>
          <button v-if="editing" type="button" @click="edit()">
            取消编辑
          </button>
        </div>
      </fieldset>
    </form>
    <p v-if="error" role="alert" class="error">
      {{ error }}
    </p>
  </section>
</template>

<style scoped>
.creative-library { max-height: min(45vh, 460px); overflow: auto; padding: 12px; margin-bottom: 8px; border: 1px solid var(--border, #8b97ad65); border-radius: 12px; font-size: 13px; }
header, .actions, .offer-toggle { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
header { justify-content: space-between; margin-bottom: 8px; }
.hint { opacity: .8; margin: 6px 0; }
.error { color: #e67c7c; }
.presets { list-style: none; padding: 0; display: grid; gap: 6px; }
.presets li { border: 1px solid #8b97ad65; border-radius: 8px; padding: 8px; overflow-wrap: anywhere; }
.presets p { margin: 4px 0; white-space: pre-wrap; }
.presets img { max-width: min(100%, 320px); max-height: 180px; object-fit: contain; }
fieldset { min-width: 0; border: 1px solid #8b97ad65; border-radius: 8px; display: grid; gap: 6px; }
fieldset label:not(.offer-toggle) { display: grid; gap: 4px; }
input:not([type=checkbox]), textarea { width: 100%; min-width: 0; padding: 4px; border: 1px solid #8b97ad65; border-radius: 4px; background: transparent; color: inherit; }
button { padding: 4px 8px; color: inherit; background: #8b97ad22; border: 1px solid #8b97ad65; border-radius: 6px; cursor: pointer; }
button[aria-pressed=true] { background: #789ff94b; }
button:disabled { opacity: .6; cursor: default; }
</style>
