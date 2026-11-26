import type { IpcMainInvokeEvent, Rectangle } from 'electron'
import type { AppearanceExpression, AppearanceMedia, AppearanceMode, AppearanceObservation, AppearanceVariants, AppearanceWindowState, ExternalFollowStatus, PictureFollowScope } from '../../src/types/appearance-window'
import { randomUUID } from 'node:crypto'
import { readFileSync, renameSync, statSync, writeFileSync } from 'node:fs'
import { basename, dirname, extname, isAbsolute, join } from 'node:path'
import process from 'node:process'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { app, BrowserWindow, dialog, ipcMain, net, protocol, screen } from 'electron'
import type { PresentationEvidence } from './appearance-presentation'
import { AppearanceFollow } from './appearance-follow'
import { AppearancePresentation } from './appearance-presentation'
import { AppearanceSelection, appearancePacks, appearanceSize, appearanceStyle, defaultAppearanceSize, defaultAppearanceStyle, fitAppearanceBounds, isAppearanceExpression } from './appearance-settings'
import { readPortsFromDisk } from './backend'
import { getMainWindow } from './window'

const imageExtensions = ['png', 'webp', 'jpg', 'jpeg', 'gif', 'avif']
const videoExtensions = ['mp4', 'webm']
const isCardId = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{32}$/.test(value)
const mediaIdPattern = /^[\da-f-]{36}$/
const configPath = () => join(app.getPath('userData'), 'appearance-window.json')
const bundleDir = dirname(fileURLToPath(import.meta.url))
// Node fetch bypasses Electron's session.webRequest desktop log tagging.
const desktopAppearanceHeaders = { 'X-Miya-Client': 'desktop', 'X-Miya-Desktop-Evidence': 'appearance-v1' }

type LocalMedia = AppearanceMedia & { path: string }
type Config = Pick<AppearanceWindowState, 'mode' | 'alwaysOnTop' | 'selectedId' | 'style' | 'followMiya' | 'followPictures' | 'followExternal' | 'managedByMiya'> & { media: LocalMedia[], packs: Record<string, AppearanceVariants>, bounds?: Rectangle, visible: boolean }

type AuthorizedMedia = AppearanceMedia & { png: Uint8Array<ArrayBuffer>, authorizedId: string }
const selection = new AppearanceSelection<LocalMedia | AuthorizedMedia>()
const follow = new AppearanceFollow(randomUUID)
const followHosts = new WeakSet<BrowserWindow>()
const currentVariants = () => config.selectedId ? config.packs[config.selectedId] ?? {} : {}
const variantId = () => expression ? currentVariants()[expression] : undefined
let followedPicture: (Omit<AuthorizedMedia, 'authorizedId'> & { managed?: true }) | undefined
let pictureTicket: { id: string, expires: number } | undefined
let pictureEpoch = 0
let externalSource: string | null = null
let externalLastSource: string | null = null
let externalUsesOwnerIdentity = false
let externalLease = randomUUID()
let creativeLease = randomUUID()
let pendingManagedPicture: string | undefined
let pollingExternal = false
let acknowledgedExternalLease: string | null = null
const isExternalSource = (source: unknown): source is string => typeof source === 'string' && /^[a-z][a-z0-9_]{0,47}$/.test(source)
const activeMedia = () => (!selection.temporary && followedPicture) || selection.effective(config.media, config.selectedId, variantId())
const publicMedia = ({ id, name, kind }: AppearanceMedia): AppearanceMedia => ({ id, name, kind })

let config: Config
let expression: AppearanceExpression | null = null
let preview: BrowserWindow | null = null
let desiredVisible = false
let loaded = false
let choosingMedia = false
let temporaryIntent = 0
let redeeming = false
let shuttingDown = false
const startupRetryDelays = [350, 1000, 2500]

function desktopApi(path: string, area = 'appearance') {
  const ports = readPortsFromDisk()
  const port = ports?.web_api || ports?.management_api || 9800
  if (!Number.isInteger(port) || port < 1 || port > 65535)
    throw new Error('本机 API 端口不可用。')
  return `http://127.0.0.1:${port}/api/desktop/${area}${path}`
}

async function publishEvidence(evidence: PresentationEvidence) {
  try {
    const response = await fetch(desktopApi('/evidence'), {
      method: 'POST',
      headers: { ...desktopAppearanceHeaders, 'Content-Type': 'application/json' },
      body: JSON.stringify(evidence),
      redirect: 'error',
      signal: AbortSignal.timeout(2500),
    })
    if (!response.ok)
      console.warn('[Appearance Window] Evidence was not recorded:', response.status)
    await response.body?.cancel()
  }
  catch {
    // Local preview remains usable if the daemon is unavailable. Do not replay stale evidence.
    console.warn('[Appearance Window] Evidence endpoint unavailable.')
  }
}

