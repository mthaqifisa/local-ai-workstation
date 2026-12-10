/**
 * The LAW API, which owns board files (R5): the container never writes them. Reached from the Docker VM at
 * host.lima.internal.
 */
import { parseTldr, type TldrFile } from './tldr.js'

export interface BoardStore {
  /** The board's saved file, or null for a new board that has never been saved. Throws if the board is unknown. */
  load(boardId: string): Promise<TldrFile | null>
  save(boardId: string, file: TldrFile, final: boolean): Promise<void>
}

export class UnknownBoard extends Error {}

export class LawApi implements BoardStore {
  constructor(
    private readonly base: string,
    private readonly fetchFn: typeof fetch = fetch,
  ) {}

  async load(boardId: string): Promise<TldrFile | null> {
    const res = await this.fetchFn(`${this.base}/draw/boards/${boardId}/file`)
    if (res.status === 404) throw new UnknownBoard(`no board ${boardId}`)
    if (res.status === 204) return null
    if (!res.ok) throw new Error(`LAW API ${res.status} loading board ${boardId}: ${await res.text()}`)
    return parseTldr(await res.json())
  }

  async save(boardId: string, file: TldrFile, final: boolean): Promise<void> {
    const res = await this.fetchFn(`${this.base}/draw/boards/${boardId}/file?final=${final ? 1 : 0}`, {
      method: 'PUT',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(file),
    })
    if (!res.ok) throw new Error(`LAW API ${res.status} saving board ${boardId}: ${await res.text()}`)
  }
}
