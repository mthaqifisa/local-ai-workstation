import { describe, expect, it } from 'vitest'
import { applyActions, turnId, type Action, type CanvasPort, type CanvasShape } from '../src/shared/actions.js'

/** An in-memory canvas: shapes by id, a version counter per shape, and a log of transactions. */
function fakeCanvas(initial: { id: string; text?: string }[]) {
  const shapes = new Map<string, { text: string; x: number; y: number; v: number; by?: string; from?: string; to?: string }>()
  for (const s of initial) shapes.set(s.id, { text: s.text ?? '', x: 0, y: 0, v: 1 })
  let next = 0
  let editing: string | null = null
  let transactions = 0
  const pages: string[] = []
  const bump = (id: string): void => {
    const s = shapes.get(id)
    if (s) s.v += 1
  }
  const port: CanvasPort = {
    list: (): CanvasShape[] => [...shapes].map(([id, s]) => ({ id, kind: 'box', x: s.x, y: s.y, text: s.text, version: `${s.v}` })),
    version: (id) => (shapes.has(id) ? `${shapes.get(id)!.v}` : null),
    editingId: () => editing,
    page: (name) => void pages.push(name),
    create: (a, tag) => {
      const id = `shape:${++next}`
      shapes.set(id, { text: a.text, x: a.x, y: a.y, v: 1, by: tag.turn, ...(a.in ? { from: a.in } : {}) })
      return id
    },
    image: (a, tag) => {
      const id = `shape:${++next}`
      shapes.set(id, { text: a.name, x: a.x, y: a.y, v: 1, by: tag.turn, ...(a.in ? { from: a.in } : {}) })
      return id
    },
    connect: (from, to, text, _color, tag) => {
      const id = `shape:${++next}`
      shapes.set(id, { text, x: 0, y: 0, v: 1, by: tag.turn, from, to })
      return id
    },
    update: (id, patch) => {
      if (patch.text !== undefined) shapes.get(id)!.text = patch.text
      bump(id)
    },
    move: (id, x, y) => {
      Object.assign(shapes.get(id)!, { x, y })
      bump(id)
    },
    remove: (id) => void shapes.delete(id),
    transaction: (fn) => {
      transactions += 1
      fn()
    },
  }
  return {
    port, shapes, pages,
    seen: (): Map<string, string> => new Map(port.list().map((s) => [s.id, s.version])),
    edit: (id: string | null) => { editing = id },
    transactions: () => transactions,
  }
}

const create = (ref: string, text: string): Action =>
  ({ op: 'create', ref, kind: 'box', x: 10, y: 20, w: 200, h: 100, text, color: 'black' })

describe('applying an AI turn', () => {
  it('creates shapes, connects them by ref and does it all as one undo step', () => {
    const c = fakeCanvas([{ id: 'shape:cart', text: 'Cart' }])
    const out = applyActions(c.port, [
      create('pay', 'Checkout'),
      { op: 'connect', from: 'shape:cart', to: 'pay', text: 'next', color: 'blue' },
      { op: 'label', id: 'pay', text: 'Pay' },
    ], c.seen(), { turn: 't1' })
    expect(out).toEqual({ applied: 3, skipped: [] })
    expect(c.transactions()).toBe(1)
    const arrow = [...c.shapes.values()].find((s) => s.from)!
    expect(arrow).toMatchObject({ from: 'shape:cart', to: 'shape:1', text: 'next', by: 't1' })
    expect(c.shapes.get('shape:1')!.text).toBe('Pay')
  })

  it('leaves alone a shape the owner changed after the AI looked', () => {
    const c = fakeCanvas([{ id: 'shape:a', text: 'mine' }])
    const seen = c.seen()
    c.port.update('shape:a', { text: 'changed by the pen' })
    const out = applyActions(c.port, [{ op: 'label', id: 'shape:a', text: 'AI words' }], seen, { turn: 't' })
    expect(out.applied).toBe(0)
    expect(out.skipped[0]!.reason).toMatch(/owner changed it/)
    expect(c.shapes.get('shape:a')!.text).toBe('changed by the pen')
  })

  it('leaves alone the shape the owner is editing, and shapes that are gone', () => {
    const c = fakeCanvas([{ id: 'shape:a' }, { id: 'shape:b' }])
    const seen = c.seen()
    c.edit('shape:a')
    c.port.remove('shape:b')
    const out = applyActions(c.port, [
      { op: 'move', id: 'shape:a', x: 5, y: 5 },
      { op: 'connect', from: 'shape:a', to: 'shape:b', text: '', color: 'black' },
      { op: 'delete', id: 'shape:b' },
    ], seen, { turn: 't' })
    expect(out.applied).toBe(0)
    expect(out.skipped.map((s) => s.reason)).toEqual(['the owner is editing it', 'the owner is editing it', 'the shape is gone'])
  })

  it('lets the AI change a shape twice in one turn', () => {
    const c = fakeCanvas([{ id: 'shape:a' }])
    const out = applyActions(c.port, [
      { op: 'move', id: 'shape:a', x: 1, y: 1 },
      { op: 'update', id: 'shape:a', text: 'moved and renamed' },
    ], c.seen(), { turn: 't' })
    expect(out.applied).toBe(2)
    expect(c.shapes.get('shape:a')).toMatchObject({ x: 1, text: 'moved and renamed' })
  })
})

