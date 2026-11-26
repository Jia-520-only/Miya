/* eslint-disable test/no-import-node-test -- Uses the project's Node test runner. */
import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate as settle, setTimeout as wait } from 'node:timers/promises'
import { AppearancePresentation } from '../electron/modules/appearance-presentation.ts'

function setup(timeout, publisher) {
  let sequence = 0
  const events = []
  const tracker = new AppearancePresentation(() => `attempt-${++sequence}`, async (event) => {
    events.push(event)
    await publisher?.(event)
  }, timeout)
  return { tracker, events }
}

const image = { id: 'image', kind: 'image' }
const video = { id: 'video', kind: 'video' }

test('a window is not evidence; a matching visible image report is recorded once', async () => {
  const { tracker, events } = setup()
  tracker.select(image)
  const id = tracker.id
  await settle()
  assert.deepEqual(events, [])
  assert.equal(tracker.observe(id, 'image_paint_ready', false), false)
  assert.equal(tracker.observe(id, 'video_first_frame', true), false)
  assert.equal(tracker.observe(id, 'image_paint_ready', true), true)
  assert.equal(tracker.observe(id, 'image_paint_ready', true), false)
  tracker.finish('closed')
  await settle()
  assert.deepEqual(events.map(event => event.status), ['presented', 'closed_after_presentation'])
  assert.equal(events[0].media_id, 'image')
})

test('changing or reopening media invalidates late callbacks', async () => {
  const { tracker, events } = setup()
  tracker.select(image)
  const oldId = tracker.id
  tracker.select(video)
  const videoId = tracker.id
  assert.notEqual(oldId, videoId)
  assert.equal(tracker.observe(oldId, 'image_paint_ready', true), false)
  assert.equal(tracker.observe(videoId, 'image_paint_ready', true), false)
  assert.equal(tracker.observe(videoId, 'video_first_frame', true), true)
  tracker.finish('closed')
  tracker.select(video)
  tracker.select(video)
  assert.notEqual(tracker.id, videoId)
  assert.equal(tracker.observe(videoId, 'video_first_frame', true), false)
  tracker.finish('closed')
  await settle()
  const statusFor = id => events.filter(event => event.presentation_id === id).map(event => event.status)
  assert.deepEqual(statusFor(oldId), ['replaced_before_presentation'])
  assert.deepEqual(statusFor(videoId), ['presented', 'closed_after_presentation'])
  assert.deepEqual(statusFor('attempt-3'), ['closed_before_presentation'])
})

test('failed, interrupted, and timed-out attempts do not become presentation evidence', async () => {
  const { tracker, events } = setup(5)
  tracker.select(image)
  const id = tracker.id
  assert.equal(tracker.observe(id, 'load_failed', true), true)
  assert.equal(tracker.observe(id, 'image_paint_ready', true), false)
  tracker.finish('closed')
  tracker.select(video)
  tracker.finish('interrupted')
  tracker.select(image)
  await wait(30)
  assert.equal(tracker.observe(tracker.id, 'image_paint_ready', true), false)
  tracker.finish('closed')
  assert.deepEqual(events.map(event => event.status), ['load_failed', 'interrupted_before_presentation', 'unknown_timeout'])
})

test('decoder errors after a first frame record interruption only once without retry', async () => {
  const { tracker, events } = setup()
  tracker.select(video)
  const id = tracker.id
  tracker.observe(id, 'video_first_frame', true)
  tracker.observe(id, 'load_failed', true)
  tracker.observe(id, 'load_failed', true)
  tracker.select(video)
  assert.equal(tracker.id, id)
  tracker.finish('closed')
  await settle()
  assert.deepEqual(events.map(event => event.status), ['presented', 'interrupted_after_presentation'])
})

test('closing during a pending request preserves order without retrying a failed write', async () => {
  let rejectFirst
  const first = new Promise((_, reject) => {
    rejectFirst = reject
  })
  const { tracker, events } = setup(undefined, async ({ status }) => {
    if (status === 'presented')
      await first
  })
  tracker.select(image)
  tracker.observe(tracker.id, 'image_paint_ready', true)
  tracker.finish('closed')
  await settle()
  assert.deepEqual(events.map(event => event.status), ['presented'])
  rejectFirst(new Error('offline'))
  await settle()
  assert.deepEqual(events.map(event => event.status), ['presented', 'closed_after_presentation'])
})

test('one authorized attempt retains its backend-assigned ID and scope through the end', async () => {
  const { tracker, events } = setup()
  tracker.select(image, 'authorized-attempt')
  assert.equal(tracker.id, 'authorized-attempt')
  tracker.select(image, 'authorized-attempt')
  tracker.observe(tracker.id, 'image_paint_ready', true)
  tracker.select(video)
  tracker.finish('closed')
  await settle()
  const scoped = events.filter(event => event.conversation_scoped)
  assert.deepEqual(scoped.map(event => [event.presentation_id, event.status]), [
    ['authorized-attempt', 'presented'], ['authorized-attempt', 'replaced_after_presentation'],
  ])
  assert.equal(events.find(event => event.media_id === 'video').conversation_scoped, undefined)
})

test('device frame status reports presentation evidence, not just a selected file', async () => {
  const { tracker } = setup()
  assert.equal(tracker.frameStatus, null)
  tracker.select(image)
  assert.equal(tracker.frameStatus, 'waiting')
  tracker.observe(tracker.id, 'image_paint_ready', false)
  assert.equal(tracker.frameStatus, 'waiting')
  tracker.observe(tracker.id, 'image_paint_ready', true)
  assert.equal(tracker.frameStatus, 'presented')
  tracker.select(video)
  assert.equal(tracker.frameStatus, 'waiting')
  tracker.observe(tracker.id, 'load_failed', true)
  assert.equal(tracker.frameStatus, 'load_failed')
  tracker.finish('closed')
  assert.equal(tracker.frameStatus, null)
  await settle()
})
