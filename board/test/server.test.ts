import { afterEach, describe, expect, it } from 'vitest'
import WebSocket from 'ws'
import { mkdirSync, mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { UnknownBoard, type BoardStore } from '../src/server/law.js'
import { buildServer } from '../src/server/server.js'
import type { TldrFile } from '../src/server/tldr.js'

class MemoryStore implements BoardStore {
  files = new Map<string, TldrFile | null>()
  saves: Array<{ id: string; final: boolean; records: number }> = []
  async load(id: string): Promise<TldrFile | null> {
    if (!this.files.has(id)) throw new UnknownBoard(id)
    return this.files.get(id) ?? null
  }
  async save(id: string, file: TldrFile, final: boolean): Promise<void> {
    this.files.set(id, file)
    this.saves.push({ id, final, records: file.records.length })
  }
}

const closers: Array<() => Promise<unknown>> = []
afterEach(async () => {
  while (closers.length) await closers.pop()!()
})

async function start(store: BoardStore, fetchFn?: typeof fetch) {
  const { app, rooms } = buildServer({ lawApi: 'http://law.test', store, fetchFn })
  await app.listen({ host: '127.0.0.1', port: 0 })
  closers.push(() => app.close())
  const addr = app.server.address()
  const port = typeof addr === 'object' && addr ? addr.port : 0
  return { app, rooms, port }
}

function closeCode(url: string): Promise<number> {
  return new Promise((resolve) => {
    const ws = new WebSocket(url)
    ws.on('close', (code) => resolve(code))
  })
}

describe('law-board server', () => {
  it('reports health', async () => {
    const { port } = await start(new MemoryStore())
    const res = await fetch(`http://127.0.0.1:${port}/healthz`)
    expect(await res.json()).toEqual({ ok: true, rooms: 0 })
  })

  it('refuses bad ids and unknown boards with distinct close codes', async () => {
    const { port } = await start(new MemoryStore())
    expect(await closeCode(`ws://127.0.0.1:${port}/connect/BAD?sessionId=s1`)).toBe(4400)
    expect(await closeCode(`ws://127.0.0.1:${port}/connect/nope?sessionId=s1`)).toBe(4404)
  })

  it('a new board is saved as soon as its room opens', async () => {
    const store = new MemoryStore()
    store.files.set('new-board', null)
    const { port, rooms } = await start(store)
    const ws = new WebSocket(`ws://127.0.0.1:${port}/connect/new-board?sessionId=s1`)
    await new Promise((r) => ws.on('open', r))
    for (let i = 0; i < 50 && store.saves.length === 0; i++) await new Promise((r) => setTimeout(r, 10))
    expect(store.saves[0]).toMatchObject({ id: 'new-board', final: false })
    expect(store.files.get('new-board')?.schema).toBeTruthy()
    expect(rooms.openIds()).toEqual(['new-board'])
    ws.close()
  })

  it('the last client leaving writes a final save and closes the room', async () => {
    const store = new MemoryStore()
    store.files.set('leave', null)
    const { port, rooms } = await start(store)
    const ws = new WebSocket(`ws://127.0.0.1:${port}/connect/leave?sessionId=s1`)
    await new Promise((r) => ws.on('open', r))
    for (let i = 0; i < 50 && store.saves.length === 0; i++) await new Promise((r) => setTimeout(r, 10))
    ws.close()
    for (let i = 0; i < 1500 && rooms.openIds().length > 0; i++) await new Promise((r) => setTimeout(r, 20))
    expect(rooms.openIds()).toEqual([])
  }, 40_000) // tldraw keeps a closed socket's session for a few seconds before removing it

  it('forwards /law/* to the LAW API /draw/* with method, query and body', async () => {
    const seen: Array<{ url: string; method: string; body: string }> = []
    const fakeFetch: typeof fetch = async (input, init) => {
      seen.push({ url: String(input), method: init?.method ?? 'GET', body: init?.body ? new TextDecoder().decode(init.body as Uint8Array) : '' })
      return new Response(JSON.stringify({ ok: 1 }), { status: 201, headers: { 'content-type': 'application/json' } })
    }
    const { port } = await start(new MemoryStore(), fakeFetch)
    const res = await fetch(`http://127.0.0.1:${port}/law/boards/x/turn?voice=1`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: '{"text":"add a box"}',
    })
    expect(res.status).toBe(201)
    expect(await res.json()).toEqual({ ok: 1 })
    expect(seen).toEqual([{ url: 'http://law.test/draw/boards/x/turn?voice=1', method: 'POST', body: '{"text":"add a box"}' }])
  })

  it('answers 502 when the LAW API is down', async () => {
    const down: typeof fetch = async () => {
      throw new TypeError('connect ECONNREFUSED')
    }
    const { port } = await start(new MemoryStore(), down)
    const res = await fetch(`http://127.0.0.1:${port}/law/config`)
    expect(res.status).toBe(502)
  })

  it('draws a turn from outside the page into a closed board, saves it, and undoes it', async () => {
    const store = new MemoryStore()
    store.files.set('plan', null)
    const { port, rooms } = await start(store)
    const base = `http://127.0.0.1:${port}/rooms/plan`
    const post = (path: string, body?: unknown) => fetch(base + path, {
      method: 'POST', headers: body ? { 'content-type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
    })
    const res = await post('/actions', { actions: [
      { op: 'create', ref: 'a', kind: 'box', x: 0, y: 0, w: 100, h: 50, text: 'Cart', color: 'blue' },
    ], seen: {} })
    expect(res.status).toBe(200)
    expect(await res.json()).toMatchObject({ applied: 1, skipped: [] })
    expect(rooms.openIds()).toEqual([]) // no one has it open: the room closed again after a final save
    expect(store.saves.at(-1)?.final).toBe(true)
    const shapes = (await (await fetch(base + '/shapes')).json()) as { shapes: Array<{ text: string }> }
    expect(shapes.shapes.map((s) => s.text)).toEqual(['Cart'])
    expect(await (await post('/undo')).json()).toMatchObject({ undone: 1, kept: 0 })
    expect(((await (await fetch(base + '/shapes')).json()) as { shapes: unknown[] }).shapes).toEqual([])
    expect((await post('/undo')).status).toBe(409)
  })

  it('answers 404 for unknown boards and 400 for a body without actions', async () => {
    const { port } = await start(new MemoryStore())
    expect((await fetch(`http://127.0.0.1:${port}/rooms/nope/shapes`)).status).toBe(404)
    expect((await fetch(`http://127.0.0.1:${port}/rooms/BAD/shapes`)).status).toBe(404)
    const bad = await fetch(`http://127.0.0.1:${port}/rooms/nope/actions`, {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: '{}' })
    expect(bad.status).toBe(400)
  })

  it('serves the page and its relative assets at / and under /b/', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'law-board-'))
    mkdirSync(join(dir, 'assets'))
    writeFileSync(join(dir, 'index.html'), '<script src="./assets/app.js"></script>')
    writeFileSync(join(dir, 'assets', 'app.js'), 'ok()')
    const { app } = buildServer({ lawApi: 'http://law.test', store: new MemoryStore(), clientDir: dir })
    await app.listen({ host: '127.0.0.1', port: 0 })
    closers.push(() => app.close())
    const addr = app.server.address()
    const base = `http://127.0.0.1:${typeof addr === 'object' && addr ? addr.port : 0}`
    expect(await (await fetch(`${base}/b/plan`)).text()).toContain('./assets/app.js')
    expect(await (await fetch(`${base}/b/assets/app.js`)).text()).toBe('ok()')
    expect(await (await fetch(`${base}/assets/app.js`)).text()).toBe('ok()')
  })

  it('drops a deleted board: its pages are disconnected and nothing is saved again', async () => {
    const store = new MemoryStore()
    store.files.set('gone', null)
    const { port, rooms } = await start(store)
    const ws = new WebSocket(`ws://127.0.0.1:${port}/connect/gone?sessionId=s1`)
    await new Promise((r) => ws.on('open', r))
    for (let i = 0; i < 50 && rooms.openIds().length === 0; i++) await new Promise((r) => setTimeout(r, 10))
    const closed = new Promise((r) => ws.on('close', r))
    store.files.delete('gone')
    const saves = store.saves.length
    const res = await fetch(`http://127.0.0.1:${port}/rooms/gone/drop`, { method: 'POST' })
    expect(await res.json()).toEqual({ dropped: true })
    await closed
    expect(rooms.openIds()).toEqual([])
    await new Promise((r) => setTimeout(r, 50))
    expect(store.saves.length).toBe(saves)
    expect(await closeCode(`ws://127.0.0.1:${port}/connect/gone?sessionId=s2`)).toBe(4404)
  })
})
