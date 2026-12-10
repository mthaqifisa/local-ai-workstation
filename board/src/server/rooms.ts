/**
 * One live sync room per open board. A room loads from the LAW API, saves through a Saver on every change, and
 * saves once more and closes when its last client leaves.
 */
import { TLSocketRoom, type WebSocketMinimal } from '@tldraw/sync-core'
import { applyActions, turnId, type Action, type CanvasShape, type Skipped } from '../shared/actions.js'
import type { BoardStore } from './law.js'
import { roomPort, undoTurn, type RecordStore, type TurnRecord } from './roomPort.js'
import { Saver } from './saver.js'
import { roomSnapshotFromTldr, tldrFromRoomSnapshot } from './tldr.js'

interface Live {
  room: TLSocketRoom
  saver: Saver
}

const MAX_TURNS = 20

export interface TurnResult {
  turn: string
  applied: number
  skipped: Skipped[]
}

export class Rooms {
  private readonly live = new Map<string, Promise<Live>>()
  /** Turns drawn from outside the page (`law draw apply`) per board, newest last, for `undo`. In memory only. */
  private readonly turns = new Map<string, TurnRecord[]>()

  constructor(
    private readonly store: BoardStore,
    private readonly saveIntervalMs = 1000,
  ) {}

  /** Connect a client socket to a board's room, loading the room first if no one has it open. */
  async connect(boardId: string, sessionId: string, socket: WebSocketMinimal): Promise<void> {
    const { room } = await this.open(boardId)
    room.handleSocketConnect({ sessionId, socket })
  }

  /** The board's shapes as the AI is shown them. Opens the room if no one has it open. */
  async shapes(boardId: string): Promise<CanvasShape[]> {
    return this.withRoom(boardId, async ({ room }) => {
      let out: CanvasShape[] = []
      await room.updateStore((store) => {
        out = roomPort(store as unknown as RecordStore).list()
      })
      return out
    })
  }

  /**
   * Draw one turn of checked actions into the live room: everyone with the board open sees it at once, and it is
   * saved like any other change. `seen` holds each shape's version when the caller looked.
   */
  async apply(boardId: string, actions: Action[], seen: Map<string, string>): Promise<TurnResult> {
    return this.withRoom(boardId, async (live) => {
      const turn = turnId()
      let result: TurnResult = { turn, applied: 0, skipped: [] }
      await live.room.updateStore((store) => {
        const port = roomPort(store as unknown as RecordStore)
        result = { turn, ...applyActions(port, actions, seen, { turn }) }
        const record = port.record()
        if (record.before.size) {
          const list = this.turns.get(boardId) ?? []
          list.push(record)
          list.splice(0, Math.max(0, list.length - MAX_TURNS))
          this.turns.set(boardId, list)
        }
      })
      live.saver.changed()
      return result
    })
  }

  /** Take back the last turn drawn from outside the page; null when there is none (or the room was reopened). */
  async undo(boardId: string): Promise<{ turn: string; undone: number; kept: number } | null> {
    return this.withRoom(boardId, async (live) => {
      const last = this.turns.get(boardId)?.pop()
      if (!last) return null
      let out = { undone: 0, kept: 0 }
      await live.room.updateStore((store) => {
        out = undoTurn(store as unknown as RecordStore, last)
      })
      live.saver.changed()
      return { turn: last.turn, ...out }
    })
  }

  /**
   * The board was deleted: close its room without saving again. Open pages are disconnected and, when they
   * reconnect, are told there is no such board.
   */
  async drop(boardId: string): Promise<boolean> {
    this.turns.delete(boardId)
    const entry = this.live.get(boardId)
    if (!entry) return false
    this.live.delete(boardId)
    const { room, saver } = await entry
    saver.cancel()
    room.close()
    return true
  }

  /** Board ids with a room open now. */
  openIds(): string[] {
    return [...this.live.keys()]
  }

  /** Save every open room (server shutdown). */
  async flushAll(): Promise<void> {
    await Promise.all([...this.live.values()].map(async (p) => (await p).saver.flush()))
  }

  /** Run `fn` on the board's room, and close the room again afterwards if no one has it open. */
  private async withRoom<T>(boardId: string, fn: (live: Live) => Promise<T>): Promise<T> {
    const live = await this.open(boardId)
    try {
      return await fn(live)
    } finally {
      if (live.room.getNumActiveSessions() === 0) await this.close(boardId)
    }
  }

  private open(boardId: string): Promise<Live> {
    const existing = this.live.get(boardId)
    if (existing) return existing
    const loading = this.load(boardId)
    this.live.set(boardId, loading)
    loading.catch(() => this.live.delete(boardId))
    return loading
  }

  private async load(boardId: string): Promise<Live> {
    const file = await this.store.load(boardId)
    let saver: Saver | null = null
    const room: TLSocketRoom = new TLSocketRoom({
      initialSnapshot: file ? roomSnapshotFromTldr(file) : undefined,
      onDataChange: () => saver?.changed(),
      onSessionRemoved: (_room, args) => {
        if (args.numSessionsRemaining === 0) void this.close(boardId)
      },
    })
    saver = new Saver(
      (final) => this.store.save(boardId, tldrFromRoomSnapshot(room.getCurrentSnapshot()), final),
      this.saveIntervalMs,
    )
    if (!file) saver.changed() // a new board: write its first file now, so it exists on disk
    return { room, saver }
  }

  private async close(boardId: string): Promise<void> {
    const entry = this.live.get(boardId)
    if (!entry) return
    const { room, saver } = await entry
    if (room.getNumActiveSessions() > 0) return
    await saver.flush()
    if (room.getNumActiveSessions() > 0) return // someone joined while the last save ran
    room.close()
    this.live.delete(boardId)
  }
}
