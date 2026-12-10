/**
 * law-board: serves the tldraw editor page, runs the @tldraw/sync rooms (based on tldraw's Node simple-server
 * example) and forwards the page's `/law/*` calls to the LAW API's `/draw/*` routes, so the page talks to one
 * origin (Safari grants the microphone per origin, and no CORS is needed).
 */
import fastifyStatic from '@fastify/static'
import websocketPlugin from '@fastify/websocket'
import fastify, { type FastifyInstance, type FastifyReply } from 'fastify'
import { existsSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import type { RawData } from 'ws'
import type { Action } from '../shared/actions.js'
import { LawApi, UnknownBoard, type BoardStore } from './law.js'
import { Rooms } from './rooms.js'
import { isBoardId } from './tldr.js'

const HOP_BY_HOP = new Set(['connection', 'keep-alive', 'transfer-encoding', 'upgrade', 'host', 'content-length'])

export interface ServerOptions {
  lawApi: string
  store?: BoardStore
  clientDir?: string
  fetchFn?: typeof fetch
}

export function buildServer(opts: ServerOptions): { app: FastifyInstance; rooms: Rooms } {
  const fetchFn = opts.fetchFn ?? fetch
  const rooms = new Rooms(opts.store ?? new LawApi(opts.lawApi, fetchFn))
  const app = fastify({ logger: false, bodyLimit: 64 * 1024 * 1024 })

  app.get('/healthz', async () => ({ ok: true, rooms: rooms.openIds().length }))

  // Turns drawn from outside the page. The LAW API checks the actions first (law/draw/actions.py) and is the only
  // caller: `law draw apply` -> POST /draw/boards/{id}/actions -> here (ADR-0037).
  const roomCall = async <T>(boardId: string, reply: FastifyReply, fn: () => Promise<T>): Promise<T | undefined> => {
    if (!isBoardId(boardId)) {
      reply.code(404).send({ detail: 'no such board' })
      return undefined
    }
    try {
      return await fn()
    } catch (error) {
      if (error instanceof UnknownBoard) reply.code(404).send({ detail: 'no such board' })
      else reply.code(500).send({ detail: error instanceof Error ? error.message : String(error) })
      return undefined
    }
  }
  app.get('/rooms/:boardId/shapes', async (req, reply) => {
    const { boardId } = req.params as { boardId: string }
    const shapes = await roomCall(boardId, reply, () => rooms.shapes(boardId))
    return shapes === undefined ? reply : { shapes }
  })
  app.post('/rooms/:boardId/actions', async (req, reply) => {
    const { boardId } = req.params as { boardId: string }
    const body = req.body as { actions?: unknown; seen?: unknown } | undefined
    if (!body || !Array.isArray(body.actions) || (body.seen !== undefined && typeof body.seen !== 'object')) {
      return reply.code(400).send({ detail: 'expected {actions: [...], seen: {id: version}}' })
    }
    const seen = new Map(Object.entries((body.seen ?? {}) as Record<string, string>))
    const result = await roomCall(boardId, reply, () => rooms.apply(boardId, body.actions as Action[], seen))
    return result === undefined ? reply : result
  })
  app.post('/rooms/:boardId/drop', async (req, reply) => {
    const { boardId } = req.params as { boardId: string }
    if (!isBoardId(boardId)) return reply.code(404).send({ detail: 'no such board' })
    return { dropped: await rooms.drop(boardId) }
  })
  app.post('/rooms/:boardId/undo', async (req, reply) => {
    const { boardId } = req.params as { boardId: string }
    const result = await roomCall(boardId, reply, () => rooms.undo(boardId))
    if (result === undefined) return reply
    return result ?? reply.code(409).send({ detail: 'nothing to undo: no turn from outside the page since the board server started' })
  })

  void app.register(websocketPlugin)
  void app.register(async (scope) => {
    scope.get('/connect/:boardId', { websocket: true }, (socket, req) => {
      const { boardId } = req.params as { boardId: string }
      const sessionId = String((req.query as Record<string, unknown>)['sessionId'] ?? '')
      if (!isBoardId(boardId) || !sessionId) {
        socket.close(4400, 'bad board or session id')
        return
      }
      // Messages that arrive while the room loads are kept and replayed (as in tldraw's example).
      const early: RawData[] = []
      const collect = (message: RawData): void => {
        early.push(message)
      }
      socket.on('message', collect)
      rooms.connect(boardId, sessionId, socket).then(
        () => {
          socket.off('message', collect)
          for (const message of early) socket.emit('message', message)
        },
        (error: unknown) => {
          socket.off('message', collect)
          const unknown = error instanceof UnknownBoard
          if (!unknown) console.error('board load failed', boardId, error)
          socket.close(unknown ? 4404 : 4500, unknown ? 'no such board' : 'board could not be loaded')
        },
      )
    })
  })

  // Same-origin bridge to the LAW API for the page: /law/<rest> -> <LAW API>/draw/<rest>.
  void app.register(async (scope) => {
    scope.removeAllContentTypeParsers()
    scope.addContentTypeParser('*', { parseAs: 'buffer' }, (_req, body, done) => done(null, body))
    scope.all('/law/*', async (req, reply) => {
      const rest = (req.params as Record<string, string>)['*'] ?? ''
      const query = req.url.includes('?') ? req.url.slice(req.url.indexOf('?')) : ''
      const headers: Record<string, string> = {}
      for (const [key, value] of Object.entries(req.headers)) {
        if (typeof value === 'string' && !HOP_BY_HOP.has(key)) headers[key] = value
      }
      const hasBody = req.method !== 'GET' && req.method !== 'HEAD' && Buffer.isBuffer(req.body)
      let res: Response
      try {
        res = await fetchFn(`${opts.lawApi}/draw/${rest}${query}`, {
          method: req.method,
          headers,
          body: hasBody ? new Uint8Array(req.body as Buffer) : undefined,
        })
      } catch {
        return reply.code(502).send({ detail: 'LAW API unreachable' })
      }
      reply.code(res.status)
      const type = res.headers.get('content-type')
      if (type) reply.header('content-type', type)
      return reply.send(Buffer.from(await res.arrayBuffer()))
    })
  })

  const clientDir = opts.clientDir
  if (clientDir && existsSync(clientDir)) {
    void app.register(fastifyStatic, { root: clientDir, prefix: '/', index: false })
    // The page's asset URLs are relative (./assets/...), so from /b/<id> they arrive as /b/assets/...
    void app.register(fastifyStatic, { root: clientDir, prefix: '/b/', index: false, decorateReply: false })
    // Every board page is the same single-page app; it reads the board id from the path.
    app.get('/', (_req, reply) => reply.sendFile('index.html'))
    app.get('/b/:boardId', (req, reply) => {
      const { boardId } = req.params as { boardId: string }
      if (!isBoardId(boardId)) return reply.code(404).send({ detail: 'no such board' })
      return reply.sendFile('index.html')
    })
  }
  return { app, rooms }
}

async function main(): Promise<void> {
  const port = Number(process.env['PORT'] ?? 3020)
  const lawApi = process.env['LAW_API'] ?? 'http://host.lima.internal:8100'
  const here = dirname(fileURLToPath(import.meta.url))
  const { app, rooms } = buildServer({ lawApi, clientDir: join(here, '..', 'client') })
  const stop = async (): Promise<void> => {
    await rooms.flushAll() // a container stop must not lose the last second of drawing
    await app.close()
    process.exit(0)
  }
  process.on('SIGTERM', () => void stop())
  process.on('SIGINT', () => void stop())
  await app.listen({ host: '0.0.0.0', port })
  console.log(`law-board listening on :${port}, LAW API ${lawApi}`)
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  void main()
}
