// The one tldraw-specific module of the board AI: reads shapes for the AI and draws its actions (ADR-0037).
import {
  AssetRecordType,
  createShapeId,
  renderPlaintextFromRichText,
  toRichText,
  type Editor,
  type TLArrowBinding,
  type TLShape,
  type TLShapeId,
} from 'tldraw'
import type { CanvasPort, CanvasShape, Color, Kind, Tag } from '../shared/actions.js'

const GEO: Partial<Record<Kind, string>> = { box: 'rectangle', ellipse: 'ellipse', diamond: 'diamond', cloud: 'cloud' }
const KIND_OF_GEO: Record<string, string> = { rectangle: 'box', ellipse: 'ellipse', diamond: 'diamond', cloud: 'cloud' }

function textOf(editor: Editor, shape: TLShape): string {
  const props = shape.props as { richText?: unknown; name?: string; altText?: string }
  if (props.richText) return renderPlaintextFromRichText(editor, props.richText as never).trim()
  if (typeof props.name === 'string') return props.name
  return typeof props.altText === 'string' ? props.altText : ''
}

function kindOf(shape: TLShape): string {
  if (shape.type === 'geo') {
    const geo = (shape.props as { geo: string }).geo
    return KIND_OF_GEO[geo] ?? geo
  }
  if (shape.type === 'draw' || shape.type === 'highlight') return 'pen stroke'
  return shape.type
}

/** A shape as the AI is shown it, in page coordinates (any page). */
function describe(editor: Editor, shape: TLShape): CanvasShape {
  const bounds = editor.getShapePageBounds(shape)
  const out: CanvasShape = {
    id: shape.id,
    kind: kindOf(shape),
    x: bounds?.x ?? shape.x,
    y: bounds?.y ?? shape.y,
    text: textOf(editor, shape),
    version: JSON.stringify(shape),
  }
  if (bounds) {
    out.w = bounds.w
    out.h = bounds.h
  }
  const color = (shape.props as { color?: string }).color
  if (color) out.color = color
  if (shape.type === 'arrow') {
    for (const b of editor.getBindingsFromShape<TLArrowBinding>(shape, 'arrow')) {
      if (b.props.terminal === 'start') out.from = b.toId
      else out.to = b.toId
    }
  }
  if ((shape.meta as { by?: string }).by === 'ai') out.by = 'ai'
  return out
}

export interface PageShapes {
  name: string
  shapes: Omit<CanvasShape, 'version'>[]
}

/** The page the owner is on, and every other page with its shapes, so the AI can work across pages. */
export function pagesOf(editor: Editor): { page: string; pages: PageShapes[] } {
  const current = editor.getCurrentPage()
  const pages = editor.getPages().filter((p) => p.id !== current.id).map((p) => ({
    name: p.name,
    shapes: [...editor.getPageShapeIds(p.id)].flatMap((id) => {
      const shape = editor.getShape(id)
      if (!shape) return []
      const { version: _version, ...rest } = describe(editor, shape)
      return [rest]
    }),
  }))
  return { page: current.name, pages }
}

