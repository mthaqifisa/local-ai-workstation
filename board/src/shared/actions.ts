// The board AI's actions, as LAW checked them (law/draw/actions.py), and how they reach a canvas.
// Everything here is canvas-neutral: a CanvasPort (tldrawPort.ts today) does the drawing (ADR-0037).

export type Kind = 'box' | 'ellipse' | 'diamond' | 'cloud' | 'text' | 'note' | 'frame'
export type Color =
  | 'black' | 'grey' | 'blue' | 'light-blue' | 'green' | 'light-green' | 'red' | 'light-red'
  | 'orange' | 'yellow' | 'violet' | 'light-violet'

export type Action =
  | { op: 'create'; ref: string; kind: Kind; x: number; y: number; w: number; h: number; text: string; color: Color
      /** A frame to put the shape inside (id or earlier ref); x/y stay page coordinates. */
      in?: string }
  | { op: 'update'; id: string; text?: string; color?: Color; w?: number; h?: number }
  | { op: 'move'; id: string; x: number; y: number }
  | { op: 'connect'; ref?: string; from: string; to: string; text: string; color: Color }
  | { op: 'label'; id: string; text: string }
  | { op: 'delete'; id: string }
  | { op: 'page'; name: string }
  /** A picture LAW rendered (a mockup's HTML, law/draw/render.py), as a PNG data URL; never a link. */
  | { op: 'image'; ref: string; x: number; y: number; w: number; h: number; src: string; name: string; in?: string }

/** A shape as the AI is shown it. `version` changes whenever the shape changes. */
export interface CanvasShape {
  id: string
  kind: string
  x: number
  y: number
  w?: number
  h?: number
  text: string
  color?: string
  from?: string
  to?: string
  by?: 'ai'
  version: string
}

export interface Tag {
  turn: string
}

export interface CanvasPort {
  list(): CanvasShape[]
  version(id: string): string | null
  editingId(): string | null
  /** Open the page with this name (made when there is none); later actions of the turn draw there. */
  page(name: string): void
  create(action: Extract<Action, { op: 'create' }>, tag: Tag): string
  image(action: Extract<Action, { op: 'image' }>, tag: Tag): string
  connect(from: string, to: string, text: string, color: Color, tag: Tag): string
  update(id: string, patch: { text?: string; color?: Color; w?: number; h?: number }): void
  move(id: string, x: number, y: number): void
  remove(id: string): void
  /** Run all edits as one undo step. */
  transaction(fn: () => void): void
}

export interface Skipped {
  action: Action
  reason: string
}

/**
 * Apply one turn. A shape the owner changed after the AI looked (its version moved on) or is editing right now
 * is left alone: the owner's pen always wins. Refs name shapes created earlier in the same turn.
 */
export function applyActions(port: CanvasPort, actions: Action[], seen: Map<string, string>, tag: Tag):
  { applied: number; skipped: Skipped[] } {
  const refs = new Map<string, string>()
  const touched = new Set<string>()
  const removed = new Set<string>()
  const skipped: Skipped[] = []
  // What the AI's own actions change in passing (the arrows bound to a shape it deletes, the shapes in a frame it
  // deletes) is its own doing, not the owner's: it may go on to change those too.
  const versions = (): Map<string, string> => new Map(port.list().map((s) => [s.id, s.version]))
  let applied = 0
  let made: string[] = [] // this page's new shapes outside frames, settled before the turn moves to another page
  const resolve = (id: string): string => refs.get(id) ?? id
  const blocked = (id: string): string | null => {
    if (refs.has(id) || (touched.has(id) && port.version(id) !== null)) return null
    const now = port.version(id)
    if (now === null) return 'the shape is gone'
    if (port.editingId() === id) return 'the owner is editing it'
    const before = seen.get(id)
    if (before !== undefined && before !== now) return 'the owner changed it after the AI looked'
    return null
  }
  port.transaction(() => {
    for (const action of actions) {
      const targets = action.op === 'create' || action.op === 'image' || action.op === 'page' ? []
        : action.op === 'connect' ? [action.from, action.to] : [action.id]
      if (action.op === 'delete' && removed.has(resolve(action.id))) {
        applied += 1  // already gone with something this turn deleted
        continue
      }
      const reason = targets.map(blocked).find((r) => r !== null)
      if (reason) {
        skipped.push({ action, reason })
        continue
      }
      const before = versions()
      switch (action.op) {
        case 'create':
        case 'image': {
          const parent = action.in === undefined ? undefined : resolve(action.in)
          if (parent !== undefined && port.version(parent) === null) {
            skipped.push({ action, reason: 'its frame is gone' })
            continue
          }
          if (action.op === 'image' && !action.src.startsWith('data:image/png;base64,')) {
            skipped.push({ action, reason: 'not a picture LAW rendered' })
            continue
          }
          const placed = parent === undefined ? action : { ...action, in: parent }
          const id = placed.op === 'image' ? port.image(placed, tag) : port.create(placed, tag)
          refs.set(action.ref, id)
          if (parent === undefined) made.push(id)
          break
        }
        case 'connect': {
          const id = port.connect(resolve(action.from), resolve(action.to), action.text, action.color, tag)
          if (action.ref) refs.set(action.ref, id)
          break
        }
        case 'update':
          port.update(resolve(action.id), { text: action.text, color: action.color, w: action.w, h: action.h })
          break
        case 'label':
          port.update(resolve(action.id), { text: action.text })
          break
        case 'move':
          port.move(resolve(action.id), action.x, action.y)
          break
        case 'delete':
          port.remove(resolve(action.id))
          break
        case 'page':
          settle(port, made)
          made = []
          port.page(action.name)
          break
      }
      for (const id of targets) touched.add(resolve(id))
      const after = versions()
      for (const [id, v] of before) {
        if (!after.has(id)) removed.add(id)
        else if (after.get(id) !== v) touched.add(id)
      }
      applied += 1
    }
    settle(port, made)
  })
  return { applied, skipped }
}

const GAP = 40

/**
 * A turn's new shapes on one page never cover each other. The AI places them before they exist: a note grows with its
 * text (2026-12-17: notes 250 apart grew to 600 tall and stacked on each other) and a picture's size is known only once
 * it is rendered. Top to bottom, a shape that would cover one settled above it goes just below it; the rest stay put.
 */
export function settle(port: CanvasPort, made: string[]): void {
  const mine = new Set(made)
  const order = port.list().filter((s) => mine.has(s.id) && s.kind !== 'arrow' && s.w && s.h)
    .sort((a, b) => a.y - b.y || a.x - b.x)
  const done: { x: number; y: number; w: number; h: number }[] = []
  for (const s of order) {
    const w = s.w ?? 0
    const h = s.h ?? 0
    let y = s.y
    for (;;) {
      const hit = done.filter((d) => s.x < d.x + d.w + GAP && d.x < s.x + w + GAP && y < d.y + d.h + GAP
        && d.y < y + h + GAP)
      if (hit.length === 0) break
      y = Math.max(...hit.map((d) => d.y + d.h)) + GAP
    }
    if (y !== s.y) port.move(s.id, s.x, y)
    done.push({ x: s.x, y, w, h })
  }
}

/**
 * A random id for one AI turn. crypto.randomUUID exists only in secure contexts (HTTPS or localhost),
 * and the board is opened over plain HTTP from LAN devices, so build it from getRandomValues, which works everywhere.
 */
export function turnId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}
