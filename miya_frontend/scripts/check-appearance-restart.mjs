import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { dirname, extname, isAbsolute, join, relative, resolve } from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'
import electron from 'electron'
import { build } from 'esbuild'

const root = fileURLToPath(new URL('..', import.meta.url))
const dist = join(root, 'dist')
const tmp = await mkdtemp(join(tmpdir(), 'miya-appearance-restart-'))
const appFile = join(tmp, 'main.mjs')
const profile = join(tmp, 'profile')
const configPath = join(profile, 'appearance-window.json')
const chosenId = '9194a37c-b27c-4567-879a-9bd024487cbf'
const smileId = '9194a37c-b27c-4567-879a-9bd024487cbe'
const image = join(tmp, 'test.png')
const smileImage = join(tmp, 'smile.png')
let offerExternal = false
let externalPolls = 0
let managedOffer = null
let heldPoll = null
const pictureId = 'a'.repeat(32)
let pictureLease = null
let holdPicture = false
const png = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+k0PcAAAAASUVORK5CYII='
let failFirstLoad = false
let firstFailure = 0
let failedRequests = 0
const taggedAppearanceRoutes = new Set()
const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css' }
const server = createServer(async (req, res) => {
  const { pathname } = new URL(req.url, 'http://127.0.0.1')
  if (pathname.startsWith('/api/desktop/appearance/')) {
    if (req.headers['x-miya-client'] !== 'desktop' || req.headers['x-miya-desktop-evidence'] !== 'appearance-v1') {
      req.resume()
      res.writeHead(400).end()
      return
    }
    taggedAppearanceRoutes.add(pathname)
    if (pathname.endsWith('/external/poll')) {
      const chunks = []
      for await (const chunk of req)
        chunks.push(chunk)
      const { expressions, managed, visible, allow_external: allowExternal, creative_lease: creative } = JSON.parse(Buffer.concat(chunks))
      externalPolls++
      if (managed && allowExternal && managedOffer) {
        const { action, hold } = managedOffer
        managedOffer = null
        if (action === 'show')
          assert.ok(expressions.includes('smile'))
        if (action === 'show' && !hold)
          assert.equal(visible, false, 'the managed lease can open a closed window')
        const isPicture = action === 'picture'
        if (isPicture) {
          assert.equal(visible, false)
          assert.match(creative, /^[a-f0-9-]{36}$/)
          pictureLease = creative
          holdPicture = hold
        }
        const next = isPicture ? { platform: 'weixin_ilink', picture: pictureId }
          : { platform: 'weixin_ilink', action, ...(action === 'show' ? { expression: 'smile' } : action === 'base' ? { action: undefined, expression: 'base' } : {}) }
        const send = () => res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ next }))
        if (hold && !isPicture)
          heldPoll = send
        else
          send()
        return
      }
      const next = offerExternal && expressions.includes('smile') ? { platform: 'weixin_ilink', expression: 'smile' } : null
      res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ next }))
      return
    }
    if (pathname.endsWith(`/external/pictures/${pictureId}`)) {
      const pngBytes = Buffer.from(png, 'base64')
      assert.equal(req.headers['x-miya-creative-lease'], pictureLease)
      const send = () => res.writeHead(200, { 'Content-Type': 'image/png', 'Content-Length': pngBytes.length }).end(pngBytes)
      if (holdPicture)
        heldPoll = send
      else
        send()
      return
    }
    req.resume()
    res.writeHead(200, { 'Content-Type': 'application/json' }).end('{"identity_policy":"primary_owner"}')
    return
  }
  if (pathname.startsWith('/fixture/manage/')) {
    const action = pathname.split('/').at(-1)
    if (action === 'waiting') {
      res.writeHead(200).end(heldPoll ? 'yes' : 'no')
    }
    else if (action === 'release') {
      heldPoll?.()
      heldPoll = null
      res.writeHead(200).end()
    }
    else {
      managedOffer = { action: action.replace(/^late-/, ''), hold: action.startsWith('late-') }
      res.writeHead(200).end()
    }
    return
  }
  if (pathname === '/host.html') {
    res.writeHead(200, { 'Content-Type': 'text/html' }).end('<!doctype html><title>Restart fixture</title>')
    return
  }
  if (failFirstLoad && pathname === '/src/appearance-app/index.html') {
    firstFailure ||= Date.now()
    if (Date.now() < firstFailure + 450) {
      failedRequests++
      res.destroy()
      return
    }
  }
  const file = resolve(dist, `.${pathname}`)
  const rel = relative(dist, file)
  if (rel.startsWith('..') || isAbsolute(rel)) {
    res.writeHead(404).end()
    return
  }
  try {
    const bytes = await readFile(file)
    res.writeHead(200, { 'Content-Type': mime[extname(file)] || 'application/octet-stream' }).end(bytes)
  }
  catch {
    res.writeHead(404).end()
  }
})

