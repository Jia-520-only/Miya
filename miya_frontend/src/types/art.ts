export interface ArtProviderInfo {
  name: string
  displayName: string
  description: string
  enabled: boolean
  model?: string
  available?: boolean
}

export interface ArtImageEntry {
  id: string
  filename: string
  path: string
  size: number
  provider: string
  prompt: string
  width: number
  height: number
  createdAt: string
  metadata?: Record<string, any>
}

export interface ArtGenerateResult {
  success: boolean
  taskId: string
  provider: string
  model: string
  prompt: string
  imageCount: number
  images: ArtImageEntry[]
  seed?: number
  width: number
  height: number
  generationTime: number
  error?: string
}

export interface ArtStats {
  totalImages: number
  totalSizeBytes: number
  totalSizeMb: number
}

export type ArtReferenceRole = 'reference_image' | 'style_reference' | 'scene_reference' | 'pose_reference'

export interface ArtGenerateParams {
  prompt: string
  provider?: string
  negativePrompt?: string
  width?: number
  height?: number
  steps?: number
  cfgScale?: number
  seed?: number | null
  numImages?: number
  style?: string
  references?: { role: ArtReferenceRole, imageData: string }[]
  confirmReferenceUpload?: boolean
}
