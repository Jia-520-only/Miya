import { strict as assert } from 'node:assert'
import { join } from 'node:path'
import process from 'node:process'
import { setTimeout as delay } from 'node:timers/promises'
import { app, BrowserWindow, protocol } from 'electron'
import { registerAppearanceWindow, toggleAppearanceWindow } from '../electron/modules/appearance-window'

const profile = process.env.MIYA_RESTART_PROFILE!
const scenario = process.env.MIYA_RESTART_SCENARIO!
app.setPath('userData', profile)
protocol.registerSchemesAsPrivileged([
  { scheme: 'miya-appearance', privileges: { standard: true, secure: true, stream: true } },
])
app.on('window-all-closed', () => {})

function preview() {
  return BrowserWindow.getAllWindows().find(win => win.getTitle().includes('形象展示'))
}

async function waitFor<T>(check: () => T | Promise<T>, label: string) {
  const until = Date.now() + 9500
  while (Date.now() < until) {
    const result = await check()
    if (result)
      return result
    await delay(45)
  }
  throw new Error(`Timed out: ${label}`)
}

async function visibleFrame() {
  const win = preview()
  if (!win?.isVisible() || win.webContents.isLoading())
    return false
  return win.webContents.executeJavaScript(`Promise.all([
    window.appearanceWindow.getState(),
    Promise.resolve(Array.from(document.images).some(img => img.naturalWidth && img.getClientRects().length)),
  ]).then(([state, painted]) => state.visible && state.frameStatus === 'presented' && painted)`)
    .catch(() => false)
}