describe('frames', () => {
  it('resolves a frame ref made earlier in the turn, and skips a shape whose frame is gone', () => {
    const c = fakeCanvas([])
    const r = applyActions(c.port, [
      create('f', 'Screen'),
      { ...create('a', 'Pay'), in: 'f' },
      { ...create('b', 'Lost'), in: 'shape:404' },
    ] as Action[], c.seen(), { turn: 't' })
    expect(r.applied).toBe(2)
    expect(r.skipped.map((s) => s.reason)).toEqual(['its frame is gone'])
    expect([...c.shapes.values()].find((s) => s.text === 'Pay')?.from).toBe('shape:1')
  })
})

describe('turnId', () => {
  it('works without crypto.randomUUID (plain HTTP on a LAN name)', () => {
    const saved = crypto.randomUUID
    Object.defineProperty(crypto, 'randomUUID', { value: undefined, configurable: true })
    try {
      const a = turnId()
      expect(a).toMatch(/^[0-9a-f]{32}$/)
      expect(turnId()).not.toBe(a)
    } finally {
      Object.defineProperty(crypto, 'randomUUID', { value: saved, configurable: true })
    }
  })
})

describe('basePath', () => {
  it('is empty on the board server and the proxy prefix through the LAW API', async () => {
    const { basePath } = await import('../src/client/base.js')
    expect(basePath('/b/plan-1a2b3c')).toBe('')
    expect(basePath('/draw-board/b/plan-1a2b3c')).toBe('/draw-board')
  })
})

describe('lawFetch', () => {
  it('sends a read again when the first attempt gets no answer, and a write only once', async () => {
    const { lawFetch } = await import('../src/client/base.js')
    const g = globalThis as unknown as { location?: { pathname: string }; fetch: typeof fetch }
    const savedFetch = g.fetch
    g.location = { pathname: '/draw-board/b/plan' }
    const urls: string[] = []
    let calls = 0
    g.fetch = ((url: string, init: RequestInit) => {
      urls.push(url)
      calls += 1
      if (calls === 1) {
        return new Promise((_resolve, reject) => init.signal?.addEventListener('abort', () => reject(new Error('aborted'))))
      }
      return Promise.resolve(new Response('{}'))
    }) as typeof fetch
    try {
      expect((await lawFetch('config', {}, { timeoutMs: 20 })).status).toBe(200)
      expect(urls).toEqual(['/draw-board/law/config', '/draw-board/law/config'])
      calls = 0
      await expect(lawFetch('boards/plan/turn', { method: 'POST' }, { timeoutMs: 20 })).rejects.toThrow(/did not answer/)
      expect(calls).toBe(1)
    } finally {
      g.fetch = savedFetch
      delete g.location
    }
  })
})

describe('needsLicence', () => {
  it('only an HTTPS address that is not this machine, without a key', async () => {
    const { needsLicence } = await import('../src/client/base.js')
    expect(needsLicence({ protocol: 'https:', hostname: 'x-8100.asse.devtunnels.ms' }, undefined)).toBe(true)
    expect(needsLicence({ protocol: 'https:', hostname: 'x-8100.asse.devtunnels.ms' }, 'tldraw-key')).toBe(false)
    expect(needsLicence({ protocol: 'http:', hostname: 'my-mac.local' }, undefined)).toBe(false)
    expect(needsLicence({ protocol: 'https:', hostname: 'localhost' }, undefined)).toBe(false)
    expect(needsLicence({ protocol: 'https:', hostname: '127.0.0.1' }, undefined)).toBe(false)
  })
})