const presentation = new AppearancePresentation(randomUUID, async (evidence) => {
  if (evidence.presentation_id === presentation.id)
    notify()
  await publishEvidence(evidence)
})

function syncPresentation() {
  const media = activeMedia()
  if (desiredVisible)
    presentation.select(media, media && 'authorizedId' in media && typeof media.authorizedId === 'string' ? media.authorizedId : undefined)
}

function mediaKind(path: string): AppearanceMedia['kind'] | undefined {
  const extension = extname(path).slice(1).toLowerCase()
  if (imageExtensions.includes(extension))
    return 'image'
  if (videoExtensions.includes(extension))
    return 'video'
}

function loadConfig(): Config {
  const defaults: Config = { mode: 'transparent', alwaysOnTop: true, selectedId: null, media: [], packs: {}, style: defaultAppearanceStyle, followMiya: false, followPictures: false, followExternal: false, managedByMiya: false, visible: false }
  try {
    const stored: Partial<Config> = JSON.parse(readFileSync(configPath(), 'utf8'))
    const media = Array.isArray(stored.media)
      ? stored.media.filter((item) => {
          return item && typeof item.path === 'string' && isAbsolute(item.path)
            && typeof item.name === 'string' && mediaIdPattern.test(item.id)
            && mediaKind(item.path) === item.kind
        })
      : []
    const bounds = stored.bounds
    return {
      mode: stored.mode === 'framed' ? 'framed' : defaults.mode,
      visible: stored.visible === true,
      followMiya: stored.followMiya === true,
      followPictures: stored.followPictures === true,
      followExternal: stored.followExternal === true,
      managedByMiya: stored.managedByMiya === true,
      alwaysOnTop: typeof stored.alwaysOnTop === 'boolean' ? stored.alwaysOnTop : defaults.alwaysOnTop,
      selectedId: media.find(item => item.id === stored.selectedId)?.id ?? media[0]?.id ?? null,
      media,
      packs: appearancePacks(stored.packs, media),
      style: appearanceStyle(stored.style),
      bounds: bounds && Number.isInteger(bounds.x) && Number.isInteger(bounds.y)
        ? { ...appearanceSize(bounds), x: bounds.x, y: bounds.y }
        : undefined,
    }
  }
  catch {
    return defaults
  }
}

function state(forPreview = false): AppearanceWindowState {
  const activeId = activeMedia()?.id ?? null
  return {
    mode: forPreview && followedPicture?.managed && !selection.temporary ? 'framed' : config.mode,
    alwaysOnTop: config.alwaysOnTop,
    selectedId: config.selectedId,
    media: config.media.map(publicMedia),
    activeId,
    variants: currentVariants(),
    expression,
    expressionFallback: Boolean(!selection.temporary && expression && activeId === config.selectedId),
    temporary: selection.temporary ? publicMedia(selection.temporary) : null,
    size: appearanceSize(preview?.getBounds() ?? config.bounds),
    style: config.style,
    visible: desiredVisible,
    followMiya: config.followMiya,
    followPictures: config.followPictures,
    followExternal: config.followExternal,
    managedByMiya: config.managedByMiya,
    followedPicture: followedPicture && !selection.temporary ? publicMedia(followedPicture) : null,
    externalSource: selection.temporary || followedPicture ? null : externalSource,
    externalLastSource,
    externalUsesOwnerIdentity,
    externalFollowStatus: externalFollowBlocker(appearancePollKeys())
      ?? (acknowledgedExternalLease === externalLease ? 'ready' : 'connecting'),
    frameStatus: desiredVisible ? presentation.frameStatus : null,
    presentationId: forPreview && loaded && desiredVisible ? presentation.id : null,
  }
}

function notify() {
  const main = getMainWindow()
  if (main && !main.isDestroyed())
    main.webContents.send('appearance-window:changed', state())
  if (preview && !preview.isDestroyed())
    preview.webContents.send('appearance-window:changed', state(true))
}

async function refreshExternalStatus() {
  try {
    const response = await fetch(desktopApi('/external/status'), {
      method: 'GET', redirect: 'error', signal: AbortSignal.timeout(2500),
      headers: desktopAppearanceHeaders,
    })
    if (!response.ok)
      return
    const payload = await response.json() as { identity_policy?: unknown, last_source?: unknown }
    const usesOwnerIdentity = payload.identity_policy === 'primary_owner'
    const lastSource = isExternalSource(payload.last_source) ? payload.last_source : null
    if (usesOwnerIdentity === externalUsesOwnerIdentity && lastSource === externalLastSource)
      return
    externalUsesOwnerIdentity = usesOwnerIdentity
    externalLastSource = lastSource
    notify()
  }
  catch { /* The diagnostics endpoint is optional while the backend is starting. */ }
}

