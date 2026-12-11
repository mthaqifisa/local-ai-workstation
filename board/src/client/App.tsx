import { useSync } from '@tldraw/sync'
import { useEffect, useState } from 'react'
import { Tldraw, type Editor } from 'tldraw'
import { getAssetUrlsByImport } from '@tldraw/assets/imports.vite'
import { AiBar } from './AiBar'
import { exportBoard, type BoardExport } from './tldrawPort'
import { inlineAssets, localBookmark } from './assets'
import { keyFor, lawFetch, needsLicence, pageBase, trialEnding } from './base'

// Fonts, icons and translations are bundled and served by law-board: the editor never loads them from a CDN.
const assetUrls = getAssetUrlsByImport()

/** The board id is the last path segment: /b/<id>. */
export function boardIdFromPath(pathname: string): string | null {
  const match = /\/b\/([a-z0-9][a-z0-9-]{0,63})\/?$/.exec(pathname)
  return match?.[1] ?? null
}

interface PageConfig {
  licenseKeys?: string[]
}

async function loadConfig(): Promise<PageConfig> {
  try {
    const res = await lawFetch('config')
    return res.ok ? ((await res.json()) as PageConfig) : {}
  } catch {
    return {}
  }
}

function Board({ boardId, licenseKey }: { boardId: string; licenseKey: string | undefined }) {
  const wsBase = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}${pageBase()}`
  const store = useSync({ uri: `${wsBase}/connect/${boardId}`, assets: inlineAssets })
  const [editor, setEditor] = useState<Editor | null>(null)
  const onMount = (mounted: Editor): void => {
    mounted.registerExternalAssetHandler('url', localBookmark)
    ;(window as unknown as { editor: Editor }).editor = mounted // for black-box tests and debugging
    // The Console (same origin, through /draw-board) reads the board for "Start a project" (ADR-0037 §6).
    ;(window as unknown as { lawExport: () => Promise<BoardExport> }).lawExport = () => exportBoard(mounted)
    setEditor(mounted)
  }
  return (
    <div style={{ position: 'fixed', inset: 0 }}>
      <Tldraw store={store} licenseKey={licenseKey} assetUrls={assetUrls} onMount={onMount} />
      {editor && <AiBar editor={editor} boardId={boardId} />}
    </div>
  )
}

interface KeyRequest {
  asked: boolean
  why?: string
  status?: string
}

/** Ask LAW to get a tldraw key for this address (it fills tldraw's form and reads the email, law.draw.keyfetch). */
async function askForKey(reason: 'missing' | 'trial-ending'): Promise<KeyRequest | null> {
  try {
    const res = await lawFetch('licence/request', {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ host: location.hostname, reason }),
    }, { tries: 2, timeoutMs: 15000 })
    return res.ok ? ((await res.json()) as KeyRequest) : null
  } catch {
    return null
  }
}

function requestNote(request: KeyRequest | null): string {
  if (!request) return 'LAW could not be reached to ask tldraw for a key.'
  if (request.asked || request.status === 'waiting') {
    return 'LAW is asking tldraw for a key for this address and will message you on Telegram when it is saved; ' +
      'then reload this page.'
  }
  return `LAW did not ask tldraw for a key: ${request.why ?? 'unknown reason'}.`
}

function LicenceNote({ hasKeys }: { hasKeys: boolean }) {
  const [request, setRequest] = useState<KeyRequest | null | undefined>(undefined)
  useEffect(() => {
    void askForKey('missing').then(setRequest)
  }, [])
  const plain = `http://<this Mac's name>.local:3020${location.pathname.replace(/^.*(\/b\/[^/]+)\/?$/, '$1')}`
  return (
    <div style={{ position: 'fixed', inset: 0, display: 'grid', placeItems: 'center', background: '#f6f6f6',
      font: '15px/1.5 system-ui, sans-serif', color: '#222', zIndex: 1000 }}>
      <div style={{ maxWidth: 520, padding: 24 }}>
        <b>This board needs a tldraw licence key for {location.hostname}.</b>
        <p>tldraw shows its editor on an HTTPS address that is not this computer (a tunnel, a port forward, the
          iPad's HTTPS link) only with a licence key for that address. LAW ships no key.
          {hasKeys && ' Your saved keys are for other addresses; a key works only on the addresses it was issued for.'}</p>
        {request !== undefined && <p><b>{requestNote(request)}</b></p>}
        <p>Either get a free hobby key at tldraw.dev for this address and paste it in the LAW Console under
          Draw → tldraw licence, or open the board over plain HTTP on your network: <code>{plain}</code></p>
      </div>
    </div>
  )
}

export function App() {
  const boardId = boardIdFromPath(location.pathname)
  const [config, setConfig] = useState<PageConfig | null>(null)
  useEffect(() => {
    void loadConfig().then(setConfig)
  }, [])
  if (!boardId) {
    return <p style={{ font: '16px system-ui', padding: 24 }}>Open a board from the LAW Console's Draw tab.</p>
  }
  if (!config) return null
  const keys = config.licenseKeys ?? []
  const licenseKey = keyFor(location.hostname, keys)
  if (needsLicence(location, licenseKey)) return <LicenceNote hasKeys={keys.length > 0} />
  if (licenseKey && location.protocol === 'https:' && trialEnding(licenseKey, new Date())) {
    void askForKey('trial-ending') // LAW decides whether to ask tldraw (at most once a week per address)
  }
  return <Board boardId={boardId} licenseKey={licenseKey} />
}
