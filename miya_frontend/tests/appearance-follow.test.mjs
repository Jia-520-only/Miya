/* eslint-disable test/no-import-node-test -- Uses the project's Node test runner. */
import assert from 'node:assert/strict'
import test from 'node:test'
import { AppearanceFollow } from '../electron/modules/appearance-follow.ts'

function rig() {
  let clock = 0
  let count = 0
  const follow = new AppearanceFollow(() => `ticket-${++count}`, () => clock)
  return { follow, advance: ms => (clock += ms) }
}

test('only the most recent live ticket can switch to an offered expression, once', () => {
  const { follow } = rig()
  assert.equal(follow.prepare([]), null)
  const old = follow.prepare(['smile'])
  const next = follow.prepare(['thoughtful'])
  assert.equal(follow.take(old.ticket, 'smile', ['smile', 'thoughtful']), null)
  assert.equal(follow.take(next.ticket, 'thoughtful', ['thoughtful']), 'thoughtful')
  assert.equal(follow.take(next.ticket, 'base', ['thoughtful']), null)
  const last = follow.prepare(['smile'])
  assert.equal(follow.take(last.ticket, 'thoughtful', ['smile', 'thoughtful']), null)
})

test('closed, pinned, invalidated, expired or changed packs cannot take an old choice', () => {
  const { follow, advance } = rig()
  const closed = follow.prepare(['smile'])
  assert.equal(follow.take(closed.ticket, 'base', []), null)
  const missing = follow.prepare(['smile'])
  assert.equal(follow.take(missing.ticket, 'smile', ['thoughtful']), null)
  const pinned = follow.prepare(['smile'])
  follow.invalidate()
  assert.equal(follow.take(pinned.ticket, 'smile', ['smile']), null)
  const stale = follow.prepare(['smile'])
  advance(120_000)
  assert.equal(follow.take(stale.ticket, 'smile', ['smile']), null)
})

test('cooldown prevents rapid automatic swaps; leaving chat invalidates and forgets the automatic frame', () => {
  const { follow, advance } = rig()
  const first = follow.prepare(['smile'])
  assert.equal(follow.take(first.ticket, 'smile', ['smile']), 'smile')
  follow.markSwitch()
  assert.equal(follow.prepare(['smile']), null)
  advance(15_000)
  const later = follow.prepare(['smile'])
  assert.equal(follow.endContext(), true)
  assert.equal(follow.take(later.ticket, 'base', ['smile']), null)
  assert.equal(follow.endContext(), false)
})