function save(next: Config) {
  const target = configPath()
  const pending = `${target}.tmp`
  writeFileSync(pending, JSON.stringify(next, null, 2), 'utf8')
  renameSync(pending, target)
  if (config.packs !== next.packs || config.selectedId !== next.selectedId
    || config.followMiya !== next.followMiya || config.followExternal !== next.followExternal
    || config.managedByMiya !== next.managedByMiya) {
    if (invalidateExternal())
      expression = null
    creativeLease = randomUUID()
    invalidatePicture()
  }
  if (config.followPictures !== next.followPictures && !followedPicture?.managed)
    invalidatePicture()
  if (config.packs !== next.packs || config.selectedId !== next.selectedId) {
    const followed = follow.endContext()
    if (followed || config.selectedId !== next.selectedId)
      expression = null
    selection.retryVariant()
  }
  config = next
  syncPresentation()
}

function startBounds(): Rectangle {
  const saved = config.bounds
  const display = saved ? screen.getDisplayMatching(saved) : screen.getPrimaryDisplay()
  return fitAppearanceBounds(display.workArea, saved)
}

function updateLayout(patch: Partial<AppearanceWindowState['size']> = {}, center = false, reset = false) {
  const current = preview?.getBounds() ?? startBounds()
  const { workArea } = screen.getDisplayMatching(current)
  const size = reset ? defaultAppearanceSize : appearanceSize(patch, current)
  const bounds = fitAppearanceBounds(workArea, { ...current, ...size }, center)
  save({ ...config, bounds, style: reset ? defaultAppearanceStyle : config.style })
  preview?.setBounds(bounds)
  notify()
}

function previewUrl(): string {
  const page = 'src/appearance-app/index.html'
  const devServer = process.env.VITE_DEV_SERVER_URL
  return devServer ? new URL(`/${page}`, devServer).href : pathToFileURL(join(bundleDir, '..', 'dist', page)).href
}

function canFollowPreview() {
  return desiredVisible && loaded && preview?.isVisible() && !preview.isMinimized()
}

function canFollow(main: BrowserWindow) {
  return config.followMiya && canFollowPreview() && !selection.temporary && !choosingMedia && !redeeming
    && !main.isDestroyed() && main.isVisible() && !main.isMinimized()
}

function externalExpressionKeys(): AppearanceExpression[] {
  const variants = currentVariants()
  return Object.keys(variants).filter(isAppearanceExpression).filter((key) => {
    const media = config.media.find(item => item.id === variants[key])
    try {
      return !!media && statSync(media.path, { throwIfNoEntry: false })?.isFile() === true
    }
    catch { return false }
  })
}

function appearancePollKeys() {
  return config.managedByMiya || (config.followExternal && config.followMiya) ? externalExpressionKeys() : []
}

function externalFollowBlocker(keys: AppearanceExpression[]): ExternalFollowStatus | null {
  if (config.managedByMiya) {
    return selection.temporary || choosingMedia || redeeming ? 'manual_display' : null
  }
  if (!config.followExternal)
    return 'off'
  if (!config.followMiya)
    return 'follow_disabled'
  if (selection.temporary || followedPicture || choosingMedia || redeeming)
    return 'manual_display'
  if (!canFollowPreview())
    return 'window_unavailable'
  return keys.length ? null : 'no_expressions'
}

function acknowledgeExternalLease(lease: string | null) {
  if (acknowledgedExternalLease === lease)
    return
  acknowledgedExternalLease = lease
  notify()
}

function availableFollowExpressions(main: BrowserWindow): AppearanceExpression[] {
  if (!canFollow(main))
    return []
  return Object.keys(currentVariants()).filter(isAppearanceExpression)
}

function invalidateExternal() {
  externalLease = randomUUID()
  const hadExternal = externalSource !== null
  externalSource = null
  return hadExternal
}

