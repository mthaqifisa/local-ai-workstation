// The board page's calls to LAW for the board AI (through law-board's /law/* proxy to the API's /draw/*).
import type { Action } from '../shared/actions.js'
import { lawFetch } from './base'

export interface Provider {
  id: string
  label: string
  cloud: boolean
  ready: boolean
  key: string | null
  model: string | null
  key_page: string | null
  setup?: string[]
}

export interface Said {
  who: 'owner' | 'ai'
  text: string
}

export interface TurnResult {
  say?: string
  actions?: Action[]
  rejected?: { action: unknown; reason: string }[]
  provider: string
  cloud_calls?: number
  error?: string
  error_kind?: string
  offer_local?: boolean
}

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let detail = `${res.status}`
    try {
      detail = ((await res.json()) as { detail?: string }).detail ?? detail
    } catch {
      // not JSON: keep the status
    }
    throw new Error(detail)
  }
  return (await res.json()) as T
}

export async function providers(): Promise<Provider[]> {
  return (await json<{ providers: Provider[] }>(await lawFetch('ai'))).providers
}

export async function boardAi(boardId: string): Promise<{ ai: string; cloud_calls: number }> {
  return json(await lawFetch(`boards/${boardId}`))
}

export async function setBoardAi(boardId: string, ai: string): Promise<void> {
  await json(await lawFetch(`boards/${boardId}`, {
    method: 'PATCH', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ ai }),
  }))
}

export interface TurnInput {
  words: string
  shapes: unknown[]
  /** The page the owner is on, and the other pages with their shapes. */
  page?: string
  pages?: { name: string; shapes: unknown[] }[]
  history: Said[]
  image: string | null
}

const sleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms))

/** Queue a turn; returns its job id (keep it: a reloaded page picks the answer up with waitTurn). */
export async function startTurn(boardId: string, input: TurnInput): Promise<string> {
  const { job } = await json<{ job: string }>(await lawFetch(`boards/${boardId}/turn`, {
    method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(input),
  }))
  return job
}

/** Wait for a queued turn (polling); `onWait` reports while the job is queued behind other work. */
export async function waitTurn(job: string, onWait: (queued: boolean) => void, pollMs = 700): Promise<TurnResult> {
  for (;;) {
    await sleep(pollMs)
    const turn = await json<{ status: string; result: TurnResult | null; error: string | null }>(
      await lawFetch(`turns/${job}`))
    if (turn.status === 'done' && turn.result) return turn.result
    if (turn.status === 'failed' || turn.status === 'cancelled' || turn.status === 'dead') {
      throw new Error(turn.error ?? `the AI turn ${turn.status}`)
    }
    onWait(turn.status === 'queued')
  }
}
