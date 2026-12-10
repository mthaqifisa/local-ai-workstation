// Audio helpers for push-to-talk with no browser APIs, so the Node tests can check them (ADR-0037).

export const SPEECH_RATE = 16000

/** Why the mic cannot be used on this page, or null when it can. */
export function micProblem(env: { isSecureContext: boolean; hasMediaDevices: boolean; hasRecorder: boolean }):
  string | null {
  if (!env.isSecureContext) {
    return 'The mic needs a secure page: open the board on this Mac (localhost) or through its HTTPS link.'
  }
  if (!env.hasMediaDevices || !env.hasRecorder) return 'This browser cannot record audio.'
  return null
}

/** Average all channels into one. */
export function mixDown(channels: Float32Array[]): Float32Array {
  const first = channels[0]
  if (!first) return new Float32Array(0)
  if (channels.length === 1) return first
  const out = new Float32Array(first.length)
  for (const channel of channels) for (let i = 0; i < out.length; i++) out[i]! += (channel[i] ?? 0) / channels.length
  return out
}

/** Resample by linear interpolation (speech only needs 16 kHz). */
export function resample(input: Float32Array, from: number, to: number): Float32Array {
  if (from === to || input.length === 0) return input
  const out = new Float32Array(Math.max(1, Math.round((input.length * to) / from)))
  const step = from / to
  for (let i = 0; i < out.length; i++) {
    const pos = i * step
    const left = Math.floor(pos)
    const frac = pos - left
    const a = input[left] ?? 0
    const b = input[Math.min(left + 1, input.length - 1)] ?? a
    out[i] = a + (b - a) * frac
  }
  return out
}

/** A 16-bit PCM mono WAV file. */
export function encodeWav(samples: Float32Array, rate: number): ArrayBuffer {
  const buffer = new ArrayBuffer(44 + samples.length * 2)
  const view = new DataView(buffer)
  const text = (at: number, s: string): void => {
    for (let i = 0; i < s.length; i++) view.setUint8(at + i, s.charCodeAt(i))
  }
  text(0, 'RIFF')
  view.setUint32(4, 36 + samples.length * 2, true)
  text(8, 'WAVE')
  text(12, 'fmt ')
  view.setUint32(16, 16, true) // fmt chunk size
  view.setUint16(20, 1, true) // PCM
  view.setUint16(22, 1, true) // mono
  view.setUint32(24, rate, true)
  view.setUint32(28, rate * 2, true) // bytes per second
  view.setUint16(32, 2, true) // block align
  view.setUint16(34, 16, true) // bits per sample
  text(36, 'data')
  view.setUint32(40, samples.length * 2, true)
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i] ?? 0))
    view.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true)
  }
  return buffer
}