export function tldrawPort(editor: Editor): CanvasPort {
  const asId = (id: string): TLShapeId => id as TLShapeId
  const record = (id: string): TLShape | undefined => editor.getShape(asId(id))

  return {
    list(): CanvasShape[] {
      return editor.getCurrentPageShapes().map((shape) => describe(editor, shape))
    },

    version(id) {
      const shape = record(id)
      return shape ? JSON.stringify(shape) : null
    },

    editingId() {
      return editor.getEditingShapeId()
    },

    page(name) {
      const found = editor.getPages().find((p) => p.name === name)
      if (found) {
        editor.setCurrentPage(found.id)
        return
      }
      const before = new Set(editor.getPages().map((p) => p.id))
      editor.createPage({ name })
      const made = editor.getPages().find((p) => !before.has(p.id))
      if (made) editor.setCurrentPage(made.id)
    },

    create(a, tag) {
      const id = createShapeId()
      const meta = { by: 'ai', turn: tag.turn }
      // Inside a frame, a shape's x/y are the frame's own; the AI always speaks page coordinates.
      const parent = a.in === undefined ? undefined : record(a.in)
      const at = parent ? editor.getPointInShapeSpace(parent, { x: a.x, y: a.y }) : { x: a.x, y: a.y }
      // Always name the parent: left out, tldraw puts a new shape in whatever frame lies under it.
      const place = { x: at.x, y: at.y, parentId: parent ? parent.id : editor.getCurrentPageId() }
      const geo = GEO[a.kind]
      if (geo) {
        editor.createShape({ id, type: 'geo', ...place, meta,
          props: { geo, w: a.w, h: a.h, color: a.color, richText: toRichText(a.text) } } as never)
      } else if (a.kind === 'note') {
        editor.createShape({ id, type: 'note', ...place, meta,
          props: { color: a.color, richText: toRichText(a.text) } } as never)
      } else if (a.kind === 'frame') {
        editor.createShape({ id, type: 'frame', ...place, meta, props: { w: a.w, h: a.h, name: a.text } } as never)
      } else {
        editor.createShape({ id, type: 'text', ...place, meta,
          props: { color: a.color, richText: toRichText(a.text), w: a.w, autoSize: true } } as never)
      }
      return id
    },

    image(a, tag) {
      const id = createShapeId()
      const assetId = AssetRecordType.createId()
      const parent = a.in === undefined ? undefined : record(a.in)
      const at = parent ? editor.getPointInShapeSpace(parent, { x: a.x, y: a.y }) : { x: a.x, y: a.y }
      editor.createAssets([{ id: assetId, typeName: 'asset', type: 'image', meta: { by: 'ai', turn: tag.turn },
        props: { src: a.src, w: a.w, h: a.h, name: a.name, mimeType: 'image/png', isAnimated: false } }])
      editor.createShape({ id, type: 'image', x: at.x, y: at.y, parentId: parent ? parent.id : editor.getCurrentPageId(),
        meta: { by: 'ai', turn: tag.turn, name: a.name }, props: { assetId, w: a.w, h: a.h, altText: a.name } } as never)
      return id
    },

    connect(from, to, text, color: Color, tag: Tag) {
      const id = createShapeId()
      const a = editor.getShapePageBounds(asId(from))
      const b = editor.getShapePageBounds(asId(to))
      const start = a ? { x: a.center.x, y: a.center.y } : { x: 0, y: 0 }
      const end = b ? { x: b.center.x, y: b.center.y } : { x: start.x + 100, y: start.y }
      editor.createShape({ id, type: 'arrow', x: start.x, y: start.y, meta: { by: 'ai', turn: tag.turn },
        props: { start: { x: 0, y: 0 }, end: { x: end.x - start.x, y: end.y - start.y }, color,
          richText: toRichText(text) } } as never)
      const anchor = { normalizedAnchor: { x: 0.5, y: 0.5 }, isExact: false, isPrecise: false }
      editor.createBindings<TLArrowBinding>([
        { type: 'arrow', fromId: id, toId: asId(from), props: { terminal: 'start', ...anchor } },
        { type: 'arrow', fromId: id, toId: asId(to), props: { terminal: 'end', ...anchor } },
      ])
      return id
    },

    update(id, patch) {
      const shape = record(id)
      if (!shape) return
      const props: Record<string, unknown> = {}
      const has = (k: string): boolean => k in (shape.props as object)
      if (patch.text !== undefined) {
        if (has('richText')) props.richText = toRichText(patch.text)
        else if (has('name')) props.name = patch.text
      }
      if (patch.color !== undefined && has('color')) props.color = patch.color
      if (patch.w !== undefined && has('w')) props.w = patch.w
      if (patch.h !== undefined && has('h')) props.h = patch.h
      editor.updateShape({ id: shape.id, type: shape.type, props } as never)
    },

    move(id, x, y) {
      const shape = record(id)
      if (shape) editor.updateShape({ id: shape.id, type: shape.type, x, y })
    },

    remove(id) {
      editor.deleteShapes([asId(id)])
    },

    transaction(fn) {
      editor.markHistoryStoppingPoint('ai turn')
      editor.run(fn)
    },
  }
}

/** A PNG of the whole page, longest side at most `maxSide` pixels, base64 (no data: prefix); null when empty. */
export async function screenshot(editor: Editor, maxSide = 1024): Promise<string | null> {
  const ids = [...editor.getCurrentPageShapeIds()]
  const bounds = editor.getCurrentPageBounds()
  if (ids.length === 0 || !bounds) return null
  const scale = Math.min(1, maxSide / Math.max(bounds.w + 64, bounds.h + 64, 1))
  const { blob } = await editor.toImage(ids, { format: 'png', scale, pixelRatio: 1, background: true, padding: 32 })
  const bytes = new Uint8Array(await blob.arrayBuffer())
  let binary = ''
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000))
  return btoa(binary)
}

/** The whole page as SVG text, for a project's docs/design/; null when the page is empty. */
export async function svgOf(editor: Editor): Promise<string | null> {
  const ids = [...editor.getCurrentPageShapeIds()]
  if (ids.length === 0) return null
  const result = await editor.getSvgString(ids, { background: true, padding: 32 })
  return result?.svg ?? null
}

export interface BoardExport {
  /** Shapes as the AI is shown them (no versions). */
  shapes: Omit<ReturnType<ReturnType<typeof tldrawPort>['list']>[number], 'version'>[]
  /** A small PNG for the AI to look at (base64). */
  image: string | null
  /** A sharper PNG and the SVG for the project's docs/design/. */
  png: string | null
  svg: string | null
}

/** What the Console's "Start a project" needs from the board (same origin, through window.lawExport). */
export async function exportBoard(editor: Editor): Promise<BoardExport> {
  const shapes = tldrawPort(editor).list().map(({ version: _version, ...rest }) => rest)
  const [image, png, svg] = await Promise.all([screenshot(editor), screenshot(editor, 2400), svgOf(editor)])
  return { shapes, image, png, svg }
}
