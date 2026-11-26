import { useStorage } from '@vueuse/core'
import { apiUrl } from '@/utils/api-url'
import { CONFIG } from '@/utils/config'

export const allowMiyaPictureOffers = useStorage('miya.desktop.creative.allow-offers', false)
export const allowMiyaAutonomousDrawing = useStorage('miya.desktop.creative.allow-autonomous', false)
export const creativeUserId = () => CONFIG.value.ui?.desktop_usg_id || 'desktop_user'

export interface CreativePreset {
  id: string
  kind: 'outfit' | 'place' | 'style'
  name: string
  description: string
  has_image: boolean
}

export function libraryUrl(suffix = '', userId = creativeUserId()) {
  return apiUrl(`/api/desktop/creative/library${suffix}?${new URLSearchParams({ user_id: userId })}`)
}

export async function creativeResponse(response: Response) {
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new Error(typeof body?.detail === 'string' ? body.detail : '本机创作请求失败，请重试。')
  }
  return response
}
