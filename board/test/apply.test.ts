import { describe, expect, it } from 'vitest'
import { applyActions, turnId, type Action, type CanvasPort, type CanvasShape } from '../src/client/actions.js'

/** An in-memory canvas: shapes by id, a version counter per shape, and a log of transactions. */
function fakeCanvas(initial: { id: string; text?: string }[]) {
  const shapes = new Map<string, { text: string; x: number; y: number; v: number; by?: string; from?: string; to?: string }>()
  for (const s of initial) shapes.set(s.id, { text: s.text ?? '', x: 0, y: 0, v: 1 })
  let next = 0
  let editing: string | null = null
  let transactions = 0
  const bump = (id: string): void => {
    const s = shapes.get(id)
    if (s) s.v += 1
  }
  const port: CanvasPort = {
    list: (): CanvasShape[] => [...shapes].map(([id, s]) => ({ id, kind: 'box', x: s.x, y: s.y, text: s.text, version: `${s.v}` })),
    version: (id) => (shapes.has(id) ? `${shapes.get(id)!.v}` : null),
    editingId: () => editing,
    create: (a, tag) => {
      const id = `shape:${++next}`
      shapes.set(id, { text: a.text, x: a.x, y: a.y, v: 1, by: tag.turn })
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
    port, shapes,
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
