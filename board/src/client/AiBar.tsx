// The board AI bar: pick who draws with you (local by default), ask, and see the answer (ADR-0037).
import './aibar.css'
import { useEffect, useRef, useState, type FormEvent } from 'react'
import type { Editor } from 'tldraw'
import { applyActions, turnId } from '../shared/actions.js'
import {
  boardAi, providers as loadProviders, setBoardAi, startTurn, waitTurn, type Provider, type Said, type TurnResult,
} from './ai'
import { clearPending, savePending, takePending } from './pending'
import { pagesOf, screenshot, tldrawPort } from './tldrawPort'
import { micProblem, Recorder, Speaker, speech, transcribe } from './voice'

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
      const job = await startTurn(boardId, {
        words: said, image, history: history.current.slice(-8),
        shapes: shapes.map(({ version: _version, ...rest }) => rest), ...pagesOf(editor),
      })
      savePending(boardId, { job, said, seen: [...seen], at: Date.now() })
      const result = await waitTurn(job, (queued) => setStatus(queued
        ? 'Waiting for the local model (another job is using it)…' : 'Drawing…'))
      draw(result, said, seen)
    } catch (e) {
      setError({ text: String((e as Error).message), offerLocal: Boolean(current?.cloud) })
      setStatus('')
    } finally {
      clearPending(boardId)
      setBusy(false)
    }
  }

  /** Draw a finished turn's answer and say what was done. */
  function draw(result: TurnResult, said: string, seen: Map<string, string>): void {
    if (result.cloud_calls !== undefined) setCalls(result.cloud_calls)
    if (result.error) {
      setError({ text: result.error, offerLocal: Boolean(result.offer_local) })
      setStatus('')
      return
    }
    const outcome = applyActions(tldrawPort(editor), result.actions ?? [], seen, { turn: turnId() })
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
  }

  // A turn sent before the page reloaded: wait for it here and draw it.
  useEffect(() => {
    const pending = takePending(boardId)
    if (!pending) return
    setBusy(true)
    setStatus('Still working on your last request…')
    void waitTurn(pending.job, (queued) => setStatus(queued
      ? 'Waiting for the local model (another job is using it)…' : 'Still working on your last request…'))
      .then((result) => draw(result, pending.said, new Map(pending.seen)))
      .catch((e: unknown) => setError({ text: String((e as Error).message), offerLocal: false }))
      .finally(() => {
        clearPending(boardId)
        setBusy(false)
      })
  }, [boardId]) // once per board, when the page loads

  return (
    <div className="law-aibar" onPointerDown={(e) => e.stopPropagation()}>
      <form className="law-aibar__row" onSubmit={(e) => void ask(e)}>
        <select className="law-aibar__ai" aria-label="Who draws with you" title="Who draws with you"
          value={setup?.id ?? ai} disabled={busy} onChange={(e) => void choose(e.target.value)}>
          {list.map((p) => <option key={p.id} value={p.id}>{p.cloud ? `☁ ${p.label}` : p.label}</option>)}
        </select>
        <input className="law-aibar__input" aria-label="Ask the AI" value={words}
          placeholder="Ask the AI to draw or explain…" disabled={busy} onChange={(e) => setWords(e.target.value)} />
        <button type="submit" className="law-aibar__ask" disabled={busy || Boolean(setup)}>
          {busy ? 'Working…' : 'Ask'}
        </button>
        <button type="button" aria-label="Hold to talk" title={mic ?? 'Hold to talk (Whisper, on this Mac)'}
          className={`law-aibar__icon${listening ? ' law-aibar__icon--live' : ''}`}
          disabled={Boolean(mic) || Boolean(setup) || (busy && !listening)}
          onPointerDown={(e) => { e.currentTarget.setPointerCapture(e.pointerId); void pressMic() }}
          onPointerUp={() => void releaseMic()} onPointerCancel={() => void releaseMic()}
          onContextMenu={(e) => e.preventDefault()}><MicIcon /></button>
        <button type="button" className="law-aibar__icon" aria-label="Read answers aloud" aria-pressed={speakOn}
          title={speakOn ? 'Answers are read aloud (Kokoro, on this Mac). Click to stop.' : 'Read answers aloud'}
          onClick={toggleSpeak}>{speakOn ? <SpeakerIcon on /> : <SpeakerIcon on={false} />}</button>
      </form>
      {mic && <p className="law-aibar__note law-aibar__note--quiet">{mic}</p>}
      {current?.cloud && !setup && (
        <p className="law-aibar__note law-aibar__note--quiet">
          ☁ {current.label} ({current.model}) · paid, your key · {calls} turn{calls === 1 ? '' : 's'} sent from this board
        </p>
      )}
      {setup && (
        <div className="law-aibar__note" role="note">
          <strong>{setup.label} is not set up yet.</strong> To use it for drawing:
          <ol>{(setup.setup ?? []).map((step) => <li key={step}>{step}</li>)}</ol>
          {setup.key_page && <a href={setup.key_page} target="_blank" rel="noreferrer">Open {setup.label}'s key page</a>}
          <button type="button" className="law-aibar__link" onClick={() => setSetup(null)}>
            Keep {current?.label ?? 'Local'}
          </button>
        </div>
      )}
      {status && (
        <p className="law-aibar__note law-aibar__status" aria-live="polite">
          {(busy || listening) && <span className="law-aibar__spinner" aria-hidden="true" />}{status}
        </p>
      )}
      {error && (
        <p className="law-aibar__note law-aibar__note--error" role="alert">
          {error.text}
          {error.offerLocal && (
            <button type="button" className="law-aibar__link" onClick={() => void choose('local')}>Use the local AI</button>
          )}
        </p>
      )}
    </div>
  )
}

function MicIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"
      strokeLinejoin="round" aria-hidden="true">
      <rect x="9" y="3" width="6" height="11" rx="3" />
      <path d="M5 11a7 7 0 0 0 14 0M12 18v3" />
    </svg>
  )
}

function SpeakerIcon({ on }: { on: boolean }) {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"
      strokeLinejoin="round" aria-hidden="true">
      <path d="M4 9h4l5-4v14l-5-4H4z" />
      {on ? <path d="M16.5 8.5a5 5 0 0 1 0 7M19 6a8.5 8.5 0 0 1 0 12" /> : <path d="M17 9l5 6M22 9l-5 6" />}
    </svg>
  )
}
