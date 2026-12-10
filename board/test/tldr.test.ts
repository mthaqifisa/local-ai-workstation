import { describe, expect, it } from 'vitest'
import { isBoardId, parseTldr, roomSnapshotFromTldr, tldrFromRoomSnapshot, type TldrFile } from '../src/server/tldr.js'

const file: TldrFile = {
  tldrawFileFormatVersion: 1,
  schema: { schemaVersion: 2, sequences: { 'com.tldraw.shape': 4 } },
  records: [
    { id: 'shape:b', typeName: 'shape', x: 1 },
    { id: 'document:document', typeName: 'document' },
  ],
}

describe('tldr conversion', () => {
  it('round-trips a file through a room snapshot with records in a stable order', () => {
    const snap = roomSnapshotFromTldr(file)
    expect(snap.documents.every((d) => d.lastChangedClock === 0)).toBe(true)
    const back = tldrFromRoomSnapshot(snap)
    expect(back.schema).toEqual(file.schema)
    expect(back.records.map((r) => r.id)).toEqual(['document:document', 'shape:b'])
    expect(tldrFromRoomSnapshot(roomSnapshotFromTldr(back))).toEqual(back)
  })

  it('rejects documents that are not tldraw files', () => {
    expect(() => parseTldr(null)).toThrow(/JSON object/)
    expect(() => parseTldr({ ...file, tldrawFileFormatVersion: 99 })).toThrow(/FormatVersion/)
    expect(() => parseTldr({ ...file, schema: undefined })).toThrow(/schema/)
    expect(() => parseTldr({ ...file, records: {} })).toThrow(/records/)
    expect(() => parseTldr({ ...file, records: [{ id: 1 }] })).toThrow(/id or typeName/)
    expect(parseTldr(JSON.parse(JSON.stringify(file)))).toEqual(file)
  })

  it('a snapshot without schema cannot become a file', () => {
    expect(() => tldrFromRoomSnapshot({ documents: [] })).toThrow(/schema/)
  })

  it('accepts only LAW board ids', () => {
    expect(isBoardId('login-flow-3f2a')).toBe(true)
    for (const bad of ['', '../etc', 'A', '-x', 'a'.repeat(65), 'a/b', 'a b']) expect(isBoardId(bad)).toBe(false)
  })
})
