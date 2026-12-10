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

/**
 * tldraw renders on an HTTPS page that is not this machine (a tunnel, port forward or the iPad's HTTPS address)
 * only with a licence key for that address (ADR-0037 §2). Say so instead of leaving a blank page.
 */
export function needsLicence(loc: { protocol: string; hostname: string }, licenseKey: string | undefined): boolean {
  const host = loc.hostname.toLowerCase().replace(/^\[|\]$/g, '')
  const loopback = host === 'localhost' || host === '::1' || /^127(?:\.\d{1,3}){3}$/.test(host)
  return loc.protocol === 'https:' && !loopback && !licenseKey
}

/** The addresses a tldraw key covers (key = prefix/base64 JSON.signature; the JSON's second item); [] if unreadable. */
export function licenceHosts(key: string): string[] {
  try {
    const data = key.split('.')[0]?.split('/')[1] ?? ''
    const decoded: unknown = JSON.parse(atob(data))
    if (!Array.isArray(decoded) || !Array.isArray(decoded[1])) return []
    return (decoded[1] as unknown[]).filter((h): h is string => typeof h === 'string').map((h) => h.trim().toLowerCase())
  } catch {
    return []
  }
}

/** tldraw's own host rule: exact, with or without www., '*', or a glob such as *.my-mac.local (www. counts). */
export function hostMatches(hostname: string, pattern: string): boolean {
  const host = hostname.toLowerCase()
  if (pattern === '*' || pattern === host || `www.${pattern}` === host || pattern === `www.${host}`) return true
  if (!pattern.includes('*')) return false
  const glob = new RegExp(`${pattern.replace(/\./g, '\\.').replace(/\*/g, '.*?')}$`)
  return glob.test(host) || glob.test(`www.${host}`)
}

/** Of the owner's keys, the one that covers this address (each key is issued for its own addresses). */
export function keyFor(hostname: string, keys: readonly string[]): string | undefined {
  return keys.find((key) => licenceHosts(key).some((pattern) => hostMatches(hostname, pattern)))
}
