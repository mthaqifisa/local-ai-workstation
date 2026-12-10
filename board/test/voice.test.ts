import { describe, expect, it } from 'vitest'
import { encodeWav, micProblem, mixDown, resample, SPEECH_RATE } from '../src/client/wav.js'

describe('voice', () => {
  it('encodes 16-bit mono PCM WAV that Whisper reads', () => {
    const wav = new DataView(encodeWav(new Float32Array([0, 1, -1, 2]), SPEECH_RATE))
    const text = (at: number, n: number) => String.fromCharCode(...Array.from({ length: n }, (_, i) => wav.getUint8(at + i)))
    expect([text(0, 4), text(8, 4), text(12, 4), text(36, 4)]).toEqual(['RIFF', 'WAVE', 'fmt ', 'data'])
    expect(wav.getUint16(22, true)).toBe(1) // mono
    expect(wav.getUint32(24, true)).toBe(16000)
    expect(wav.getUint16(34, true)).toBe(16)
    expect(wav.getUint32(40, true)).toBe(8)
    expect([0, 1, 2, 3].map((i) => wav.getInt16(44 + i * 2, true))).toEqual([0, 32767, -32768, 32767]) // clipped
  })

  it('mixes channels down and resamples to 16 kHz', () => {
    expect(Array.from(mixDown([new Float32Array([1, 0]), new Float32Array([0, 1])]))).toEqual([0.5, 0.5])
    const second = new Float32Array(48000).map((_, i) => Math.sin(i / 10))
    const out = resample(second, 48000, 16000)
    expect(out.length).toBe(16000)
    expect(out[100]).toBeCloseTo(second[300]!, 5)
    expect(resample(second, 16000, 16000)).toBe(second)
  })

  it('explains when the mic cannot work', () => {
    expect(micProblem({ isSecureContext: false, hasMediaDevices: false, hasRecorder: true })).toMatch(/secure page/)
    expect(micProblem({ isSecureContext: true, hasMediaDevices: true, hasRecorder: false })).toMatch(/cannot record/)
    expect(micProblem({ isSecureContext: true, hasMediaDevices: true, hasRecorder: true })).toBeNull()
  })
})
