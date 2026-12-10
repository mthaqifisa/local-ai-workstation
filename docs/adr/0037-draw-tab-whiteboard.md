# ADR-0037: Draw tab: an AI co-drawing whiteboard (tldraw), with optional cloud AI

Date: 2026-12-10. Status: accepted (owner brief and go, 2026-12-10).

## Context

The owner sketches technical diagrams with Apple Pencil on an iPad and wants an AI that draws on the same board while
they talk. Assistants that watch a shared screen exist; none edits the canvas with you. The board must ship with LAW
(`git clone` + `./install.sh`), run offline in LAW's Docker (Colima), and save where the owner chooses.

Four things here are new for LAW: a custom web UI, a source-available (not open-source) dependency, a hosted AI as an
option, and an HTTPS listener on the LAN.

## Decisions

### 1. Canvas: tldraw SDK 5.x, self-hosted sync

| Criterion | tldraw SDK | Excalidraw |
|---|---|---|
| Pencil in iPad Safari | Tested and approved by the owner | Works; not tested by the owner |
| Live multiplayer | `@tldraw/sync-core` room server, runs in Node, offline | Needs a separate collab server (excalidraw-room) and its own client wiring |
| Shapes, arrows with bindings, frames, export | Built in, with a typed editor API for programmatic edits | Built in; programmatic edits via `updateScene` on raw elements |
| Licence | Source-available tldraw licence; production needs a key | MIT |

tldraw wins on the owner's test and on the editor API the AI drives. The sync server follows tldraw's Node
simple-server example, not the Cloudflare Durable Objects starter, so it runs on the Mac without internet.

**Swappable canvas.** The AI never touches tldraw records. It returns canvas-neutral actions (`create`, `update`,
`move`, `connect`, `label`, `delete`), validated in Python (`law.draw.actions`) and applied in the browser by one small
module per canvas. Replacing tldraw with Excalidraw means a new applier and editor page; storage, the agent, voice and
the Draw tab stay.

### 2. Licence: tldraw hobby licence, watermark kept (owner decision)

From tldraw.dev (license-key page, edited 2026-01-31; community/license, 2023-09-13), read 2026-12-10:

- Without a key the SDK runs only in development: a page that is not HTTPS, is on localhost/loopback, or was built
  with `NODE_ENV` other than `production`. On an HTTPS, non-loopback production page with no valid key it stops
  rendering after five seconds.
- A hobby licence is for non-commercial projects, keeps the "made with tldraw" watermark, and is granted at tldraw's
  discretion.
- Open-source projects may include the SDK, but "you and your downstream users will require their own trial,
  commercial, or hobby license in order to use the SDK in production". Keys are bound to domains.
- Data: the newer page says trial and hobby keys ping tldraw with licence ID, licence type, SDK version, build
  environment and page URL, never canvas content; the older page says hobby keys send nothing. We document the newer,
  stricter statement.

So LAW ships no key. `TLDRAW_LICENSE_KEY` is optional, entered at install or in the Draw tab, kept in
`~/LAW/state/.env`, and given to the editor page at runtime (never baked into the image). The editor is built as a
production build: LAW does not rely on a development-mode loophole. The README says plainly that the licence terms
govern use whatever the SDK checks technically.

**Consequence for the iPad mic (see 4):** the HTTPS port is a production page on a LAN host name, so it renders only
with a valid key for that host. Without a key, the iPad uses the plain-HTTP board and voice comes from the MacBook tab.

**Fallback:** if tldraw refuses the hobby licence, Excalidraw (MIT) replaces the canvas through the swappable layer.

### 3. AI: local by default, cloud as an opt-in exception

The board AI is chosen per board, switchable mid-session:

- **Local (default):** a registry LLM with `vision: true` through Caddy `:8000/v1`. Default Qwen4 35B-A3B 6-bit: the one
  vision model usually already loaded for agents, so a board turn shares its slot (like a chat answer, ADR-0017)
  instead of swapping 30-40 GB. Thinking is off for board turns to keep them interactive.
- **Claude, OpenAI, Gemini, or any OpenAI-compatible URL**, with the user's own key.

This is the first hosted AI in LAW. The owner's standing rule is free and local; cloud providers are allowed here only
as an explicit owner exception, under these conditions: off by default, no key shipped, keys only in
`~/LAW/state/.env` (0600, never shown in full again), only text and the board screenshot leave the Mac (speech stays
local: Whisper in, Kokoro out), a cloud badge and per-board call count are always visible, and a failed cloud call
offers to switch to local.

Board turns are a new job kind, `draw_turn`, in the existing Valkey queue at interactive priority. Local turns use the
heavy lane and may share a loaded model only if that model has vision; cloud turns use the no-model lane.

### 4. HTTPS on the LAN for the iPad mic

Safari exposes the microphone only to secure pages (HTTPS, or localhost). `http://<mac>:3020` is neither, so the iPad's
push-to-talk needs HTTPS. Caddy (already native) also serves the board on `ports.board_tls` with its internal CA, for
the Mac's `.local` name. The iPad trusts that CA once (profile download from the Draw tab, then Settings > General >
About > Certificate Trust Settings). The MacBook tab's mic works on plain HTTP via localhost.

### 5. Deviation from PROMPT.md P5 "no custom UIs"

P5 wires existing tools and forbids custom UIs. No existing open-source app offers an AI that edits a shared canvas, so
LAW adds a thin editor page (tldraw's own editor, unchanged, plus a mic button and an AI status line) and a Console tab.
Everything else is reused: tldraw's editor and sync, Whisper, Kokoro, oMLX, the queue, Caddy.

### 6. Storage

The native LAW API writes the `.tldr` files, not the container, so any folder works (iCloud Drive included) with no
extra Colima mounts. The room server sends snapshots to the API, coalesced to one write per second plus one when the
last client leaves; each write is a temp file in the same folder then a rename.

## Consequences

- A Node image (`law-board`) is built at install time; its base image is pinned by digest and npm deps by lockfile.
- The read-only public Console (ADR-0022) hides the Draw tab; `public_console.py`'s allowlist is unchanged.
- With a cloud AI chosen, board screenshots and shape text leave the Mac. With a tldraw hobby key, the licence ping
  leaves the Mac. Both are stated in the README.
