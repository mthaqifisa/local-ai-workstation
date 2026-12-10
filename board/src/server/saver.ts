/**
 * Coalesces a room's changes into at most one save per interval (R6): the first change saves at once, later
 * changes inside the window wait for its end and are written together. `flush` writes now (last client left).
 */
export type SaveFn = (final: boolean) => Promise<void>

export interface Clock {
  now(): number
  setTimeout(fn: () => void, ms: number): unknown
  clearTimeout(handle: unknown): void
}

export const realClock: Clock = {
  now: () => Date.now(),
  setTimeout: (fn, ms) => setTimeout(fn, ms),
  clearTimeout: (handle) => clearTimeout(handle as ReturnType<typeof setTimeout>),
}

export class Saver {
  private lastStart = -Infinity
  private timer: unknown = null
  private running: Promise<void> | null = null
  private dirty = false

  constructor(
    private readonly save: SaveFn,
    private readonly intervalMs = 1000,
    private readonly clock: Clock = realClock,
    private readonly onError: (error: unknown) => void = (error) => console.error('board save failed', error),
  ) {}

  /** A change happened: save now if the last save started over an interval ago, else at the window's end. */
  changed(): void {
    this.dirty = true
    if (this.timer !== null || this.running) return
    const wait = this.lastStart + this.intervalMs - this.clock.now()
    if (wait <= 0) {
      void this.run(false)
    } else {
      this.timer = this.clock.setTimeout(() => {
        this.timer = null
        void this.run(false)
      }, wait)
    }
  }

  /** Write any unsaved change now and wait for it (the last client left, or the server stops). */
  async flush(): Promise<void> {
    if (this.timer !== null) {
      this.clock.clearTimeout(this.timer)
      this.timer = null
    }
    if (this.running) await this.running
    if (this.dirty) await this.run(true)
  }

  /** Forget unsaved changes and any planned save (the board was deleted). A save already running finishes. */
  cancel(): void {
    if (this.timer !== null) {
      this.clock.clearTimeout(this.timer)
      this.timer = null
    }
    this.dirty = false
  }

  get pending(): boolean {
    return this.dirty || this.timer !== null || this.running !== null
  }

  private async run(final: boolean): Promise<void> {
    this.dirty = false
    this.lastStart = this.clock.now()
    const job = this.save(final).catch((error: unknown) => {
      this.dirty = true // keep the change: the next change or flush retries it
      this.onError(error)
    })
    this.running = job
    try {
      await job
    } finally {
      this.running = null
    }
    if (this.dirty && !final) this.changed() // changes arrived while saving
  }
}
