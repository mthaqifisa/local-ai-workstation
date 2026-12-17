// A board turn the page is waiting for, kept in sessionStorage so a reload can still draw its answer.

/** A turn this page sent and has not drawn yet, kept across a reload (an iPad tab reloads in the background, and
 * a turn that thinks first takes minutes). */
export interface Pending {
  job: string
  said: string
  seen: [string, string][]
  at: number
}

const PENDING_MAX_MS = 30 * 60 * 1000

export function savePending(boardId: string, pending: Pending, store: Storage = sessionStorage): void {
  try {
    store.setItem(`law.draw.pending.${boardId}`, JSON.stringify(pending))
  } catch {
    // storage full or blocked: the turn still draws if the page stays open
  }
}

export function takePending(boardId: string, now = Date.now(), store: Storage = sessionStorage): Pending | null {
  const raw = store.getItem(`law.draw.pending.${boardId}`)
  if (!raw) return null
  try {
    const p = JSON.parse(raw) as Pending
    return typeof p.job === 'string' && now - p.at < PENDING_MAX_MS ? p : null
  } catch {
    return null
  }
}

export function clearPending(boardId: string, store: Storage = sessionStorage): void {
  store.removeItem(`law.draw.pending.${boardId}`)
}
