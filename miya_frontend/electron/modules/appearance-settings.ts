import type { AppearanceExpression, AppearanceMedia, AppearanceStyle, AppearanceVariants } from '../../src/types/appearance-window'

export const defaultAppearanceSize = { width: 380, height: 480 }
export const minAppearanceSize = { width: 240, height: 300 }
export const defaultAppearanceStyle: AppearanceStyle = {
  backgroundColor: '#121928',
  backgroundOpacity: 100,
  mediaOpacity: 100,
}

interface Bounds { x: number, y: number, width: number, height: number }

function clamp(value: number, min: number, max: number) {
  return Math.max(min, Math.min(value, max))
}
function integer(value: unknown, fallback: number, min: number, max: number) {
  return typeof value === 'number' && Number.isFinite(value) ? clamp(Math.round(value), min, max) : fallback
}

export function appearanceStyle(input: unknown, fallback = defaultAppearanceStyle): AppearanceStyle {
  const { backgroundColor, backgroundOpacity, mediaOpacity } = (input ?? {}) as Partial<AppearanceStyle>
  return {
    backgroundColor: typeof backgroundColor === 'string' && /^#[0-9a-f]{6}$/i.test(backgroundColor)
      ? backgroundColor : fallback.backgroundColor,
    backgroundOpacity: integer(backgroundOpacity, fallback.backgroundOpacity, 0, 100),
    mediaOpacity: integer(mediaOpacity, fallback.mediaOpacity, 10, 100),
  }
}

export function appearanceSize(input?: Partial<Bounds>, fallback = defaultAppearanceSize) {
  return {
    width: integer(input?.width, fallback.width, minAppearanceSize.width, 4096),
    height: integer(input?.height, fallback.height, minAppearanceSize.height, 4096),
  }
}

export function fitAppearanceBounds(area: Bounds, saved?: Partial<Bounds>, center = false): Bounds {
  const size = appearanceSize(saved)
  const width = Math.min(size.width, area.width)
  const height = Math.min(size.height, area.height)
  const x = center ? area.x + Math.floor((area.width - width) / 2) : saved?.x ?? area.x + 28
  const y = center ? area.y + Math.floor((area.height - height) / 2) : saved?.y ?? area.y + area.height - height - 32
  return { width, height, x: clamp(x, area.x, area.x + area.width - width), y: clamp(y, area.y, area.y + area.height - height) }
}

export function isAppearanceExpression(value: unknown): value is AppearanceExpression {
  return value === 'smile' || value === 'surprised' || value === 'thoughtful'
}

/** Bind image-only variants to an explicit base. Never inherit a different base's expressions. */
export function appearancePacks(input: unknown, media: AppearanceMedia[]): Record<string, AppearanceVariants> {
  const packs: Record<string, AppearanceVariants> = {}
  if (!input || typeof input !== 'object')
    return packs
  const images = new Set(media.filter(item => item.kind === 'image').map(item => item.id))
  for (const [baseId, variants] of Object.entries(input)) {
    if (!images.has(baseId) || !variants || typeof variants !== 'object')
      continue
    const valid: AppearanceVariants = {}
    for (const [expression, id] of Object.entries(variants)) {
      if (isAppearanceExpression(expression) && typeof id === 'string' && id !== baseId && images.has(id))
        valid[expression] = id
    }
    if (Object.keys(valid).length)
      packs[baseId] = valid
  }
  return packs
}

export class AppearanceSelection<T extends { id: string }> {
  temporary?: T

  private failedVariantId?: string

  effective(media: T[], selectedId: string | null, variantId?: string) {
    const variant = variantId && variantId !== this.failedVariantId
      ? media.find(item => item.id === variantId) : undefined
    return this.temporary ?? variant ?? media.find(item => item.id === selectedId)
  }

  failVariant(mediaId: string, variantId?: string) {
    if (this.temporary || mediaId !== variantId || this.failedVariantId === variantId)
      return false
    this.failedVariantId = variantId
    return true
  }

  retryVariant() {
    this.failedVariantId = undefined
  }

  clear() {
    this.temporary = undefined
  }
}
