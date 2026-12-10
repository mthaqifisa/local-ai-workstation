/**
 * Conversion between tldraw's `.tldr` file format and a sync room snapshot.
 *
 * A `.tldr` file is `{tldrawFileFormatVersion, schema, records}`: the same shape tldraw.com saves, so a board LAW
 * writes opens on tldraw.com and the other way round. A room snapshot keeps each record with the clock it last
 * changed at; a loaded file starts every record at clock 0.
 */
import type { RoomSnapshot } from '@tldraw/sync-core'

type RoomDocument = RoomSnapshot['documents'][number]

export const TLDR_FORMAT_VERSION = 1

export interface TldrFile {
  tldrawFileFormatVersion: number
  schema: NonNullable<RoomSnapshot['schema']>
  records: Array<Record<string, unknown> & { id: string; typeName: string }>
}

/** Parse and check a `.tldr` document; throws with a reason when it is not one. */
export function parseTldr(value: unknown): TldrFile {
  if (typeof value !== 'object' || value === null) throw new Error('board file is not a JSON object')
  const file = value as Partial<TldrFile>
  if (typeof file.tldrawFileFormatVersion !== 'number' || file.tldrawFileFormatVersion > TLDR_FORMAT_VERSION) {
    throw new Error('board file has an unknown tldrawFileFormatVersion')
  }
  if (typeof file.schema !== 'object' || file.schema === null) throw new Error('board file has no schema')
  if (!Array.isArray(file.records)) throw new Error('board file has no records list')
  for (const record of file.records) {
    if (typeof record?.id !== 'string' || typeof record?.typeName !== 'string') {
      throw new Error('board file has a record without id or typeName')
    }
  }
  return file as TldrFile
}

export function roomSnapshotFromTldr(file: TldrFile): RoomSnapshot {
  return {
    clock: 0,
    documentClock: 0,
    documents: file.records.map((state) => ({ state: state as unknown as RoomDocument['state'], lastChangedClock: 0 })),
    schema: file.schema,
  }
}

export function tldrFromRoomSnapshot(snapshot: RoomSnapshot): TldrFile {
  if (!snapshot.schema) throw new Error('room snapshot has no schema')
  const records = snapshot.documents
    .map((doc) => doc.state as unknown as TldrFile['records'][number])
    .sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0)) // stable order: unchanged boards give identical files
  return { tldrawFileFormatVersion: TLDR_FORMAT_VERSION, schema: snapshot.schema, records }
}

/** Board ids are made by the LAW API: lowercase letters, digits and dashes. Anything else is refused. */
export const BOARD_ID = /^[a-z0-9][a-z0-9-]{0,63}$/

export function isBoardId(value: string): boolean {
  return BOARD_ID.test(value)
}
