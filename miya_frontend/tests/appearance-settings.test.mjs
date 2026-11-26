/* eslint-disable test/no-import-node-test -- Uses the project's Node test runner. */
import assert from 'node:assert/strict'
import test from 'node:test'
import { appearancePacks, appearanceStyle, AppearanceSelection, fitAppearanceBounds } from '../electron/modules/appearance-settings.ts'

test('legacy or malformed styles migrate; partial settings preserve color and clamp opacity', () => {
  const legacy = appearanceStyle(undefined)
  assert.deepEqual(legacy, { backgroundColor: '#121928', backgroundOpacity: 100, mediaOpacity: 100 })
  const styled = appearanceStyle({ backgroundColor: '#aabbcc', backgroundOpacity: -3, mediaOpacity: 52.6 }, legacy)
  assert.deepEqual(styled, { backgroundColor: '#aabbcc', backgroundOpacity: 0, mediaOpacity: 53 })
  assert.deepEqual(appearanceStyle({ backgroundColor: 'url(file:private)', mediaOpacity: -1 }, styled), {
    backgroundColor: '#aabbcc', backgroundOpacity: 0, mediaOpacity: 10,
  })
})

test('legacy bounds, saved dimensions, virtual monitors, and center action', () => {
  const area = { x: -800, y: 32, width: 800, height: 620 }
  assert.deepEqual(fitAppearanceBounds(area, { x: -2000, y: 0 }), { x: -800, y: 32, width: 380, height: 480 })
  assert.deepEqual(fitAppearanceBounds(area, { x: 42, y: 999, width: 1000, height: 360 }), {
    x: -800, y: 292, width: 800, height: 360,
  })
  assert.deepEqual(fitAppearanceBounds(area, { width: 400, height: 420 }, true), {
    x: -600, y: 132, width: 400, height: 420,
  })
})

test('temporary selection stays effective while permanent library/default changes', () => {
  const slot = new AppearanceSelection()
  const a = { id: 'default-a' }
  const b = { id: 'default-b' }
  const generated = { id: 'this-time' }
  assert.equal(slot.effective([a, b], a.id), a)
  slot.temporary = generated
  assert.equal(slot.effective([b], b.id), generated)
  assert.equal(slot.effective([], null), generated)
  slot.clear()
  assert.equal(slot.effective([b], b.id), b)
})


test('expression packs are scoped to their base and discard unknown, video, missing and self references', () => {
  const media = [
    { id: 'base', kind: 'image' }, { id: 'second', kind: 'image' },
    { id: 'smile', kind: 'image' }, { id: 'video', kind: 'video' },
  ]
  assert.deepEqual(appearancePacks(undefined, media), {})
  assert.deepEqual(appearancePacks({
    base: { smile: 'smile', thoughtful: 'video', surprised: 'base', other: 'second' },
    second: { thoughtful: 'smile', surprised: 'missing' },
    video: { smile: 'smile' },
  }, media), { base: { smile: 'smile' }, second: { thoughtful: 'smile' } })
  assert.deepEqual(appearancePacks({ base: { smile: 'smile' } }, media.filter(x => x.id !== 'smile')), {})
})

test('missing or failed expression falls back without taking over a temporary presentation', () => {
  const slot = new AppearanceSelection()
  const base = { id: 'base' }
  const smile = { id: 'smile' }
  const media = [base, smile]
  assert.equal(slot.effective(media, base.id, 'missing'), base)
  assert.equal(slot.effective(media, base.id, smile.id), smile)
  assert.equal(slot.failVariant(base.id, smile.id), false)
  assert.equal(slot.failVariant(smile.id, smile.id), true)
  assert.equal(slot.effective(media, base.id, smile.id), base)
  assert.equal(slot.failVariant(smile.id, smile.id), false)
  slot.retryVariant()
  slot.temporary = { id: 'temporary' }
  assert.equal(slot.failVariant(smile.id, smile.id), false)
  assert.equal(slot.effective(media, base.id, smile.id), slot.temporary)
  slot.clear()
  assert.equal(slot.effective(media, base.id, smile.id), smile)
})