try {
  await readFile(join(dist, 'src/appearance-app/index.html'))
  await mkdir(profile)
  await writeFile(image, Buffer.from(png, 'base64'))
  await writeFile(configPath, JSON.stringify({
    mode: 'framed', alwaysOnTop: false, selectedId: chosenId,
    media: [{ id: chosenId, name: 'isolated fixture', path: image, kind: 'image' }],
  }))
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()
  const fixtureDeps = {
    name: 'restart-fixture-dependencies',
    setup(plugin) {
      plugin.onResolve({ filter: /^\.\/(backend|window)$/ }, args => ({ path: args.path, namespace: 'fixture' }))
      plugin.onLoad({ filter: /.*/, namespace: 'fixture' }, args => ({
        contents: args.path.endsWith('backend')
          ? `export const readPortsFromDisk = () => ({ web_api: ${port} })`
          : 'export const getMainWindow = () => globalThis.miyaTestHost ?? null',
      }))
    },
  }
  await build({ entryPoints: [join(root, 'tests/appearance-restart.electron.ts')], outfile: appFile,
    bundle: true, platform: 'node', format: 'esm', external: ['electron'], plugins: [fixtureDeps] })
  await build({ entryPoints: [join(root, 'electron/preload.ts')], outfile: join(tmp, 'preload.cjs'),
    bundle: true, platform: 'node', format: 'cjs', external: ['electron'] })

  async function launch(scenario) {
    const env = { ...process.env, MIYA_RESTART_PROFILE: profile, MIYA_RESTART_SCENARIO: scenario,
      MIYA_RESTART_MEDIA: chosenId, MIYA_RESTART_SMILE: smileId, VITE_DEV_SERVER_URL: `http://127.0.0.1:${port}` }
    delete env.ELECTRON_RUN_AS_NODE
    const result = await promisify(execFile)(electron, [appFile], { env, windowsHide: true, timeout: 18000 })
      .catch((err) => { throw new Error(`Electron restart scenario failed: ${scenario}\n${err.stdout}\n${err.stderr}`, { cause: err }) })
    console.log(`PASS ${scenario}`)
    return { config: JSON.parse(await readFile(configPath, 'utf8')), output: result.stdout }
  }
  const first = await launch('manual-open')
  assert.equal(first.config.visible, true)
  assert.ok(taggedAppearanceRoutes.has('/api/desktop/appearance/external/status'))
  assert.ok(taggedAppearanceRoutes.has('/api/desktop/appearance/evidence'))
  assert.deepEqual(first.config.bounds, JSON.parse(first.output.match(/RESTORED_BOUNDS (\{[^\r\n]+\})/)[1]))
  assert.deepEqual((await launch('restore')).config.bounds, first.config.bounds)
  assert.equal((await launch('immediate-exit')).config.visible, true)
  failFirstLoad = true
  assert.equal((await launch('restore')).config.visible, true)
  assert.ok(failedRequests > 0, 'cold-start test interrupted actual navigation')
  failFirstLoad = false
  assert.equal((await launch('renderer-crash')).config.visible, true)
  assert.equal((await launch('manual-close')).config.visible, false)
  await launch('stays-closed')
  assert.equal((await launch('temporary')).config.visible, false)
  await launch('stays-closed')
  await writeFile(smileImage, Buffer.from(png, 'base64'))
  const stored = JSON.parse(await readFile(configPath, 'utf8'))
  await writeFile(configPath, JSON.stringify({ ...stored, visible: true, followMiya: true,
    media: [...stored.media, { id: smileId, name: 'fixture expression', path: smileImage, kind: 'image' }],
  }))
  offerExternal = true
  await launch('external-follow')
  assert.ok(externalPolls > 0, 'visible small window polls with the main window hidden')
  offerExternal = false
  const externalConfig = JSON.parse(await readFile(configPath, 'utf8'))
  await writeFile(configPath, JSON.stringify({ ...externalConfig, visible: false, followMiya: false,
    followExternal: true, managedByMiya: true,
  }))
  const managed = await launch('managed-window')
  assert.equal(managed.config.visible, false)
  assert.equal(managed.config.managedByMiya, false)
  await launch('stays-closed')
  await writeFile(configPath, JSON.stringify({ ...managed.config, mode: 'transparent', managedByMiya: true }))
  const scene = await launch('managed-scene')
  assert.equal(scene.config.mode, 'transparent')
  assert.equal(scene.config.selectedId, chosenId)
  assert.equal(scene.config.managedByMiya, false)
  console.log('Electron appearance scenarios passed, including managed scene delivery and manual takeover.')
}
finally {
  await new Promise((resolve) => {
    server.close(resolve)
    server.closeAllConnections()
  })
  // Only the test-created child of the OS temp directory is eligible for cleanup.
  assert.equal(dirname(resolve(tmp)), resolve(tmpdir()))
  await rm(tmp, { recursive: true, force: true, maxRetries: 4, retryDelay: 150 })
}
