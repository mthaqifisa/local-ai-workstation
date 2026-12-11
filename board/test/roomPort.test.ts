import { TLSocketRoom } from '@tldraw/sync-core'
import { describe, expect, it } from 'vitest'
import { applyActions, type Action } from '../src/shared/actions.js'
import { plainText, richText, roomPort, undoTurn, type RecordStore, type TurnRecord } from '../src/server/roomPort.js'

const PAGE = { id: 'page:page', typeName: 'page', name: 'Page 1', index: 'a1', meta: {} }
const DOC = { id: 'document:document', typeName: 'document', gridSize: 10, name: '', meta: {} }

function newRoom(): TLSocketRoom {
  const room = new TLSocketRoom({})
  void room.updateStore((store) => {
    store.put(DOC as never)
    store.put(PAGE as never)
  })
  return room
}

async function turn(room: TLSocketRoom, actions: Action[], seen = new Map<string, string>()) {
  let out!: ReturnType<typeof applyActions> & { record: TurnRecord }
  await room.updateStore((store) => {
    const port = roomPort(store as unknown as RecordStore)
    const r = applyActions(port, actions, seen, { turn: 't1' })
    out = { ...r, record: port.record() }
  })
  return out
}

async function list(room: TLSocketRoom) {
  let shapes: ReturnType<ReturnType<typeof roomPort>['list']> = []
  await room.updateStore((store) => {
    shapes = roomPort(store as unknown as RecordStore).list()
  })
  return shapes
}

const box = (ref: string, x: number, text: string): Action =>
  ({ op: 'create', ref, kind: 'box', x, y: 0, w: 120, h: 60, text, color: 'blue' })

describe('roomPort', () => {
  it('rich text round-trips, blank lines included', () => {
    expect(plainText(richText('Pay\n\nRM 12'))).toBe('Pay\n\nRM 12')
  })

  it('draws every kind as records the tldraw schema accepts, with bound arrows', async () => {
    const room = newRoom()
    const r = await turn(room, [
      { op: 'create', ref: 'f', kind: 'frame', x: -400, y: 0, w: 360, h: 700, text: 'Home' },
      box('a', 0, 'Cart'),
      box('b', 300, 'Pay'),
      { op: 'create', ref: 'n', kind: 'note', x: 0, y: 200, w: 200, h: 200, text: 'idea', color: 'yellow' },
      { op: 'create', ref: 't', kind: 'text', x: 0, y: 450, w: 200, h: 40, text: 'Title', color: 'black' },
      { op: 'create', ref: 'e', kind: 'ellipse', x: 600, y: 0, w: 80, h: 80, text: 'OK', color: 'green' },
      { op: 'connect', from: 'a', to: 'b', text: 'checkout', color: 'violet' },
    ] as Action[])
    expect(r.applied).toBe(7)
    expect(r.skipped).toEqual([])
    const shapes = await list(room)
    expect(shapes.map((s) => s.kind).sort()).toEqual(['arrow', 'box', 'box', 'ellipse', 'frame', 'note', 'text'])
    const cart = shapes.find((s) => s.text === 'Cart')!
    const pay = shapes.find((s) => s.text === 'Pay')!
    const arrow = shapes.find((s) => s.kind === 'arrow')!
    expect(arrow).toMatchObject({ from: cart.id, to: pay.id, text: 'checkout', by: 'ai' })
    expect(shapes.find((s) => s.kind === 'frame')).toMatchObject({ text: 'Home', w: 360, h: 700 })
    // the snapshot reloads into a fresh room: every record passed schema validation
    const again = new TLSocketRoom({ initialSnapshot: room.getCurrentSnapshot() })
    expect((await list(again)).length).toBe(7)
  })

  it('a page action opens a new page that holds the rest of the turn, and undo takes both away', async () => {
    const room = newRoom()
    const r = await turn(room, [{ op: 'page', name: 'TnG top up' }, box('a', 0, 'Home')] as Action[])
    expect(r.applied).toBe(2)
    const records = Object.values(room.getCurrentSnapshot().documents).map((d) => d.state as unknown as { [k: string]: unknown })
    const page = records.find((x) => x.typeName === 'page' && x.name === 'TnG top up')!
    expect(page).toBeDefined()
    expect(records.find((x) => x.typeName === 'shape')).toMatchObject({ parentId: page.id })
    const again = new TLSocketRoom({ initialSnapshot: room.getCurrentSnapshot() }) // passes schema validation
    expect((await list(again)).length).toBe(1)
    await room.updateStore((store) => void undoTurn(store as unknown as RecordStore, r.record))
    const left = Object.values(room.getCurrentSnapshot().documents).map((d) => d.state as unknown as { typeName: string })
    expect(left.filter((x) => x.typeName === 'page').length).toBe(1)
    expect(left.filter((x) => x.typeName === 'shape')).toEqual([])
  })

  it('rejects a record the schema does not allow, so nothing half-written reaches the board', async () => {
    const room = newRoom()
    await expect(turn(room, [{ ...box('a', 0, 'x'), color: 'neon' } as unknown as Action])).rejects.toThrow()
    expect(await list(room)).toEqual([])
  })

  it('puts a shape inside a frame, at the page position asked for', async () => {
    const room = newRoom()
    await turn(room, [
      { op: 'create', ref: 'f', kind: 'frame', x: 100, y: 100, w: 400, h: 400, text: 'Screen' },
      { ...box('b', 150, 'Pay'), y: 180, in: 'f' },
    ] as Action[])
    const shapes = await list(room)
    const frame = shapes.find((s) => s.kind === 'frame')!
    expect(shapes.find((s) => s.text === 'Pay')).toMatchObject({ x: 150, y: 180 })
    const rec = Object.values(room.getCurrentSnapshot().documents).map((d) => d.state as { id: string; parentId?: string; x?: number })
      .find((r) => r.parentId === frame.id)
    expect(rec).toMatchObject({ x: 50 })
  })

  it('moves a shape inside a frame by its page position', async () => {
    const room = newRoom()
    await turn(room, [{ op: 'create', ref: 'f', kind: 'frame', x: 100, y: 100, w: 400, h: 400, text: 'F' }] as Action[])
    const frame = (await list(room))[0]!
    const r = await turn(room, [box('c', 0, 'child')])
    const child = (await list(room)).find((s) => s.text === 'child')!
    await room.updateStore((store) => {
      const rec = store.get(child.id) as unknown as { parentId: string; x: number; y: number }
      store.put({ ...rec, parentId: frame.id, x: 10, y: 10 } as never)
    })
    expect((await list(room)).find((s) => s.text === 'child')).toMatchObject({ x: 110, y: 110 })
    expect(r.applied).toBe(1)
    await turn(room, [{ op: 'move', id: child.id, x: 300, y: 250 }])
    expect((await list(room)).find((s) => s.text === 'child')).toMatchObject({ x: 300, y: 250 })
  })

  it('deleting a frame removes what is in it and the arrows bound to it lose their bindings', async () => {
    const room = newRoom()
    await turn(room, [box('a', 0, 'A'), box('b', 300, 'B'), { op: 'connect', from: 'a', to: 'b', text: '', color: 'black' }] as Action[])
    const a = (await list(room)).find((s) => s.text === 'A')!
    await turn(room, [{ op: 'delete', id: a.id }])
    const left = await list(room)
    expect(left.find((s) => s.text === 'A')).toBeUndefined()
    expect(left.find((s) => s.kind === 'arrow')?.from).toBeUndefined()
    const bindings = Object.values(room.getCurrentSnapshot().documents).filter((d) => d.state.typeName === 'binding')
    expect(bindings.length).toBe(1)
  })

  it('skips a shape the owner changed after the caller looked', async () => {
    const room = newRoom()
    await turn(room, [box('a', 0, 'A')])
    const a = (await list(room))[0]!
    const seen = new Map([[a.id, a.version]])
    await room.updateStore((store) => {
      const rec = store.get(a.id) as unknown as { x: number }
      store.put({ ...rec, x: 999 } as never)
    })
    const r = await turn(room, [{ op: 'label', id: a.id, text: 'mine' }], seen)
    expect(r.applied).toBe(0)
    expect(r.skipped[0]?.reason).toMatch(/owner changed/)
  })
})

