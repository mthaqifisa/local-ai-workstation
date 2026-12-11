/**
 * The board AI's CanvasPort over a sync room's records, so a turn sent from outside the page (`law draw apply`,
 * used by Claude Code on the Mac) draws through the same checked, canvas-neutral actions as the AI bar (ADR-0037).
 *
 * The page's undo history cannot hold changes that arrive from the server, so every turn records what it changed;
 * `undoTurn` puts those records back unless the owner has changed them since.
 */
import { getIndexAbove, type IndexKey } from '@tldraw/utils'
import type { CanvasPort, CanvasShape, Color, Kind, Tag } from '../shared/actions.js'

/** The record store of a room transaction (RoomStoreMethods in @tldraw/sync-core). */
export interface RecordStore {
  get(id: string): Rec | null
  put(record: Rec): void
  delete(id: string): void
  getAll(): Rec[]
}

export interface Rec {
  id: string
  typeName: string
  [key: string]: unknown
}

interface ShapeRec extends Rec {
  type: string
  x: number
  y: number
  parentId: string
  index: string
  props: Record<string, unknown>
  meta: Record<string, unknown>
}

/** What one turn changed: each record's state before and after (null: did not exist). */
export interface TurnRecord {
  turn: string
  before: Map<string, Rec | null>
  after: Map<string, Rec | null>
}

const GEO: Partial<Record<Kind, string>> = { box: 'rectangle', ellipse: 'ellipse', diamond: 'diamond', cloud: 'cloud' }
const KIND_OF_GEO: Record<string, string> = { rectangle: 'box', ellipse: 'ellipse', diamond: 'diamond', cloud: 'cloud' }
const TEXT_LINE: Record<string, number> = { s: 24, m: 32, l: 48, xl: 60 }

// tldraw 5.7 default props, read from its shape utils (getDefaultProps); records must match the schema exactly.
const LABEL = { font: 'draw', align: 'middle', verticalAlign: 'middle', labelColor: 'black', scale: 1 }
const DEFAULTS: Record<string, Record<string, unknown>> = {
  geo: { ...LABEL, w: 100, h: 100, geo: 'rectangle', dash: 'draw', growY: 0, url: '', flipX: false, flipY: false,
    color: 'black', fill: 'none', size: 'm' },
  text: { color: 'black', size: 'm', w: 8, font: 'draw', textAlign: 'start', autoSize: true, scale: 1 },
  note: { ...LABEL, color: 'black', size: 'm', growY: 0, fontSizeAdjustment: 1, url: '', textLastEditedBy: null },
  frame: { w: 320, h: 180, name: '', color: 'black' },
  image: { w: 100, h: 100, assetId: null, playing: true, url: '', crop: null, flipX: false, flipY: false, altText: '' },
  arrow: { kind: 'arc', elbowMidPoint: 0.5, dash: 'draw', size: 'm', fill: 'none', color: 'black', labelColor: 'black',
    bend: 0, start: { x: 0, y: 0 }, end: { x: 2, y: 0 }, arrowheadStart: 'none', arrowheadEnd: 'arrow',
    labelPosition: 0.5, font: 'draw', scale: 1 },
}

/** tldraw's rich text for plain text: one paragraph per line. */
export function richText(text: string): Record<string, unknown> {
  return {
    type: 'doc',
    content: text.split('\n').map((line) => (line ? { type: 'paragraph', content: [{ type: 'text', text: line }] }
      : { type: 'paragraph' })),
  }
}

/** Plain text of tldraw rich text (paragraphs joined by newlines). */
export function plainText(doc: unknown): string {
  const lines: string[] = []
  const walk = (node: unknown, out: string[]): void => {
    if (!node || typeof node !== 'object') return
    const n = node as { type?: string; text?: string; content?: unknown[] }
    if (n.type === 'text' && typeof n.text === 'string') out.push(n.text)
    for (const child of n.content ?? []) walk(child, out)
  }
  for (const para of (doc as { content?: unknown[] } | null)?.content ?? []) {
    const parts: string[] = []
    walk(para, parts)
    lines.push(parts.join(''))
  }
  return lines.join('\n').trim()
}

function randomId(prefix: string): string {
  const bytes = crypto.getRandomValues(new Uint8Array(12))
  return prefix + Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}

const isShape = (r: Rec | null): r is ShapeRec => r?.typeName === 'shape'
const clone = <T>(r: T): T => structuredClone(r)

