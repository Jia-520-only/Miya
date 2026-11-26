import type { ArtGenerateParams, ArtGenerateResult, ArtImageEntry, ArtProviderInfo, ArtStats } from '@/types/art'
import { apiPort, getApiPort } from '@/utils/api-port'
import { ApiClient } from './index'

export class ArtApiClient extends ApiClient {
  async getProviders(): Promise<{ success: boolean, providers: ArtProviderInfo[] }> {
    return this.instance.get('/api/art/providers')
  }

  async refreshProviders(): Promise<{ success: boolean, providers: ArtProviderInfo[] }> {
    return this.instance.get('/api/art/providers/refresh')
  }

  async generate(params: ArtGenerateParams): Promise<ArtGenerateResult> {
    if (params.references?.length)
      return this.instance.post('/api/art/generate-with-references', params, { timeout: 540_000 })
    return this.instance.post('/api/art/generate', params)
  }

  async getGallery(params: {
    provider?: string
    limit?: number
    offset?: number
  } = {}): Promise<{ success: boolean, images: ArtImageEntry[], total: number }> {
    return this.instance.get('/api/art/gallery', { params })
  }

  async deleteImage(imageId: string): Promise<{ success: boolean }> {
    return this.instance.delete(`/api/art/image/${imageId}`)
  }

  async clearGallery(): Promise<{ success: boolean, deleted: number }> {
    return this.instance.delete('/api/art/gallery/clear')
  }

  async getStats(): Promise<{ success: boolean, stats: ArtStats }> {
    return this.instance.get('/api/art/stats')
  }

  getImageUrl(filename: string): string {
    return `http://localhost:${getApiPort()}/api/art/image/${filename}`
  }
}

export default new ArtApiClient(apiPort)
