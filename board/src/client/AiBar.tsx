// The board AI bar: pick who draws with you (local by default), ask, and see the answer (ADR-0037).
import { useEffect, useRef, useState, type CSSProperties, type FormEvent } from 'react'
import type { Editor } from 'tldraw'
import { applyActions, turnId } from '../shared/actions.js'
import { boardAi, providers as loadProviders, runTurn, setBoardAi, type Provider, type Said } from './ai'
import { screenshot, tldrawPort } from './tldrawPort'
import { micProblem, Recorder, Speaker, speech, transcribe } from './voice'

const bar: CSSProperties = {
  position: 'absolute', top: 8, left: '50%', transform: 'translateX(-50%)', zIndex: 300, width: 'min(560px, 70vw)',
  font: '14px system-ui, sans-serif', background: 'var(--color-panel, #fff)', color: 'var(--color-text, #111)',
  borderRadius: 10, boxShadow: '0 2px 10px rgba(0,0,0,.18)', padding: 8, pointerEvents: 'all',
}
const row: CSSProperties = { display: 'flex', gap: 6, alignItems: 'center' }
const note: CSSProperties = { margin: '6px 2px 0', lineHeight: 1.35 }

export function AiBar({ editor, boardId }: { editor: Editor; boardId: string }) {
  const [list, setList] = useState<Provider[]>([])
  const [ai, setAi] = useState('local')
  const [calls, setCalls] = useState(0)
  const [words, setWords] = useState('')
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const [error, setError] = useState<{ text: string; offerLocal: boolean } | null>(null)
  const [setup, setSetup] = useState<Provider | null>(null)
  const history = useRef<Said[]>([])
  const [speakOn, setSpeakOn] = useState(() => localStorage.getItem('law.draw.speak') === '1')
  const [listening, setListening] = useState(false)
  const recorder = useRef(new Recorder())
  const speaker = useRef<Speaker | null>(null)
  const mic = micProblem({
    isSecureContext: window.isSecureContext, hasMediaDevices: Boolean(navigator.mediaDevices?.getUserMedia),
    hasRecorder: typeof MediaRecorder !== 'undefined',
  })

  function toggleSpeak(): void {
    const next = !speakOn
    setSpeakOn(next)
    localStorage.setItem('law.draw.speak', next ? '1' : '0')
    if (!next) speaker.current?.stop()
  }

  async function pressMic(): Promise<void> {
    if (busy || listening || mic) return
    speaker.current ??= new Speaker()
    speaker.current.stop() // talking over the answer stops it
    speaker.current.unlock() // this press is the gesture Safari needs to play the answer later
    setError(null)
    try {
      await recorder.current.start()
      setListening(true)
      setStatus('Listening… release to send')
    } catch (e) {
      setError({ text: `The mic could not start: ${String((e as Error).message)}`, offerLocal: false })
    }
  }

  async function releaseMic(): Promise<void> {
    if (!listening) return
    setListening(false)
    setBusy(true)
    setStatus('Transcribing on this Mac…')
    try {
      const wav = await recorder.current.stop()
      const said = wav ? await transcribe(boardId, wav) : ''
      if (!said) {
        setStatus('I did not catch that. Hold the mic button while you speak.')
        setBusy(false)
        return
      }
      setWords(said)
      setBusy(false)
      await submit(said)
    } catch (e) {
      setError({ text: String((e as Error).message), offerLocal: false })
      setStatus('')
      setBusy(false)
    }
  }

  useEffect(() => {
    void Promise.all([loadProviders(), boardAi(boardId)]).then(([providers, board]) => {
      setList(providers)
      setAi(board.ai)
      setCalls(board.cloud_calls)
    }).catch((e: unknown) => setError({ text: `LAW is not reachable: ${String(e)}`, offerLocal: false }))
  }, [boardId])

  const current = list.find((p) => p.id === ai)

  async function choose(id: string): Promise<void> {
    const provider = list.find((p) => p.id === id)
    setError(null)
    if (provider && !provider.ready) {
      setSetup(provider) // guidance only: keys are entered on the Mac, in the Console's Draw tab
      return
    }
    setSetup(null)
    try {
      await setBoardAi(boardId, id)
      setAi(id)
    } catch (e) {
      setError({ text: String((e as Error).message), offerLocal: false })
    }
  }

  async function ask(event: FormEvent): Promise<void> {
    event.preventDefault()
    await submit(words.trim())
  }

  async function submit(said: string): Promise<void> {
    if (busy) return
    setBusy(true)
    setError(null)
    setStatus(current?.cloud ? `Sending the board to ${current.label}…` : 'Thinking on this Mac…')
    const port = tldrawPort(editor)
    const shapes = port.list()
    const seen = new Map(shapes.map((s) => [s.id, s.version]))
    try {
      const image = await screenshot(editor)
      const result = await runTurn(boardId, {
        words: said, image, history: history.current.slice(-8),
        shapes: shapes.map(({ version: _version, ...rest }) => rest),
      }, (queued) => setStatus(queued ? 'Waiting for the local model (another job is using it)…' : 'Drawing…'))
      if (result.cloud_calls !== undefined) setCalls(result.cloud_calls)
      if (result.error) {
        setError({ text: result.error, offerLocal: Boolean(result.offer_local) })
        setStatus('')
        return
      }
      const outcome = applyActions(port, result.actions ?? [], seen, { turn: turnId() })
      const skipped = outcome.skipped.length + (result.rejected?.length ?? 0)
      history.current.push({ who: 'owner', text: said || '(look at the board)' }, { who: 'ai', text: result.say ?? '' })
      setStatus([result.say, outcome.applied ? `Drew ${outcome.applied} change${outcome.applied > 1 ? 's' : ''}.` : '',
        skipped ? `Left out ${skipped}.` : ''].filter(Boolean).join(' '))
      setWords('')
      if (speakOn && result.say) {
        speaker.current ??= new Speaker()
        void speech(boardId, result.say).then((url) => speaker.current?.play(url))
          .catch((e: unknown) => setError({ text: `Could not read the answer aloud: ${String((e as Error).message)}`,
            offerLocal: false }))
      }
    } catch (e) {
      setError({ text: String((e as Error).message), offerLocal: Boolean(current?.cloud) })
      setStatus('')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div style={bar} onPointerDown={(e) => e.stopPropagation()}>
      <form style={row} onSubmit={(e) => void ask(e)}>
        <select aria-label="Who draws with you" value={setup?.id ?? ai} disabled={busy}
          onChange={(e) => void choose(e.target.value)}>
          {list.map((p) => <option key={p.id} value={p.id}>{p.cloud ? `☁ ${p.label}` : p.label}</option>)}
        </select>
        <input aria-label="Ask the AI" style={{ flex: 1, minWidth: 0, padding: '6px 8px' }} value={words}
          placeholder="Ask the AI to draw or explain…" disabled={busy} onChange={(e) => setWords(e.target.value)} />
        <button type="submit" disabled={busy || Boolean(setup)}>{busy ? '…' : 'Ask'}</button>
        <button type="button" aria-label="Hold to talk" title={mic ?? 'Hold to talk (Whisper, on this Mac)'}
          disabled={Boolean(mic) || Boolean(setup) || (busy && !listening)}
          style={{ touchAction: 'none', background: listening ? '#c0392b' : undefined, color: listening ? '#fff' : undefined }}
          onPointerDown={(e) => { e.currentTarget.setPointerCapture(e.pointerId); void pressMic() }}
          onPointerUp={() => void releaseMic()} onPointerCancel={() => void releaseMic()}
          onContextMenu={(e) => e.preventDefault()}>🎙</button>
        <button type="button" aria-pressed={speakOn} title={speakOn ? 'Answers are read aloud (Kokoro, on this Mac)' : 'Read answers aloud'}
          onClick={toggleSpeak} style={{ opacity: speakOn ? 1 : 0.5 }}>{speakOn ? '🔊' : '🔈'}</button>
      </form>
      {mic && <p style={{ ...note, fontSize: 12, opacity: 0.75 }}>🎙 {mic}</p>}
      {current?.cloud && !setup && (
        <p style={{ ...note, fontSize: 12, opacity: 0.75 }}>
          ☁ {current.label} ({current.model}) · paid, your key · {calls} turn{calls === 1 ? '' : 's'} sent from this board
        </p>
      )}
      {setup && (
        <div style={note} role="note">
          <strong>{setup.label} is not set up yet.</strong> To use it for drawing:
          <ol style={{ margin: '4px 0', paddingLeft: 20 }}>
            {(setup.setup ?? []).map((step) => <li key={step}>{step}</li>)}
          </ol>
          {setup.key_page && <a href={setup.key_page} target="_blank" rel="noreferrer">Open {setup.label}'s key page</a>}{' '}
          <button type="button" onClick={() => setSetup(null)}>Keep {current?.label ?? 'Local'}</button>
        </div>
      )}
      {status && <p style={note} aria-live="polite">{status}</p>}
      {error && (
        <p style={{ ...note, color: '#c0392b' }} role="alert">
          {error.text}{' '}
          {error.offerLocal && <button type="button" onClick={() => void choose('local')}>Use the local AI</button>}
        </p>
      )}
    </div>
  )
}