describe('pages', () => {
  it('opens the named page before drawing the rest of the turn there', () => {
    const c = fakeCanvas([])
    const out = applyActions(c.port, [{ op: 'page', name: 'TnG top up' }, create('a', 'Home')], c.seen(), { turn: 't' })
    expect(out.applied).toBe(2)
    expect(c.pages).toEqual(['TnG top up'])
  })
})

describe('keyFor', () => {
  // Shaped like tldraw keys (prefix/base64 JSON.signature); not real keys.
  const fake = (...hosts: string[]): string => `tldraw-2026/${btoa(JSON.stringify(['id', hosts, 73, '2027-12-11']))}.c2ln`
  it('picks the key issued for this address, the way tldraw matches hosts', async () => {
    const { keyFor, licenceHosts } = await import('../src/client/base.js')
    const mac = fake('*.my-mac.local')
    const tunnel = fake('x-8100.asse.devtunnels.ms')
    expect(licenceHosts(mac)).toEqual(['*.my-mac.local'])
    expect(licenceHosts('tldraw-abc')).toEqual([])
    expect(keyFor('my-mac.local', [tunnel, mac])).toBe(mac) // *.host also covers the bare host (www.)
    expect(keyFor('ipad.my-mac.local', [mac])).toBe(mac)
    expect(keyFor('x-8100.asse.devtunnels.ms', [mac, tunnel])).toBe(tunnel)
    expect(keyFor('x-8100.asse.devtunnels.ms', [mac])).toBeUndefined() // the blank board the owner saw
    expect(keyFor('notexample.com', [fake('*.example.com')])).toBeUndefined() // a look-alike name is not covered
  })
})

describe('trial keys', () => {
  const key = (flags: number, end: string): string =>
    `tldraw-${end}/${btoa(JSON.stringify(['id', ['*'], flags, end]))}.c2ln`
  it('knows a trial key and when it is near its end', async () => {
    const { trialEnd, trialEnding } = await import('../src/client/base.js')
    expect(trialEnd(key(16, '2026-12-25'))).toBe('2026-12-25')
    expect(trialEnd(key(73, '2027-12-10'))).toBeNull() // a hobby key: no end the page cares about
    expect(trialEnding(key(16, '2026-12-25'), new Date('2026-12-11T12:00:00'))).toBe(false)
    expect(trialEnding(key(16, '2026-12-25'), new Date('2026-12-22T12:00:00'))).toBe(true)
    expect(trialEnding('tldraw-abc', new Date())).toBe(false)
  })
})

describe('pictures', () => {
  const PNG = 'data:image/png;base64,iVBORw0KGgo='
  it('places a rendered picture, in a frame made earlier in the turn, and lets arrows use its ref', () => {
    const c = fakeCanvas([])
    const out = applyActions(c.port, [
      { op: 'create', ref: 'f', kind: 'frame', x: 0, y: 0, w: 500, h: 900, text: 'Login', color: 'black' },
      { op: 'image', ref: 'login', x: 20, y: 20, w: 390, h: 844, src: PNG, name: 'Login', in: 'f' },
      { op: 'image', ref: 'home', x: 600, y: 20, w: 390, h: 844, src: PNG, name: 'Home' },
      { op: 'connect', from: 'login', to: 'home', text: 'log in', color: 'black' },
    ], new Map(), { turn: 't' })
    expect(out).toEqual({ applied: 4, skipped: [] })
    expect([...c.shapes.values()].map((s) => s.text)).toEqual(['Login', 'Login', 'Home', 'log in'])
    expect([...c.shapes.values()][1]!.from).toBe('shape:1')
  })

  it('refuses anything but a picture LAW rendered (no links to the web)', () => {
    const c = fakeCanvas([])
    const out = applyActions(c.port, [
      { op: 'image', ref: 'x', x: 0, y: 0, w: 390, h: 844, src: 'https://example.com/a.png', name: 'X' },
    ], new Map(), { turn: 't' })
    expect(out.applied).toBe(0)
    expect(out.skipped[0]!.reason).toBe('not a picture LAW rendered')
  })
})
