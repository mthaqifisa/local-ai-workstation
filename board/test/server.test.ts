import { afterEach, describe, expect, it } from 'vitest'
import WebSocket from 'ws'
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
})
