// Where the page is served from, so its calls work directly on law-board and through the LAW API (ADR-0037).

/**
 * Where the board server's routes are, seen from this page: '' when it is opened from the board server itself
 * (/b/<id>), '/draw-board' when it comes through the LAW API (/draw-board/b/<id>, e.g. over a tunnel).
 */
export function basePath(pathname: string): string {
  return pathname.replace(/\/b\/[^/]*\/?$/, '')
}

export function pageBase(): string {
  // globalThis: this module is also type-checked with the Node tests, where there is no DOM.
  return basePath((globalThis as unknown as { location: { pathname: string } }).location.pathname)
}

/**
 * fetch() for the page's /law/* calls, with a time limit. A tunnel or port forward can hold a request without ever
 * answering, so a read (GET) that gets no answer in time is sent again; a write is sent once (no double turns).
 */
export async function lawFetch(path: string, init: RequestInit = {}, opts: { timeoutMs?: number; tries?: number } = {})
  : Promise<Response> {
  const read = (init.method ?? 'GET').toUpperCase() === 'GET'
  const tries = opts.tries ?? (read ? 4 : 1)
  const timeoutMs = opts.timeoutMs ?? (read ? 5000 : 30000)
  let last: unknown = null
  for (let attempt = 0; attempt < tries; attempt++) {
    const abort = new AbortController()
    const timer = setTimeout(() => abort.abort(), timeoutMs)
    try {
      return await fetch(`${pageBase()}/law/${path}`, { ...init, signal: abort.signal, cache: 'no-store' })
    } catch (error) {
      last = error
    } finally {
      clearTimeout(timer)
    }
  }
  throw new Error(`LAW did not answer (${String(last)})`)
}