async function pollExternal() {
  if (pollingExternal)
    return
  const keys = appearancePollKeys()
  if (externalFollowBlocker(keys)) {
    acknowledgeExternalLease(null)
    return
  }
  const lease = externalLease
  const creative = creativeLease
  pollingExternal = true
  try {
    const response = await fetch(desktopApi('/external/poll'), {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(2500),
      headers: { ...desktopAppearanceHeaders, 'Content-Type': 'application/json' },
      body: JSON.stringify({ lease, expressions: keys, managed: config.managedByMiya, visible: Boolean(canFollowPreview()),
        allow_external: config.followExternal, creative_lease: config.managedByMiya ? creative : undefined }),
    })
    if (!response.ok) {
      await response.body?.cancel()
      if (lease === externalLease)
        acknowledgeExternalLease(null)
      return
    }
    const { next } = await response.json() as { next?: { platform?: unknown, expression?: unknown, action?: unknown, picture?: unknown } }
    const currentKeys = appearancePollKeys()
    if (lease !== externalLease || externalFollowBlocker(currentKeys))
      return
    acknowledgeExternalLease(lease)
    if (!next || !isExternalSource(next.platform) || (next.platform !== 'desktop' && !config.followExternal))
      return
    if (typeof next.picture === 'string' && isCardId(next.picture)) {
      // The response contains a short-lived ID, never a path or URL.
      if (pendingManagedPicture !== next.picture) {
        const id = pendingManagedPicture = next.picture
        void showManagedPicture(id, next.platform, creative).catch(() => {}).finally(() => {
          if (pendingManagedPicture === id)
            pendingManagedPicture = undefined
        })
      }
      return
    }
    const choice = next.expression
    if (choice !== undefined && choice !== 'base' && (!isAppearanceExpression(choice) || !currentKeys.includes(choice)))
      return
    if (next.action !== undefined && (!config.managedByMiya || !applyWindowChoice(next.action)))
      return
    if (choice !== undefined && desiredVisible) {
      if (config.managedByMiya)
        clearPicture()
      externalSource = next.platform
      expression = choice === 'base' ? null : choice
      follow.invalidate()
      follow.markSwitch()
      selection.retryVariant()
      syncPresentation()
      notify()
    }
  }
  catch {
    if (lease === externalLease)
      acknowledgeExternalLease(null)
  }
  finally { pollingExternal = false }
}

async function showManagedPicture(id: string, platform: string, lease: string) {
  const allowed = () => lease === creativeLease && config.managedByMiya
    && (platform === 'desktop' || config.followExternal) && !externalFollowBlocker([])
  if (!allowed())
    return
  const response = await fetch(desktopApi(`/external/pictures/${id}`), {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(8000),
    headers: { ...desktopAppearanceHeaders, 'X-Miya-Creative-Lease': lease },
  })
  const length = Number(response.headers.get('content-length'))
  if (!response.ok || response.headers.get('content-type') !== 'image/png' || length <= 0 || length > 8 * 1024 * 1024) {
    await response.body?.cancel()
    return
  }
  const png = new Uint8Array(await response.arrayBuffer())
  if (png.length !== length || !allowed())
    return
  invalidateExternal()
  expression = null
  followedPicture = { id: randomUUID(), name: '弥娅画下的此刻', kind: 'image', png, managed: true }
  setVisible(true, 'managed')
  if (preview?.isMinimized())
    preview.restore()
  syncPresentation()
  notify()
}

function applyWindowChoice(action: unknown): boolean {
  switch (action) {
    case 'show':
    case 'hide':
      setVisible(action === 'show', 'managed')
      if (action === 'show' && preview?.isMinimized())
        preview.restore()
      break
    case 'transparent':
    case 'framed':
      save({ ...config, mode: action })
      break
    case 'compact':
      updateLayout({ width: 280, height: 360 })
      break
    case 'regular':
      updateLayout(defaultAppearanceSize)
      break
    case 'large':
      updateLayout({ width: 540, height: 680 })
      break
    case 'center':
      updateLayout({}, true)
      break
    case 'pin':
    case 'unpin': {
      const enabled = action === 'pin'
      save({ ...config, alwaysOnTop: enabled })
      preview?.setAlwaysOnTop(enabled)
      break
    }
    default: return false
  }
  notify()
  return true
}

function takeBackManagement() {
  if (config.managedByMiya)
    save({ ...config, managedByMiya: false })
}

function watchHost(main: BrowserWindow) {
  if (followHosts.has(main))
    return
  followHosts.add(main)
  const clearDesktopFollow = () => clearFollowContext(false)
  main.on('hide', clearDesktopFollow)
  main.on('minimize', clearDesktopFollow)
  main.on('closed', clearDesktopFollow)
  main.webContents.on('render-process-gone', clearDesktopFollow)
  main.webContents.on('did-start-navigation', (details) => {
    if (details.isMainFrame && !details.isSameDocument)
      clearDesktopFollow()
  })
}

function invalidatePicture() {
  pictureEpoch++
  pictureTicket = undefined
  const hadPicture = Boolean(followedPicture)
  followedPicture = undefined
  return hadPicture
}

function clearPicture() {
  if (invalidatePicture()) {
    syncPresentation()
    notify()
  }
}

