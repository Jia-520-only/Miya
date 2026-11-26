import type { AppearanceMedia, AppearanceObservation, AppearanceWindowState } from '../../src/types/appearance-window'

export type FinishReason = 'closed' | 'replaced' | 'interrupted'
export type PresentationStatus = 'presented' | 'load_failed' | 'unknown_timeout'
  | 'closed_before_presentation' | 'replaced_before_presentation' | 'interrupted_before_presentation'
  | 'closed_after_presentation' | 'replaced_after_presentation' | 'interrupted_after_presentation'

export interface PresentationEvidence {
  presentation_id: string
  media_id: string
  media_kind: AppearanceMedia['kind']
  status: PresentationStatus
  conversation_scoped?: true
}

interface Attempt {
  id: string
  mediaId: string
  kind: AppearanceMedia['kind']
  conversationScoped: boolean
  outcome?: PresentationStatus
  ended?: boolean
  timer?: ReturnType<typeof setTimeout>
  publishing?: Promise<void>
}

/** Main-process ownership of one selected-media presentation at a time. */
export class AppearancePresentation {
  private current?: Attempt
  private readonly createId: () => string
  private readonly publish: (evidence: PresentationEvidence) => Promise<void>
  private readonly timeoutMs: number

  constructor(createId: () => string, publish: (evidence: PresentationEvidence) => Promise<void>, timeoutMs = 20_000) {
    this.createId = createId
    this.publish = publish
    this.timeoutMs = timeoutMs
  }

  get id() {
    return this.current?.id ?? null
  }

  get frameStatus(): AppearanceWindowState['frameStatus'] {
    const attempt = this.current
    if (!attempt)
      return null
    if (attempt.ended || attempt.outcome === 'unknown_timeout')
      return 'unknown'
    return attempt.outcome === 'presented' || attempt.outcome === 'load_failed' ? attempt.outcome : 'waiting'
  }

  select(media?: Pick<AppearanceMedia, 'id' | 'kind'>, authorizedId?: string) {
    if (media?.id === this.current?.mediaId)
      return
    this.finish('replaced')
    if (!media)
      return
    const attempt: Attempt = {
      id: authorizedId ?? this.createId(), mediaId: media.id, kind: media.kind, conversationScoped: Boolean(authorizedId),
    }
    this.current = attempt
    attempt.timer = setTimeout(() => {
      if (this.current === attempt && !attempt.outcome)
        this.resolve(attempt, 'unknown_timeout')
    }, this.timeoutMs)
  }

  observe(id: string, observation: AppearanceObservation, visible: boolean) {
    const attempt = this.current
    if (!attempt || attempt.id !== id)
      return false
    if (observation === 'load_failed') {
      if (attempt.outcome === 'presented' && !attempt.ended)
        this.end(attempt, 'interrupted')
      else if (!attempt.outcome)
        this.resolve(attempt, 'load_failed')
      else
        return false
      return true
    }
    if (!visible || attempt.outcome)
      return false
    const expected = attempt.kind === 'image' ? 'image_paint_ready' : 'video_first_frame'
    if (observation !== expected)
      return false
    this.resolve(attempt, 'presented')
    return true
  }

  finish(reason: FinishReason) {
    const attempt = this.current
    if (!attempt)
      return
    this.current = undefined
    if (!attempt.outcome)
      this.resolve(attempt, `${reason}_before_presentation`)
    else if (attempt.outcome === 'presented' && !attempt.ended)
      this.end(attempt, reason)
  }

  private end(attempt: Attempt, reason: FinishReason) {
    attempt.ended = true
    this.record(attempt, `${reason}_after_presentation`)
  }

  private resolve(attempt: Attempt, status: PresentationStatus) {
    clearTimeout(attempt.timer)
    attempt.outcome = status
    this.record(attempt, status)
  }

  private record(attempt: Attempt, status: PresentationStatus) {
    const evidence: PresentationEvidence = {
      presentation_id: attempt.id,
      media_id: attempt.mediaId,
      media_kind: attempt.kind,
      ...(attempt.conversationScoped ? { conversation_scoped: true } : {}),
      status,
    }
    // Order the outcome and its end; never replay against a future window.
    attempt.publishing = (attempt.publishing ?? Promise.resolve())
      .then(() => this.publish(evidence))
      .catch(() => {})
  }
}