async function run() {
  try {
    await app.whenReady()
    const host = new BrowserWindow({ show: false, webPreferences: { preload: join(import.meta.dirname, 'preload.cjs'), sandbox: true } })
    const hostUrl = new URL('/host.html', process.env.VITE_DEV_SERVER_URL).href
    registerAppearanceWindow(url => url === hostUrl)
    // The harness supplies a real trusted host for opening a one-time display.
    Object.assign(globalThis, { miyaTestHost: host })
    await host.loadURL(hostUrl)
    if (scenario === 'manual-open') {
      assert.equal(preview(), undefined, 'old profile is closed by default')
      toggleAppearanceWindow()
    }
    if (scenario === 'temporary') {
      assert.equal(preview(), undefined)
      await host.webContents.executeJavaScript(`window.appearanceWindow.showTemporary('${process.env.MIYA_RESTART_MEDIA}')`)
    }
    if (scenario === 'managed-scene') {
      const command = async (action: string) => (await fetch(new URL(`/fixture/manage/${action}`, hostUrl))).text()
      const stateOfWindow = () => host.webContents.executeJavaScript('window.appearanceWindow.getState()')
      assert.equal(preview(), undefined)
      assert.equal(host.isVisible(), false)
      await command('picture')
      await waitFor(async () => {
        if (!await visibleFrame()) return false
        const state = await preview()!.webContents.executeJavaScript('window.appearanceWindow.getState()')
        return state.mode === 'framed' && state.activeId === state.followedPicture?.id
      }, 'a shared picture opened a closed window in framed mode')
      await host.webContents.executeJavaScript('window.appearanceWindow.endFollowContext()')
      assert.ok((await stateOfWindow()).followedPicture, 'a displayed scene stays through desktop chat navigation')
      await command('base')
      await waitFor(async () => {
        const state = await stateOfWindow()
        return !state.followedPicture && state.activeId === process.env.MIYA_RESTART_MEDIA
      }, 'returned to the base portrait')
      await command('hide')
      await waitFor(() => !preview(), 'managed hide')
      await command('late-picture')
      await waitFor(async () => (await command('waiting')) === 'yes', 'managed PNG request in flight')
      await host.webContents.executeJavaScript('window.appearanceWindow.setManagedByMiya(false)')
      await command('release')
      await delay(1300)
      assert.equal(preview(), undefined, 'revoking management discards a late PNG')
    }
    else if (scenario === 'managed-window') {
      const command = async (action: string) => (await fetch(new URL(`/fixture/manage/${action}`, hostUrl))).text()
      const stateOfWindow = () => host.webContents.executeJavaScript('window.appearanceWindow.getState()')
      assert.equal(preview(), undefined)
      assert.equal((await stateOfWindow()).managedByMiya, true)
      const openWithSmile = async () => {
        await command('show')
        await waitFor(async () => {
          const state = await stateOfWindow()
          return state.activeId === process.env.MIYA_RESTART_SMILE && state.expression === 'smile'
            && state.externalSource === 'weixin_ilink' && await visibleFrame()
        }, 'managed window opened and painted the selected smile')
      }
      await openWithSmile()
      await command('compact')
      await waitFor(() => preview()?.getBounds().width === 280, 'managed compact layout')
      await command('pin')
      await waitFor(() => preview()?.isAlwaysOnTop(), 'managed always-on-top')
      await command('hide')
      await waitFor(() => !preview(), 'managed hide')
      assert.equal((await stateOfWindow()).managedByMiya, true)
      await openWithSmile()
      await command('late-show')
      await waitFor(async () => (await command('waiting')) === 'yes', 'an in-flight managed response')
      preview()!.close()
      await waitFor(() => !preview(), 'manual native close')
      assert.equal((await stateOfWindow()).managedByMiya, false)
      await command('release')
      await delay(2200)
      assert.equal(preview(), undefined, 'manual takeover discards the late show response')
    }
    else if (scenario === 'stays-closed') {
      await delay(800)
      assert.equal(preview(), undefined)
    }
    else {
      await waitFor(visibleFrame, 'a real visible PNG frame')
      const win = preview()!
      const state = await win.webContents.executeJavaScript('window.appearanceWindow.getState()')
      assert.equal(state.mode, 'framed')
      assert.equal(Boolean(state.temporary), scenario === 'temporary')
      if (scenario === 'external-follow') {
        const stateOfPreview = () => win.webContents.executeJavaScript('window.appearanceWindow.getState()')
        assert.equal(state.externalFollowStatus, 'off')
        assert.equal(host.isVisible(), false)
        await win.webContents.executeJavaScript('window.appearanceWindow.setFollowExternal(true)')
        assert.equal((await stateOfPreview()).externalFollowStatus, 'no_expressions')
        await host.webContents.executeJavaScript(`window.appearanceWindow.setVariant('${process.env.MIYA_RESTART_MEDIA}', 'smile', '${process.env.MIYA_RESTART_SMILE}')`)
        await waitFor(async () => {
          const current = await stateOfPreview()
          return current.externalFollowStatus === 'ready' && current.externalSource === 'weixin_ilink'
            && current.expression === 'smile' && current.activeId === process.env.MIYA_RESTART_SMILE && await visibleFrame()
        }, 'external choice painted while main window is hidden')
        await host.webContents.executeJavaScript('window.appearanceWindow.endFollowContext()')
        assert.equal((await stateOfPreview()).expression, 'smile')
        await win.webContents.executeJavaScript('window.appearanceWindow.setFollowExternal(false)')
        assert.equal((await stateOfPreview()).externalFollowStatus, 'off')
        assert.equal((await stateOfPreview()).externalSource, null)
      }
      if (scenario === 'manual-open') {
        await win.webContents.executeJavaScript('window.appearanceWindow.centerWindow()')
        console.log('RESTORED_BOUNDS', JSON.stringify(win.getBounds()))
      }
      if (scenario === 'manual-close') {
        const closed = waitFor(() => !preview(), 'user closed the preview')
        void win.webContents.executeJavaScript('window.appearanceWindow.setVisible(false)').catch(() => {})
        await closed
      }
      if (scenario === 'renderer-crash') {
        win.webContents.forcefullyCrashRenderer()
        await waitFor(() => !preview(), 'crashed preview has closed')
      }
    }
    if (scenario === 'immediate-exit')
      app.exit(0)
    else
      app.quit()
  }
  catch (err) {
    console.error(err)
    app.exit(1)
  }
}

void run()