function clearFollowContext(includeExternal = true) {
  if (includeExternal)
    creativeLease = randomUUID()
  const hadPicture = (includeExternal || !followedPicture?.managed) && invalidatePicture()
  // A desktop reply from a previous chat view may still be awaiting its display receipt.
  if (!includeExternal && config.managedByMiya)
    externalLease = randomUUID()
  const hadExternal = includeExternal && invalidateExternal()
  const hadExpression = follow.endContext() && externalSource === null
  if (hadExpression || hadExternal)
    expression = null
  if (hadExpression || hadPicture || hadExternal) {
    selection.retryVariant()
    syncPresentation()
    notify()
  }
}

// The persisted flag represents the user's choice, not whether a renderer
// happens to be alive. A transient display or a failed load must not change it.
function rememberVisibility(visible: boolean, bounds = config.bounds) {
  if (visible === config.visible && bounds === config.bounds)
    return
  try {
    save({ ...config, visible, bounds })
  }
  catch (err) {
    console.warn('[Appearance Window] Could not save window preferences:', err)
  }
}

function setVisible(visible: boolean, reason: 'user' | 'restore' | 'temporary' | 'managed' = 'user') {
  if (reason === 'user')
    takeBackManagement()
  if (reason === 'user' || reason === 'managed')
    rememberVisibility(visible)
  if (!visible) {
    temporaryIntent++
    clearFollowContext()
  }
  if (visible === desiredVisible)
    return
  desiredVisible = visible

  if (!visible) {
    presentation.finish('closed')
    preview?.close()
  }
  else if (!preview) {
    loaded = false
    const win = new BrowserWindow({
      ...startBounds(),
      title: '弥娅 · 形象展示',
      frame: false,
      transparent: true,
      backgroundColor: '#00000000',
      thickFrame: false,
      roundedCorners: false,
      resizable: false,
      hasShadow: false,
      skipTaskbar: true,
      alwaysOnTop: config.alwaysOnTop,
      show: false,
      webPreferences: {
        preload: join(bundleDir, 'preload.cjs'),
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    })
    preview = win
    syncPresentation()
    win.webContents.setAudioMuted(true)
    win.webContents.on('before-input-event', (event, input) => {
      if (input.type === 'keyDown' && input.key === 'Escape') {
        event.preventDefault()
        setVisible(false)
      }
    })
    win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
    win.webContents.on('will-navigate', event => event.preventDefault())
    let saveBoundsTimer: ReturnType<typeof setTimeout> | undefined
    let retryTimer: ReturnType<typeof setTimeout> | undefined
    const rememberBounds = () => {
      if (loaded && !win.isDestroyed())
        rememberVisibility(config.visible, win.getBounds())
    }
    win.on('move', () => {
      clearTimeout(saveBoundsTimer)
      saveBoundsTimer = setTimeout(rememberBounds, 200)
    })
    win.on('hide', () => clearFollowContext())
    win.on('minimize', () => clearFollowContext())
    win.on('close', () => {
      // Native close (including Alt+F4) is a user action unless the app is quitting.
      if (!shuttingDown) {
        if (desiredVisible)
          takeBackManagement()
        rememberVisibility(false, loaded ? win.getBounds() : undefined)
      }
      else {
        rememberBounds()
      }
    })
    win.on('closed', () => {
      clearTimeout(retryTimer)
      clearTimeout(saveBoundsTimer)
      temporaryIntent++
      desiredVisible = false
      loaded = false
      presentation.finish('closed')
      preview = null
      clearFollowContext()
      selection.clear()
      expression = null
      selection.retryVariant()
      notify()
    })
    const interrupt = () => {
      presentation.finish('interrupted')
      // A renderer failure is not a click on ×; bypass the native close handler.
      win.destroy()
    }
    win.webContents.on('render-process-gone', () => {
      if (preview === win && !win.isDestroyed())
        interrupt()
    })
    async function load(attempt = 0) {
      if (preview !== win || win.isDestroyed() || !desiredVisible || shuttingDown)
        return
      try {
        await win.loadURL(previewUrl())
      }
      catch (err) {
        if (preview !== win || win.isDestroyed() || !desiredVisible || shuttingDown)
          return
        const delay = startupRetryDelays[attempt]
        if (reason === 'restore' && delay !== undefined) {
          retryTimer = setTimeout(() => void load(attempt + 1), delay)
          return
        }
        console.warn('[Appearance Window] Could not load preview:', err)
        interrupt()
        return
      }
      if (preview !== win || win.isDestroyed() || !desiredVisible || shuttingDown)
        return
      loaded = true
      win.showInactive()
      notify()
    }
    void load()
  }
  notify()
}

export function toggleAppearanceWindow() {
  setVisible(!desiredVisible)
}

function showTemporary(media: LocalMedia) {
  // A deliberately selected item owns this open window until return/replace/close.
  // A new opaque ID also ensures a fresh attempt when the same file is picked again.
  temporaryIntent++
  showInTemporarySlot({ ...media, id: randomUUID() })
}

function showInTemporarySlot(media: LocalMedia | AuthorizedMedia) {
  clearFollowContext()
  // Keep the intentional handoff above every automatic frame.
  selection.temporary = media
  setVisible(true, 'temporary')
  syncPresentation()
  notify()
}

async function showAuthorized(grantId: string) {
  if (typeof grantId !== 'string' || !mediaIdPattern.test(grantId) || redeeming)
    throw new Error('展示授权无效，或已有展示正在交接。')
  redeeming = true
  clearFollowContext()
  const intent = ++temporaryIntent
  const authorizedId = randomUUID()
  const mediaId = randomUUID()
  const receipt = (status: PresentationEvidence['status']) => publishEvidence({
    presentation_id: authorizedId, media_id: mediaId, media_kind: 'image', conversation_scoped: true, status,
  })
  try {
    const response = await fetch(desktopApi('/chat/redeem'), {
      method: 'POST',
      headers: { ...desktopAppearanceHeaders, 'Content-Type': 'application/json' },
      body: JSON.stringify({ grant_id: grantId, presentation_id: authorizedId, media_id: mediaId }),
      redirect: 'error',
      signal: AbortSignal.timeout(8000),
    })
    if (!response.ok) {
      await response.body?.cancel()
      throw new Error('展示授权已过期或无法使用。')
    }
    const length = Number(response.headers.get('content-length'))
    if (response.headers.get('content-type') !== 'image/png' || length <= 0 || length > 8 * 1024 * 1024) {
      await response.body?.cancel()
      await receipt('load_failed')
      throw new Error('展示素材不可用。')
    }
    let png: Uint8Array<ArrayBuffer>
    try {
      png = new Uint8Array(await response.arrayBuffer())
    }
    catch (error) {
      await receipt('interrupted_before_presentation')
      throw error
    }
    if (intent !== temporaryIntent) {
      await receipt('interrupted_before_presentation')
      throw new Error('本次展示已被取消或替换。')
    }
    showInTemporarySlot({ id: mediaId, name: '对话里生成的图片', kind: 'image', authorizedId, png })
  }
  finally {
    redeeming = false
  }
}

async function pickMedia(parent: BrowserWindow, temporary = false) {
  if (choosingMedia)
    return
  choosingMedia = true
  clearFollowContext()
  follow.invalidate()
  try {
    const picked = await dialog.showOpenDialog(parent, {
      title: temporary ? '选择本次展示的图片或视频' : '选择弥娅的常驻图片或视频',
      properties: ['openFile'],
      filters: [{ name: '图片和视频', extensions: [...imageExtensions, ...videoExtensions] }],
    })
    if (parent.isDestroyed() || picked.canceled || !picked.filePaths.length)
      return
    const path = picked.filePaths[0]!
    const kind = mediaKind(path)
    if (!kind || !statSync(path, { throwIfNoEntry: false })?.isFile()) {
      throw new Error('请选择可用的图片或视频文件。')
    }
    const existing = config.media.find(item => item.path === path)
    const media = existing ?? { id: randomUUID(), name: basename(path), path, kind }
    if (temporary) {
      showTemporary(media)
      return
    }
    save({ ...config, selectedId: config.selectedId ?? media.id, media: existing ? config.media : [...config.media, media] })
    notify()
  }
  finally {
    choosingMedia = false
  }
}

export function registerAppearanceWindow(isTrustedMainUrl: (url: string) => boolean) {
  config = loadConfig()
  app.on('before-quit', () => {
    shuttingDown = true
  })
  setInterval(() => void pollExternal(), 2000).unref()
  void refreshExternalStatus()
  setInterval(() => void refreshExternalStatus(), 10_000).unref()

  // Only the effective, explicitly picked file is published. URL paths are never used as file paths.
  protocol.handle('miya-appearance', (request) => {
    const media = activeMedia()
    if (!media || request.url !== `miya-appearance://media/${media.id}`) {
      return new Response(null, { status: 404 })
    }
    if ('png' in media)
      return new Response(media.png, { headers: { 'Content-Type': 'image/png', 'Cache-Control': 'no-store' } })
    return net.fetch(pathToFileURL(media.path).href, { headers: request.headers })
      .catch(() => new Response(null, { status: 404 }))
  })

  function origin(event: IpcMainInvokeEvent) {
    const frame = event.senderFrame
    if (!frame || frame.parent)
      throw new Error('不支持从此页面控制形象展示。')
    const main = getMainWindow()
    if (main && event.sender === main.webContents && isTrustedMainUrl(frame.url))
      return main
    if (preview && event.sender === preview.webContents && frame.url === previewUrl())
      return preview
    throw new Error('不支持从此页面控制形象展示。')
  }

  ipcMain.handle('appearance-window:getState', event => state(origin(event) === preview))
  ipcMain.handle('appearance-window:reportPresentation', (event, id: string, observation: AppearanceObservation) => {
    const win = origin(event)
    if (win !== preview || !desiredVisible || !loaded || typeof id !== 'string')
      return
    const active = activeMedia()
    const observed = presentation.observe(id, observation, win.isVisible() && !win.isMinimized())
    if (observed && observation === 'load_failed' && active) {
      if (followedPicture?.id === active.id)
        clearPicture()
      else if (selection.failVariant(active.id, variantId())) {
        syncPresentation()
        notify()
      }
    }
    else if (observed && followedPicture?.id === active?.id) {
      notify()
    }
  })
  ipcMain.handle('appearance-window:setVisible', (event, value: boolean) => {
    origin(event)
    if (typeof value === 'boolean')
      setVisible(value)
  })
  ipcMain.handle('appearance-window:setMode', (event, mode: AppearanceMode) => {
    origin(event)
    takeBackManagement()
    if (mode !== 'transparent' && mode !== 'framed')
      return
    save({ ...config, mode })
    notify()
  })
  ipcMain.handle('appearance-window:setAlwaysOnTop', (event, enabled: boolean) => {
    origin(event)
    takeBackManagement()
    if (typeof enabled !== 'boolean')
      return
    save({ ...config, alwaysOnTop: enabled })
    preview?.setAlwaysOnTop(enabled)
    notify()
  })
  ipcMain.handle('appearance-window:setStyle', (event, patch: unknown) => {
    origin(event)
    takeBackManagement()
    save({ ...config, style: appearanceStyle(patch, config.style) })
    notify()
  })
  ipcMain.handle('appearance-window:setSize', (event, patch: Partial<AppearanceWindowState['size']>) => {
    origin(event)
    takeBackManagement()
    if (patch && typeof patch === 'object')
      updateLayout(patch)
  })
  ipcMain.handle('appearance-window:resetLayout', (event) => {
    origin(event)
    takeBackManagement()
    updateLayout({}, true, true)
  })
  ipcMain.handle('appearance-window:centerWindow', (event) => {
    origin(event)
    takeBackManagement()
    updateLayout({}, true)
  })
  ipcMain.handle('appearance-window:showTemporary', (event, id?: string) => {
    const parent = origin(event)
    if (id === undefined)
      return pickMedia(parent, true)
    const media = config.media.find(item => item.id === id)
    if (!media)
      throw new Error('该形象素材已不存在。')
    showTemporary(media)
  })
  ipcMain.handle('appearance-window:showAuthorized', (event, grantId: string) => {
    if (origin(event) === preview)
      throw new Error('请从原对话确认展示。')
    return showAuthorized(grantId)
  })
  ipcMain.handle('appearance-window:clearTemporary', (event) => {
    origin(event)
    temporaryIntent++
    follow.invalidate()
    selection.clear()
    syncPresentation()
    notify()
  })
  ipcMain.handle('appearance-window:addMedia', event => pickMedia(origin(event)))
  ipcMain.handle('appearance-window:selectMedia', (event, id: string) => {
    origin(event)
    if (!config.media.some(item => item.id === id))
      return
    save({ ...config, followMiya: false, managedByMiya: false, selectedId: id })
    follow.endContext()
    expression = null
    selection.retryVariant()
    syncPresentation()
    notify()
  })
  ipcMain.handle('appearance-window:setVariant', (event, baseId: unknown, key: unknown, id: unknown) => {
    origin(event)
    if (typeof baseId !== 'string' || baseId !== config.selectedId || !isAppearanceExpression(key))
      throw new Error('请为当前的主立绘设置有效的表情。')
    if (!config.media.some(item => item.id === baseId && item.kind === 'image')
      || (id !== null && (id === baseId || !config.media.some(item => item.id === id && item.kind === 'image'))))
      throw new Error('表情须绑定到另一张图片。')
    const packs = appearancePacks({ ...config.packs, [baseId]: { ...currentVariants(), [key]: id } }, config.media)
    save({ ...config, packs })
    notify()
  })
  ipcMain.handle('appearance-window:previewExpression', (event, key: unknown) => {
    origin(event)
    if ((key !== null && !isAppearanceExpression(key)) || selection.temporary
      || !config.media.some(item => item.id === config.selectedId && item.kind === 'image'))
      return
    if (config.followMiya || config.managedByMiya)
      save({ ...config, followMiya: false, managedByMiya: false })
    follow.endContext()
    expression = key
    selection.retryVariant()
    syncPresentation()
    notify()
  })
  ipcMain.handle('appearance-window:setFollowMiya', (event, enabled: unknown) => {
    origin(event)
    if (typeof enabled !== 'boolean' || config.followMiya === enabled)
      return
    save({ ...config, followMiya: enabled })
    // Turning follow off keeps the current expression pinned in this window.
    follow.endContext()
    notify()
  })
  ipcMain.handle('appearance-window:prepareFollow', (event) => {
    const main = origin(event)
    if (main === preview)
      return null
    watchHost(main)
    return follow.prepare(availableFollowExpressions(main))
  })
  ipcMain.handle('appearance-window:setFollowPictures', (event, enabled: unknown) => {
    origin(event)
    if (typeof enabled === 'boolean' && config.followPictures !== enabled) {
      save({ ...config, followPictures: enabled })
      notify()
    }
  })
  ipcMain.handle('appearance-window:setManagedByMiya', (event, enabled: unknown) => {
    origin(event)
    if (typeof enabled === 'boolean' && config.managedByMiya !== enabled) {
      save({ ...config, managedByMiya: enabled })
      notify()
      if (enabled)
        void pollExternal()
    }
  })
  ipcMain.handle('appearance-window:setFollowExternal', (event, enabled: unknown) => {
    origin(event)
    if (typeof enabled === 'boolean' && config.followExternal !== enabled) {
      save({ ...config, followExternal: enabled })
      notify()
    }
  })
  ipcMain.handle('appearance-window:preparePictureFollow', (event) => {
    const main = origin(event)
    if (main === preview || config.managedByMiya || !canFollow(main) || !config.followPictures)
      return null
    watchHost(main)
    if (!pictureTicket || performance.now() >= pictureTicket.expires) {
      pictureEpoch++
      pictureTicket = { id: randomUUID(), expires: performance.now() + 25 * 60_000 }
    }
    return pictureTicket.id
  })
  ipcMain.handle('appearance-window:cancelPictureFollow', (event) => {
    origin(event)
    if (!followedPicture?.managed)
      clearPicture()
  })
  ipcMain.handle('appearance-window:applyPictureFollow', async (event, ticket: unknown, scope: PictureFollowScope) => {
    const main = origin(event)
    const allowed = () => main !== preview && !config.managedByMiya && canFollow(main) && config.followPictures
    if (!allowed() || !pictureTicket || ticket !== pictureTicket.id || performance.now() >= pictureTicket.expires
      || !scope || !isCardId(scope.id) || !isCardId(scope.replyId)
      || typeof scope.sessionId !== 'string' || !/^[a-zA-Z0-9_-]{1,128}$/.test(scope.sessionId)
      || typeof scope.userId !== 'string' || !scope.userId || scope.userId.length > 128)
      return
    pictureTicket = undefined
    const attempt = ++pictureEpoch
    const response = await fetch(desktopApi(`/offers/${scope.id}/follow-image`, 'creative'), {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(8000),
      headers: { ...desktopAppearanceHeaders, 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: scope.sessionId, reply_id: scope.replyId, user_id: scope.userId }),
    })
    const length = Number(response.headers.get('content-length'))
    if (!response.ok || response.headers.get('content-type') !== 'image/png' || length <= 0 || length > 8 * 1024 * 1024) {
      await response.body?.cancel()
      return
    }
    const png = new Uint8Array(await response.arrayBuffer())
    if (png.length !== length || attempt !== pictureEpoch || !allowed())
      return
    if (invalidateExternal())
      expression = null
    followedPicture = { id: randomUUID(), name: '弥娅画下的此刻', kind: 'image', png }
    syncPresentation()
    notify()
  })
  ipcMain.handle('appearance-window:applyFollow', (event, ticket: unknown, choice: unknown) => {
    const main = origin(event)
    if (main === preview)
      return
    const accepted = follow.take(ticket, choice, availableFollowExpressions(main))
    if (accepted === null)
      return
    const next = accepted === 'base' ? null : accepted
    const hadExternal = invalidateExternal()
    if (expression === next && !hadExternal)
      return
    expression = next
    follow.markSwitch()
    syncPresentation()
    notify()
  })
  ipcMain.handle('appearance-window:endFollowContext', (event) => {
    if (origin(event) !== preview)
      clearFollowContext(false)
  })
  ipcMain.handle('appearance-window:removeMedia', (event, id: string) => {
    origin(event)
    const media = config.media.filter(item => item.id !== id)
    const selectedId = config.selectedId === id ? media[0]?.id ?? null : config.selectedId
    save({ ...config, selectedId, media, packs: appearancePacks(config.packs, media) })
    notify()
  })
  // Install the media protocol and preload handlers before loading a restored window.
  if (config.visible)
    setVisible(true, 'restore')
}
