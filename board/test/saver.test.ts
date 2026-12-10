import { describe, expect, it } from 'vitest'
import { Saver, type Clock } from '../src/server/saver.js'

class FakeClock implements Clock {
  t = 0
  timers: Array<{ at: number; fn: () => void; id: number }> = []
  private next = 1
  now(): number {
    return this.t
  }
  setTimeout(fn: () => void, ms: number): unknown {
    const id = this.next++
    this.timers.push({ at: this.t + ms, fn, id })
    return id
  }
  clearTimeout(handle: unknown): void {
    this.timers = this.timers.filter((x) => x.id !== handle)
  }
  async advance(ms: number): Promise<void> {
    this.t += ms
    const due = this.timers.filter((x) => x.at <= this.t)
    this.timers = this.timers.filter((x) => x.at > this.t)
    for (const timer of due) timer.fn()
    await new Promise((r) => setImmediate(r))
  }
}

const tick = () => new Promise((r) => setImmediate(r))

describe('Saver', () => {
  it('saves the first change at once and coalesces a burst into one more save', async () => {
    const clock = new FakeClock()
    const saves: boolean[] = []
    const saver = new Saver(async (final) => void saves.push(final), 1000, clock)
    saver.changed()
    await tick()
    for (let i = 0; i < 50; i++) saver.changed()
    await tick()
    expect(saves).toEqual([false])
    await clock.advance(999)
    expect(saves).toEqual([false])
    await clock.advance(1)
    expect(saves).toEqual([false, false])
  })

  it('never saves more than once per interval under constant changes', async () => {
    const clock = new FakeClock()
    const times: number[] = []
    const saver = new Saver(async () => void times.push(clock.now()), 1000, clock)
    for (let ms = 0; ms < 5000; ms += 50) {
      saver.changed()
      await clock.advance(50)
    }
    for (let i = 1; i < times.length; i++) expect(times[i]! - times[i - 1]!).toBeGreaterThanOrEqual(1000)
    expect(times.length).toBeGreaterThanOrEqual(5)
  })

  it('flush writes a pending change now as final and cancels the timer', async () => {
    const clock = new FakeClock()
    const saves: boolean[] = []
    const saver = new Saver(async (final) => void saves.push(final), 1000, clock)
    saver.changed()
    await tick()
    saver.changed()
    await saver.flush()
    expect(saves).toEqual([false, true])
    expect(clock.timers).toHaveLength(0)
    expect(saver.pending).toBe(false)
  })

  it('flush with nothing unsaved writes nothing', async () => {
    const saves: boolean[] = []
    const saver = new Saver(async (final) => void saves.push(final), 1000, new FakeClock())
    await saver.flush()
    expect(saves).toEqual([])
  })

  it('keeps a failed save dirty and retries it on flush', async () => {
    const clock = new FakeClock()
    let fail = true
    const saves: boolean[] = []
    const errors: unknown[] = []
    const saver = new Saver(
      async (final) => {
        if (fail) throw new Error('API down')
        saves.push(final)
      },
      1000,
      clock,
      (e) => errors.push(e),
    )
    saver.changed()
    await tick()
    expect(errors).toHaveLength(1)
    fail = false
    await saver.flush()
    expect(saves).toEqual([true])
  })

  it('a change during a running save is written after it', async () => {
    const clock = new FakeClock()
    let release: () => void = () => undefined
    const saves: number[] = []
    const saver = new Saver(
      () =>
        new Promise<void>((resolve) => {
          saves.push(clock.now())
          release = resolve
        }),
      1000,
      clock,
    )
    saver.changed()
    saver.changed() // arrives while the first save runs
    release()
    await tick()
    await clock.advance(1000)
    release()
    await tick()
    expect(saves).toEqual([0, 1000])
  })

  it('cancel drops a waiting save and unsaved changes', async () => {
    const clock = new FakeClock()
    const saves: boolean[] = []
    const saver = new Saver(async (final) => void saves.push(final), 1000, clock)
    saver.changed()
    await tick()
    saver.changed()
    saver.cancel()
    await clock.advance(5000)
    await saver.flush()
    expect(saves).toEqual([false])
    expect(saver.pending).toBe(false)
  })
})