export function roomPort(store: RecordStore): CanvasPort & { record(): TurnRecord } {
  const before = new Map<string, Rec | null>()
  let turn = ''
  const touch = (id: string): void => {
    if (!before.has(id)) {
      const r = store.get(id)
      before.set(id, r ? clone(r) : null)
    }
  }
  const put = (r: Rec): void => {
    touch(r.id)
    store.put(r)
  }
  const del = (id: string): void => {
    touch(id)
    store.delete(id)
  }
  const shape = (id: string): ShapeRec | null => {
    const r = store.get(id)
    return isShape(r) ? r : null
  }
  let current: string | null = null // a page opened by this turn's `page` action
  const pageId = (): string => current ?? store.getAll().find((r) => r.typeName === 'page')?.id ?? 'page:page'
  /** The shape's top-left on the page: its own x/y plus its parents' (rotation is not applied). */
  const origin = (s: ShapeRec): { x: number; y: number } => {
    const parent = shape(s.parentId)
    if (!parent) return { x: s.x, y: s.y }
    const p = origin(parent)
    return { x: p.x + s.x, y: p.y + s.y }
  }
  const nextIndex = (parentId: string): IndexKey => {
    const siblings = store.getAll().filter((r): r is ShapeRec => isShape(r) && r.parentId === parentId)
    const top = siblings.map((s) => s.index).sort().at(-1)
    return getIndexAbove((top ?? null) as IndexKey | null)
  }
  const newShape = (type: string, x: number, y: number, props: Record<string, unknown>, tag: Tag, inside?: string):
    ShapeRec => {
    const parent = inside === undefined ? null : shape(inside)
    const parentId = parent ? parent.id : pageId()
    const at = parent ? origin(parent) : { x: 0, y: 0 }
    return {
      id: randomId('shape:'), typeName: 'shape', type, x: x - at.x, y: y - at.y, rotation: 0, isLocked: false,
      opacity: 1,
      parentId, index: nextIndex(parentId), meta: { by: 'ai', turn: tag.turn },
      props: { ...DEFAULTS[type], ...props },
    }
  }
  const size = (s: ShapeRec): { w?: number; h?: number } => {
    const p = s.props as { w?: number; h?: number; growY?: number; scale?: number; size?: string; richText?: unknown }
    const scale = p.scale ?? 1
    const w = p.w ?? 0
    const h = p.h ?? 0
    if (s.type === 'geo') return { w, h: h + (p.growY ?? 0) }
    if (s.type === 'frame') return { w, h }
    if (s.type === 'note') return { w: 200 * scale, h: (200 + (p.growY ?? 0)) * scale }
    if (s.type === 'text') {
      const lines = Math.max(1, plainText(p.richText).split('\n').length)
      return { w: w * scale, h: lines * (TEXT_LINE[p.size ?? 'm'] ?? 32) * scale }
    }
    if (s.type === 'arrow') {
      const a = s.props as { start: { x: number; y: number }; end: { x: number; y: number } }
      return { w: Math.abs(a.end.x - a.start.x), h: Math.abs(a.end.y - a.start.y) }
    }
    return p.w !== undefined && p.h !== undefined ? { w: p.w, h: p.h } : {}
  }
  const bindingsOf = (id: string): Rec[] =>
    store.getAll().filter((r) => r.typeName === 'binding' && (r['fromId'] === id || r['toId'] === id))
  const removeTree = (id: string): void => {
    for (const child of store.getAll()) if (isShape(child) && child.parentId === id) removeTree(child.id)
    for (const b of bindingsOf(id)) del(b.id)
    const assetId = shape(id)?.props['assetId']
    del(id)
    // A picture's asset goes with it, unless another shape (a copy the owner made) still shows it.
    if (typeof assetId === 'string' && !store.getAll().some((r) => isShape(r) && r.props['assetId'] === assetId)) {
      if (store.get(assetId)) del(assetId)
    }
  }

  return {
    list(): CanvasShape[] {
      const all = store.getAll()
      return all.filter(isShape).map((s) => {
        const at = origin(s)
        const props = s.props as { richText?: unknown; name?: string; altText?: string; color?: string; geo?: string }
        const out: CanvasShape = {
          id: s.id,
          kind: s.type === 'geo' ? KIND_OF_GEO[props.geo ?? ''] ?? props.geo ?? 'box'
            : s.type === 'draw' || s.type === 'highlight' ? 'pen stroke' : s.type,
          x: at.x,
          y: at.y,
          text: props.richText ? plainText(props.richText) : typeof props.name === 'string' ? props.name
            : typeof props.altText === 'string' ? props.altText : '',
          version: JSON.stringify(s),
          ...size(s),
        }
        if (props.color) out.color = props.color
        if (s.type === 'arrow') {
          for (const b of all) {
            if (b.typeName !== 'binding' || b['fromId'] !== s.id) continue
            const terminal = (b['props'] as { terminal?: string }).terminal
            if (terminal === 'start') out.from = String(b['toId'])
            else out.to = String(b['toId'])
          }
        }
        if (s.meta['by'] === 'ai') out.by = 'ai'
        return out
      })
    },

    version(id) {
      const s = shape(id)
      return s ? JSON.stringify(s) : null
    },

    editingId() {
      return null // the room does not know what a page is editing; versions still catch the owner's changes
    },

    page(name) {
      const pages = store.getAll().filter((r) => r.typeName === 'page')
      const found = pages.find((p) => p.name === name)
      if (found) {
        current = found.id
        return
      }
      const top = pages.map((p) => String(p.index)).sort().at(-1)
      const id = randomId('page:')
      put({ id, typeName: 'page', name, index: getIndexAbove((top ?? null) as IndexKey | null), meta: {} })
      current = id
    },

    create(a, tag) {
      turn = tag.turn
      let rec: ShapeRec
      const geo = GEO[a.kind]
      if (geo) {
        rec = newShape('geo', a.x, a.y, { geo, w: a.w, h: a.h, color: a.color, richText: richText(a.text) }, tag, a.in)
      } else if (a.kind === 'note') {
        rec = newShape('note', a.x, a.y, { color: a.color, richText: richText(a.text) }, tag, a.in)
      } else if (a.kind === 'frame') {
        rec = newShape('frame', a.x, a.y, { w: a.w, h: a.h, name: a.text }, tag, a.in)
      } else {
        rec = newShape('text', a.x, a.y, { color: a.color, richText: richText(a.text), w: a.w, autoSize: true }, tag, a.in)
      }
      put(rec)
      return rec.id
    },

    image(a, tag) {
      turn = tag.turn
      const assetId = randomId('asset:')
      put({ id: assetId, typeName: 'asset', type: 'image', meta: { by: 'ai', turn: tag.turn },
        props: { src: a.src, w: a.w, h: a.h, name: a.name, mimeType: 'image/png', isAnimated: false } })
      const rec = newShape('image', a.x, a.y, { assetId, w: a.w, h: a.h, altText: a.name }, tag, a.in)
      rec.meta['name'] = a.name
      put(rec)
      return rec.id
    },

    connect(from, to, text, color: Color, tag) {
      turn = tag.turn
      const a = shape(from)
      const b = shape(to)
      const centre = (s: ShapeRec | null): { x: number; y: number } => {
        if (!s) return { x: 0, y: 0 }
        const at = origin(s)
        const { w = 0, h = 0 } = size(s)
        return { x: at.x + w / 2, y: at.y + h / 2 }
      }
      const start = centre(a)
      const end = centre(b)
      const arrow = newShape('arrow', start.x, start.y, {
        color, richText: richText(text), start: { x: 0, y: 0 }, end: { x: end.x - start.x, y: end.y - start.y },
      }, tag)
      put(arrow)
      for (const [terminal, target] of [['start', from], ['end', to]] as const) {
        put({
          id: randomId('binding:'), typeName: 'binding', type: 'arrow', fromId: arrow.id, toId: target, meta: {},
          props: { terminal, normalizedAnchor: { x: 0.5, y: 0.5 }, isExact: false, isPrecise: false, snap: 'none' },
        })
      }
      return arrow.id
    },

    update(id, patch) {
      const s = shape(id)
      if (!s) return
      const next = clone(s)
      const has = (k: string): boolean => k in next.props
      if (patch.text !== undefined) {
        if (has('richText')) next.props['richText'] = richText(patch.text)
        else if (has('name')) next.props['name'] = patch.text
      }
      if (patch.color !== undefined && has('color')) next.props['color'] = patch.color
      if (patch.w !== undefined && has('w')) next.props['w'] = patch.w
      if (patch.h !== undefined && has('h')) next.props['h'] = patch.h
      put(next)
    },

    move(id, x, y) {
      const s = shape(id)
      if (!s) return
      const parent = shape(s.parentId)
      const p = parent ? origin(parent) : { x: 0, y: 0 }
      put({ ...clone(s), x: x - p.x, y: y - p.y })
    },

    remove(id) {
      if (shape(id)) removeTree(id)
    },

    transaction(fn) {
      fn()
    },

    record(): TurnRecord {
      const after = new Map<string, Rec | null>()
      for (const id of before.keys()) {
        const r = store.get(id)
        after.set(id, r ? clone(r) : null)
      }
      return { turn, before: new Map(before), after }
    },
  }
}

/**
 * Put back what a turn changed. A record the owner changed since the turn is left as it is (the owner's pen wins),
 * and so is anything that depends on it: an arrow whose shapes stay keeps its bindings.
 */
export function undoTurn(store: RecordStore, t: TurnRecord): { undone: number; kept: number } {
  let undone = 0
  let kept = 0
  const same = (a: Rec | null, b: Rec | null): boolean => JSON.stringify(a) === JSON.stringify(b)
  // Removing: bindings, then shapes, then pictures' assets; restoring goes the other way, so nothing points at nothing.
  const rank = (id: string): number => (id.startsWith('binding:') ? 0 : id.startsWith('shape:') ? 1 : 2)
  const order = [...t.before.keys()].sort((a, b) => rank(a) - rank(b))
  const removals = order.filter((id) => t.before.get(id) === null)
  const restores = order.filter((id) => t.before.get(id) !== null).reverse()
  for (const id of [...removals, ...restores]) {
    if (!same(store.get(id), t.after.get(id) ?? null)) {
      kept += 1
      continue
    }
    const prior = t.before.get(id) ?? null
    if (prior) store.put(clone(prior))
    else store.delete(id)
    undone += 1
  }
  return { undone, kept }
}
