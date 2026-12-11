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

The same holds for a tunnel or port forward of the Console (e.g. a VS Code dev tunnel): it is an HTTPS production
page on a public host, so the board renders there only with a key for that host. The board page then says so and
gives the plain-HTTP LAN address, instead of going blank (checked 2026-12-10 on a dev tunnel: the editor hid itself
after five seconds, as documented).

**Several keys, and LAW asks tldraw for one (owner request 2026-12-11).** A key covers only the addresses it was issued
for, so LAW keeps one per address and the page uses the one that matches its host by tldraw's own rule. When a page
finds no key for its address, or its key is a trial ending within three days, LAW fills tldraw's hobby form with the
owner's name and email (`TLDRAW_NAME`, `TLDRAW_EMAIL` in `~/LAW/state/.env`), reads tldraw's reply in the Mac's Mail
app (the owner's own accounts, through AppleScript; no mail password stored), saves the key and tells the owner
through Tony (`law.draw.keyfetch`, job `tldraw_key`, one attempt). This is asking tldraw, not working around its check:
tldraw decides what it sends. LAW sends at most one request a day in all (any address, any reason, the owner's
button too; a failed form or a missing email counts), automatic ones at most one a week per address, and when tldraw answers a
trial-ending request with another trial key LAW keeps it but stops asking on its own; the owner can ask again from the
Console. On 2026-12-11 tldraw answered a hobby request for a tunnel host with a 14-day evaluation key for any host.

**Fallback:** if tldraw refuses the hobby licence, Excalidraw (MIT) replaces the canvas through the swappable layer.

### 3. AI: local by default, cloud as an opt-in exception

The board AI is chosen per board, switchable mid-session:

- **Local (default):** a registry LLM with `vision: true` through Caddy `:8000/v1`. Default Qwen4 35B-A3B 6-bit: the one
  vision model usually already loaded for agents, so a board turn shares its slot (like a chat answer, ADR-0017)
  instead of swapping 30-40 GB. Thinking is off for board turns to keep them interactive.
- **Claude, OpenAI, Gemini, or any OpenAI-compatible URL**, with the user's own key.

This is the first hosted AI in LAW. The owner's standing rule is free and open source; the owner allowed cloud
providers here only, on 2026-12-10, because no free local model yet draws together with a person as well: **cloud AI
is for drawing turns only**. Voice (Whisper in, Kokoro out), the project brief of section 6 and everything else stay
local, free and open source. The conditions:

- Every board starts on the local AI. A cloud provider is used only on a board the owner switches to it.
- LAW asks for a cloud key only when the owner picks that provider; until then the Draw tab shows step-by-step setup
  notes (the provider's own key page, what is sent, what it costs). Nothing is set up in `law install`.
- No key is shipped. Keys live only in `~/LAW/state/.env` (0600), are checked with the provider before they are kept,
  and are shown again only as their last 4 characters. They are never written to the repo, `draw.json` or board files.
  The cloud keys (`secrets.OPT_IN`) are never imported from the shell environment, so a key exported for other tools
  does not switch anything in LAW to a paid service; a secrets file exported from the owner's other Mac restores them.
- Only the board's words, shape list and screenshot leave the Mac. A cloud badge with the model and the board's turn
  count is always visible, and a failed cloud call offers to switch the board to local; it is never retried.

Board turns are a new job kind, `draw_turn`, in the existing Valkey queue at interactive priority. Local turns run on
the designer role's vision model on the heavy lane with thinking off, and share a running slot only when that slot
already holds the same model (`share_model: "same"`, a scheduler rule added for this); cloud turns use the no-model
lane. Claude is called through the official Anthropic SDK (structured JSON output, low effort, server-side refusal
fallbacks); OpenAI, Gemini (its OpenAI-compatible endpoint) and custom services through chat completions.

The AI returns canvas-neutral actions (create, connect, update, move, label, delete). LAW validates them against the
shapes the AI was shown; the board page applies them through one canvas module (`tldrawPort.ts`) as one undo step,
tags them `meta.by = "ai"`, and leaves alone any shape the owner changed after the AI looked or is editing.

### 3b. Claude Code at the board (owner request, 2026-12-10)

The owner asked to draw with Claude through their Claude plan, which has no API access. Driving the plan from a LAW
service would mean LAW handling the owner's Claude login, which Anthropic does not allow for other programs. Instead
LAW offers a command any terminal agent can run: `law draw list|new|show|apply|undo`. In an interactive Claude Code
session the owner asks for a drawing, Claude reads the live board (`law draw show --json`) and sends one turn of the
same canvas-neutral actions (`law draw apply`); LAW checks them (`law.draw.actions`) and the board server writes them
into the live room, so the iPad and the Mac see them at once. Server-made changes are outside the page's undo history,
so the board server keeps each turn's before/after records and `law draw undo` puts them back (shapes the owner changed
since are kept). LAW never sees a Claude credential; nothing about this path is paid by LAW.

### 3c. Mockups as pictures (owner request, 2026-12-11)

Wireframes built from boxes and lines look rough, and the owner wants a proper screen to sketch over. So the AI has
one more action, `mockup`: the screen as HTML, which models write well. LAW renders it in its own headless Chromium
(already installed for the agents' browser) with scripts off, no network and a strict CSP, using a small built-in
wireframe stylesheet, at 2x for the iPad's screen. The board receives only the PNG, as an `image` action whose source
must be a PNG data URL, so the model can never place a link to the web. Pictures live inside the `.tldr` (about
60-150 KB each), so they travel with the file and into a project's `docs/design/`. An image generator (FLUX) was not
used: it invents text and draws inconsistent UI.

### 4. HTTPS on the LAN for the iPad mic

Safari exposes the microphone only to secure pages (HTTPS, or localhost). `http://<mac>:3020` is neither, so the iPad's
push-to-talk needs HTTPS. Caddy (already native) also serves the board on `ports.board_tls` with its internal CA, for
the Mac's `.local` name. The iPad trusts that CA once (profile download from the Draw tab, then Settings > General >
About > Certificate Trust Settings). The MacBook tab's mic works on plain HTTP via localhost.

### 5. Deviation from PROMPT.md P5 "no custom UIs"

P5 wires existing tools and forbids custom UIs. No existing open-source app offers an AI that edits a shared canvas, so
LAW adds a thin editor page (tldraw's own editor, unchanged, plus a mic button and an AI status line) and a Console tab.
Everything else is reused: tldraw's editor and sync, Whisper, Kokoro, oMLX, the queue, Caddy.

### 6. From board to project (owner request, 2026-12-10)

When the brainstorm is done, the owner can start a LAW project from the board: the board AI drafts the project
brief (name, goal, screens, flows, features) from the shapes and the screenshot, the owner edits or approves it in the
Draw tab, and LAW starts the project exactly as `/project new` does, with the board saved into the project's
`docs/design/` as PNG, SVG and `.tldr`. Nothing starts without the owner's approval, and the project then follows the
usual proposal, go/no-go and build gates.

### 7. Storage

The native LAW API writes the `.tldr` files, not the container, so any folder works (iCloud Drive included) with no
extra Colima mounts. The room server sends snapshots to the API, coalesced to one write per second plus one when the
last client leaves; each write is a temp file in the same folder then a rename.

## Consequences

- A Node image (`law-board`) is built at install time; its base image is pinned by digest and npm deps by lockfile.
- The read-only public Console (ADR-0022) hides the Draw tab; `public_console.py`'s allowlist is unchanged.
- With a cloud AI chosen, board screenshots and shape text leave the Mac. With a tldraw hobby key, the licence ping
  leaves the Mac. Both are stated in the README.
