// Voice at the board (ADR-0037): push-to-talk is recorded in the browser and sent to LAW as a 16 kHz mono WAV, which
// Whisper transcribes on the Mac (`stt` job); the AI's answer is read aloud by Kokoro (`tts` job). Nothing leaves
// the Mac, whichever AI draws.
import { lawFetch } from './base'
import { encodeWav, mixDown, resample, SPEECH_RATE } from './wav'

export { micProblem } from './wav'

/** Push-to-talk: `start` on press, `stop` on release gives the WAV (null when nothing was heard). */
export class Recorder {
  private stream: MediaStream | null = null
  private recorder: MediaRecorder | null = null
  private chunks: Blob[] = []

  async start(): Promise<void> {
    this.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } })
    this.chunks = []
    this.recorder = new MediaRecorder(this.stream)
    this.recorder.ondataavailable = (e) => {
      if (e.data.size) this.chunks.push(e.data)
    }
    this.recorder.start()
  }

  async stop(): Promise<ArrayBuffer | null> {
    const recorder = this.recorder
    if (!recorder) return null
    const done = new Promise<void>((resolve) => {
      recorder.onstop = () => resolve()
    })
    recorder.stop()
    await done
    for (const track of this.stream?.getTracks() ?? []) track.stop()
    this.recorder = null
    this.stream = null
    const blob = new Blob(this.chunks, { type: recorder.mimeType })
    if (!blob.size) return null
    // Decode whatever the browser recorded (webm/opus, mp4/aac) and re-encode as the WAV Whisper is given.
    const context = new AudioContext()
    try {
      const audio = await context.decodeAudioData(await blob.arrayBuffer())
      if (audio.duration < 0.3) return null
      const channels = Array.from({ length: audio.numberOfChannels }, (_, i) => audio.getChannelData(i))
      return encodeWav(resample(mixDown(channels), audio.sampleRate, SPEECH_RATE), SPEECH_RATE)
    } finally {
      void context.close()
    }
  }
}

const sleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms))

async function waitFor(job: string, pollMs: number): Promise<{ text?: string; audio?: string }> {
  for (;;) {
    await sleep(pollMs)
    const res = await lawFetch(`voice/${job}`)
    if (!res.ok) throw new Error(`LAW answered ${res.status}`)
    const v = (await res.json()) as { status: string; error: string | null; text?: string; audio?: string }
    if (v.status === 'done') return v
    if (['failed', 'cancelled', 'dead'].includes(v.status)) throw new Error(v.error ?? `the voice job ${v.status}`)
  }
}

/** What the owner said, transcribed on the Mac. */
export async function transcribe(boardId: string, wav: ArrayBuffer, pollMs = 400): Promise<string> {
  // A tunnel can drop a request without an answer. Sending the recording twice at worst transcribes it twice.
  const res = await lawFetch(`boards/${boardId}/listen`, {
    method: 'POST', headers: { 'content-type': 'audio/wav' }, body: wav,
  }, { tries: 2, timeoutMs: 20000 })
  if (!res.ok) throw new Error(`LAW did not take the recording (${res.status})`)
  const { job } = (await res.json()) as { job: string }
  return ((await waitFor(job, pollMs)).text ?? '').trim()
}

/** The URL of the AI's answer read aloud, made on the Mac. */
export async function speech(boardId: string, text: string, pollMs = 400): Promise<string> {
  // Safe to send again (it only makes audio), so a request the tunnel dropped is retried.
  const res = await lawFetch(`boards/${boardId}/speak`, {
    method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ text }),
  }, { tries: 3, timeoutMs: 10000 })
  if (!res.ok) throw new Error(`LAW could not read the answer aloud (${res.status})`)
  const { job } = (await res.json()) as { job: string }
  const { audio } = await waitFor(job, pollMs)
  if (!audio) throw new Error('no audio came back')
  // Fetched by the page and played from memory: on iOS the audio element's own request to a private tunnel goes
  // without the sign-in cookie and gets the sign-in page back ("The operation is not supported").
  const file = await lawFetch(audio, {}, { timeoutMs: 20000 })
  if (!file.ok) throw new Error(`LAW did not send the audio (${file.status})`)
  const blob = await file.blob()
  if (!blob.type.startsWith('audio/')) throw new Error('the answer came back as something other than audio')
  return URL.createObjectURL(blob)
}

/**
 * Safari plays sound only from a user gesture. The answer arrives seconds after the press, so one audio element is
 * unlocked during the press (a silent play) and reused for the answer.
 */
export class Speaker {
  private readonly element: HTMLAudioElement = new Audio()

  unlock(): void {
    this.element.src = SILENT_WAV
    void this.element.play().catch(() => undefined)
  }

  private last: string | null = null

  async play(url: string): Promise<void> {
    if (this.last) URL.revokeObjectURL(this.last) // the previous answer's audio, kept in memory until now
    this.last = url.startsWith('blob:') ? url : null
    this.element.src = url
    await this.element.play()
  }

  stop(): void {
    this.element.pause()
  }
}

const SILENT_WAV = `data:audio/wav;base64,${btoa(String.fromCharCode(...new Uint8Array(encodeWav(new Float32Array(160),
  SPEECH_RATE))))}`
