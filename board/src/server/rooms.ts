/**
 * One live sync room per open board. A room loads from the LAW API, saves through a Saver on every change, and
 * saves once more and closes when its last client leaves.
 */
import { TLSocketRoom, type WebSocketMinimal } from '@tldraw/sync-core'
import type { BoardStore } from './law.js'
import { Saver } from './saver.js'
import { roomSnapshotFromTldr, tldrFromRoomSnapshot } from './tldr.js'

interface Live {
  room: TLSocketRoom
  saver: Saver
}

export class Rooms {
  private readonly live = new Map<string, Promise<Live>>()

  constructor(
    private readonly store: BoardStore,
    private readonly saveIntervalMs = 1000,
  ) {}

  /** Connect a client socket to a board's room, loading the room first if no one has it open. */
  async connect(boardId: string, sessionId: string, socket: WebSocketMinimal): Promise<void> {
    const { room } = await this.open(boardId)
    room.handleSocketConnect({ sessionId, socket })
  }

  /** Board ids with a room open now. */
  openIds(): string[] {
    return [...this.live.keys()]
  }

  /** Save every open room (server shutdown). */
  async flushAll(): Promise<void> {
    await Promise.all([...this.live.values()].map(async (p) => (await p).saver.flush()))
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
