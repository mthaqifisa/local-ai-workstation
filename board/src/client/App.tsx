import { useSync } from '@tldraw/sync'
import { useEffect, useState } from 'react'
import { Tldraw, type Editor } from 'tldraw'
import { getAssetUrlsByImport } from '@tldraw/assets/imports.vite'
import { AiBar } from './AiBar'
import { inlineAssets, localBookmark } from './assets'
import { lawFetch, pageBase } from './base'

// Fonts, icons and translations are bundled and served by law-board: the editor never loads them from a CDN.
const assetUrls = getAssetUrlsByImport()

/** The board id is the last path segment: /b/<id>. */
export function boardIdFromPath(pathname: string): string | null {
  const match = /\/b\/([a-z0-9][a-z0-9-]{0,63})\/?$/.exec(pathname)
  return match?.[1] ?? null
}

interface PageConfig {
  licenseKey?: string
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
    setEditor(mounted)
  }
  return (
    <div style={{ position: 'fixed', inset: 0 }}>
      <Tldraw store={store} licenseKey={licenseKey} assetUrls={assetUrls} onMount={onMount} />
      {editor && <AiBar editor={editor} boardId={boardId} />}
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
  return <Board boardId={boardId} licenseKey={config.licenseKey} />
}
