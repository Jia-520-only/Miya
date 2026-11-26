export const appearanceExpressions = [
  { key: 'smile', label: '微笑' },
  { key: 'surprised', label: '惊讶' },
  { key: 'thoughtful', label: '若有所思' },
] as const
export type AppearanceExpression = typeof appearanceExpressions[number]['key']
export type AppearanceFollowChoice = AppearanceExpression | 'base'
export interface AppearanceFollowOffer {
  ticket: string
  expressions: AppearanceExpression[]
}
export type AppearanceVariants = Partial<Record<AppearanceExpression, string>>

export type AppearanceMode = 'transparent' | 'framed'
export type AppearanceObservation = 'image_paint_ready' | 'video_first_frame' | 'load_failed'

export interface AppearanceMedia {
  id: string
  name: string
  kind: 'image' | 'video'
}

export interface AppearanceStyle {
  backgroundColor: string
  backgroundOpacity: number
  mediaOpacity: number
}

export interface PictureFollowScope { id: string, sessionId: string, replyId: string, userId: string }

export type ExternalFollowStatus = 'off' | 'follow_disabled' | 'window_unavailable' | 'manual_display' | 'no_expressions' | 'connecting' | 'ready'

export interface AppearanceWindowState {
  mode: AppearanceMode
  alwaysOnTop: boolean
  visible: boolean
  followMiya: boolean
  followPictures: boolean
  followExternal: boolean
  managedByMiya: boolean
  followedPicture: AppearanceMedia | null
  externalSource: string | null
  externalLastSource: string | null
  externalUsesOwnerIdentity: boolean
  externalFollowStatus: ExternalFollowStatus
  media: AppearanceMedia[]
  selectedId: string | null
  temporary: AppearanceMedia | null
  activeId: string | null
  variants: AppearanceVariants
  expression: AppearanceExpression | null
  expressionFallback: boolean
  size: { width: number, height: number }
  style: AppearanceStyle
  frameStatus: 'waiting' | 'presented' | 'load_failed' | 'unknown' | null
  presentationId: string | null
}

export interface AppearanceWindowAPI {
  getState: () => Promise<AppearanceWindowState>
  reportPresentation: (id: string, observation: AppearanceObservation) => Promise<void>
  setVisible: (visible: boolean) => Promise<void>
  setMode: (mode: AppearanceMode) => Promise<void>
  setAlwaysOnTop: (enabled: boolean) => Promise<void>
  setStyle: (patch: Partial<AppearanceStyle>) => Promise<void>
  setSize: (patch: Partial<AppearanceWindowState['size']>) => Promise<void>
  resetLayout: () => Promise<void>
  centerWindow: () => Promise<void>
  showTemporary: (libraryId?: string) => Promise<void>
  showAuthorized: (grantId: string) => Promise<void>
  clearTemporary: () => Promise<void>
  addMedia: () => Promise<void>
  selectMedia: (id: string) => Promise<void>
  setVariant: (baseId: string, expression: AppearanceExpression, id: string | null) => Promise<void>
  previewExpression: (expression: AppearanceExpression | null) => Promise<void>
  setFollowMiya: (enabled: boolean) => Promise<void>
  setFollowPictures: (enabled: boolean) => Promise<void>
  setFollowExternal: (enabled: boolean) => Promise<void>
  setManagedByMiya: (enabled: boolean) => Promise<void>
  preparePictureFollow: () => Promise<string | null>
  applyPictureFollow: (ticket: string, scope: PictureFollowScope) => Promise<void>
  cancelPictureFollow: () => Promise<void>
  prepareFollow: () => Promise<AppearanceFollowOffer | null>
  applyFollow: (ticket: string, expression: AppearanceFollowChoice) => Promise<void>
  endFollowContext: () => Promise<void>
  removeMedia: (id: string) => Promise<void>
  onChange: (listener: (state: AppearanceWindowState) => void) => () => void
}