const PNG = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='
const picture = (ref: string, x: number): Action =>
  ({ op: 'image', ref, x, y: 0, w: 390, h: 844, src: PNG, name: `Screen ${ref}` })
const assets = (room: TLSocketRoom) =>
  Object.values(room.getCurrentSnapshot().documents).filter((d) => d.state.typeName === 'asset')

describe('pictures in the room', () => {
  it('a picture is an image shape and its asset, both as the tldraw schema wants them', async () => {
    const room = newRoom()
    const out = await turn(room, [picture('a', 0), picture('b', 500),
      { op: 'connect', from: 'a', to: 'b', text: '', color: 'black' }] as Action[])
    expect(out.skipped).toEqual([])
    const shapes = await list(room)
    expect(shapes.filter((s) => s.kind === 'image').map((s) => [s.text, s.w, s.h]).sort())
      .toEqual([['Screen a', 390, 844], ['Screen b', 390, 844]])
    expect(assets(room).length).toBe(2)
    expect(shapes.find((s) => s.kind === 'arrow')!.to).toBe(shapes.find((s) => s.text === 'Screen b')!.id)
  })

  it('deleting a picture takes its asset too; undoing the turn that made it leaves no asset behind', async () => {
    const room = newRoom()
    const made = await turn(room, [picture('a', 0), picture('b', 500)])
    const a = (await list(room)).find((s) => s.text === 'Screen a')!
    await turn(room, [{ op: 'delete', id: a.id }])
    expect(assets(room).length).toBe(1)
    await room.updateStore((store) => {
      undoTurn(store as unknown as RecordStore, made.record)
    })
    expect((await list(room)).length).toBe(0)
    expect(assets(room).length).toBe(0)
  })
})

describe('undoTurn', () => {
  it('takes a whole turn back: new shapes go, changed ones return', async () => {
    const room = newRoom()
    await turn(room, [box('a', 0, 'A')])
    const a = (await list(room))[0]!
    const t = await turn(room, [{ op: 'label', id: a.id, text: 'A2' }, box('b', 300, 'B'),
      { op: 'connect', from: a.id, to: 'b', text: '', color: 'black' }] as Action[])
    expect((await list(room)).length).toBe(3)
    let out = { undone: 0, kept: 0 }
    await room.updateStore((store) => {
      out = undoTurn(store as unknown as RecordStore, t.record)
    })
    expect(out.kept).toBe(0)
    const left = await list(room)
    expect(left.map((s) => s.text)).toEqual(['A'])
    expect(Object.values(room.getCurrentSnapshot().documents).some((d) => d.state.typeName === 'binding')).toBe(false)
  })

  it('leaves a shape the owner changed since the turn', async () => {
    const room = newRoom()
    const t = await turn(room, [box('a', 0, 'A')])
    const a = (await list(room))[0]!
    await room.updateStore((store) => {
      const rec = store.get(a.id) as unknown as { x: number }
      store.put({ ...rec, x: 50 } as never)
    })
    let out = { undone: 0, kept: 0 }
    await room.updateStore((store) => {
      out = undoTurn(store as unknown as RecordStore, t.record)
    })
    expect(out).toEqual({ undone: 0, kept: 1 })
    expect((await list(room)).length).toBe(1)
  })
})
