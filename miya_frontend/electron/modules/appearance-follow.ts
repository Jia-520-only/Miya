import type { AppearanceExpression, AppearanceFollowChoice, AppearanceFollowOffer } from '../../src/types/appearance-window'

const ticketTtl = 120_000
const switchCooldown = 15_000

/** An in-memory, single-use ticket for this open window and reply. */
export class AppearanceFollow {
  private pending?: AppearanceFollowOffer & { expiresAt: number }
  private lastSwitch = Number.NEGATIVE_INFINITY
  private applied = false

  private readonly createId: () => string
  private readonly now: () => number

  constructor(createId: () => string, now = () => performance.now()) {
    this.createId = createId
    this.now = now
  }

  prepare(expressions: AppearanceExpression[]): AppearanceFollowOffer | null {
    this.invalidate()
    const now = this.now()
    if (!expressions.length || now - this.lastSwitch < switchCooldown)
      return null
    const offer = { ticket: this.createId(), expressions: [...expressions] }
    this.pending = { ...offer, expiresAt: now + ticketTtl }
    return offer
  }

  take(ticket: unknown, choice: unknown, current: AppearanceExpression[]): AppearanceFollowChoice | null {
    const pending = this.pending
    if (!pending || ticket !== pending.ticket)
      return null
    this.invalidate()
    if (this.now() >= pending.expiresAt || !current.length)
      return null
    if (choice === 'base')
      return choice
    return pending.expressions.find(key => key === choice && current.includes(key)) ?? null
  }

  invalidate() {
    this.pending = undefined
  }

  markSwitch() {
    this.applied = true
    this.lastSwitch = this.now()
  }

  /** Preserve a manually pinned frame, but forget a frame chosen by old dialogue. */
  endContext() {
    this.invalidate()
    const applied = this.applied
    this.applied = false
    this.lastSwitch = Number.NEGATIVE_INFINITY
    return applied
  }
}
