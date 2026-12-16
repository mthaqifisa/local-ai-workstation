# LAW v6: Local AI Workstation

**Website and full documentation: <https://mthaqifisa.github.io/local-ai-workstation/>**

A private, free, open-source AI server for an Apple Silicon Mac (built and tested on an M5 Pro, 64 GB).
It runs strong open models locally for chat, judgement, coding, documents, image generation and editing,
speech and music, and serves them to every device on your network.

Quality comes first: answers go through a **draft → independent review → revise** loop where the reviewer
is a different model family from the writer, so the system never grades its own work.

## What you get

| Use it from | How |
|---|---|
| **Telegram** (main channel) | Message your bot: text, voice notes, photos; `/help` lists every command (`/image`, `/video`, `/music`, `/code`, `/project`, `/rnd`, `/bugfix`, `/qa`, `/note`, `/stopall`, `/resume`, `/portforward`, …). Replies show live thinking |
| **Terminal** | `law ask "…"`, `law code "…"`, `law image "…"`, `law tts "…"`, `law stt file.wav`, `law music "…"`, `law jobs`, `law api <Class>`, `law qa <project>`, `law bugfix <project> [bug]`, `law board show <project>`, `law draw list|show|apply|undo`, `law tunnel [port]`, `law send <file>` |
| **Browser** (on the Mac; from other devices use the Mac's address, printed by `law doctor`) | Open WebUI chat `http://127.0.0.1:3000` · LAW Console `http://127.0.0.1:8100` (live stats, agents, project boards, the **Draw** whiteboard, services, jobs, personas, settings) · dashboard `http://127.0.0.1:3010` · Docker (Portainer, user `admin`, password `PORTAINER_ADMIN_PASSWORD` in `~/LAW/state/.env`) `http://127.0.0.1:9000` |
| **Any OpenAI/Anthropic client** | `http://127.0.0.1:8000/v1` |

**Agents do the work, end to end.** Describe a product and a team of agents writes the proposal and a plan you
approve on Telegram, builds it ticket by ticket, tests the running product, fixes what QA finds and hands it over
(`/project`, or `/code` for code only). The same team writes consultant-grade proposals (`/proposal`), reports,
research papers and books (`/rnd`), operates apps on your Mac (`/agent operator`), and makes images, video, songs
and short films. Every project's progress shows live on the Console's board.

**Draw with an AI.** The Console's **Draw** tab is a shared whiteboard (tldraw): sketch with the Apple Pencil on the
iPad or the mouse on the Mac, and ask the board AI to add screens, flows and notes on the same board, by typing or by
holding the mic button (see [Draw tab](#draw-tab)). When the idea is ready, **Start a project…** turns the board into
a project brief you approve.

Every request goes through one durable job queue with a scheduler that knows how much memory each model needs.
Big models are swapped in and out as needed, so you can use 25–46 GB models one at a time on 64 GB.

## Architecture

```mermaid
flowchart TB
  subgraph Clients["Your devices (LAN) and Telegram"]
    TG[Telegram app]:::c
    CLI[law CLI]:::c
    WEB[Browser]:::c
    APPS[OpenAI / Anthropic-compatible apps]:::c
  end

  subgraph Docker["Colima VM (4 CPU, 4 GB)"]
    OWUI[Open WebUI :3000<br/>chat · RAG · voice]
    SX[SearXNG :8888<br/>web search]
    HP[Homepage :3010]
    PT[Portainer :9000<br/>Docker management]
  end

  subgraph Mac["Native on Apple Silicon (Metal)"]
    BOT[Telegram adapter<br/>aiogram, long polling]
    API[law API :8100<br/>FastAPI · LAW Console]
    Q[(Valkey :6379<br/>durable job queue)]
    W[law worker<br/>model-aware scheduler]
    CADDY[Caddy :8000<br/>LAN front door]
    OMLX[oMLX :8001<br/>LLM · VLM · embed · rerank]
    MEDIA[mflux · mlx-audio · mlx-gen<br/>image · speech · music · video]
    AGENTS[OpenCode agents<br/>+ Mac tools MCP]
    CALC[run_python calculator<br/>numpy · scipy · sympy · pandas]
  end

  TG <--> BOT --> API
  CLI --> API
  WEB --> API
  WEB --> OWUI
  APPS --> CADDY
  API <--> Q <--> W
  W --> OMLX
  W --> MEDIA
  W --> AGENTS
  W --> CALC
  AGENTS --> CADDY
  OWUI --> CADDY --> OMLX
  OWUI --> SX
  classDef c fill:#eef3ff,stroke:#6d8cff,color:#111
```

*(Static image: [docs/images/architecture.png](docs/images/architecture.png))*

## How a request flows

```mermaid
sequenceDiagram
  autonumber
  actor You
  participant Tony as Telegram bot
  participant API as law API
  participant Q as Valkey queue
  participant W as Worker (scheduler)
  participant Q4 as Qwen4-35B-A3B (writer)
  participant G4 as Gemma 4 31B (judge)

  You->>Tony: "Monthly payment on 400k at 4.2% over 30 years?"
  Tony->>API: POST /jobs (ask, reply_to = your chat)
  API->>Q: store job (priority: interactive)
  W->>Q: claim next job (priority → resident model → most waiting work)
  W->>W: unload other large models if memory is needed
  W->>Q4: draft (bounded reasoning, run_python for every number)
  Q4-->>Tony: 💭 live thinking in the status message
  W->>G4: independent review — recompute figures, score 1-5
  alt score ≥ 4
    W-->>API: draft is the answer
  else score < 4
    W->>Q4: revise with the reviewer's issues
  end
  API-->>Tony: result → formatted reply (tables, bold, code)
```

*(Static image: [docs/images/request-flow.png](docs/images/request-flow.png))*

Coding tasks follow the same idea at project scale: **translate** (the request becomes a precise brief: goal,
requirements, acceptance criteria, assumptions) → **work** (coder agent) → **review** → **fix** if the review fails.
For projects, every review round has two independent checks, both on Gemma (another model family than the Qwen
coder):

1. **Black-box QA** tests the *product*, never the code. In a fresh session it starts the app as the README says,
   runs its regression pack (`<project>/qa/`), then checks every requirement and acceptance criterion through the
   app itself (headless browser, HTTP API, commands) and the edges a user hits. A guard stops it reading source
   files. Bugs go to `<project>/.law/BUGS.md` with steps, expected and actual result, evidence and a severity
   (blocker, major, minor); only QA can close a bug, after retesting it.
2. **Code review** reads the code against the spec and runs the project's checks.

A round passes only when no blocker or major bug is open and the code review passes (ADR-0018).

Every project keeps its working memory in **`<project>/.law/`** (like `.claude/` for Claude Code): `PROMPT.md` (the
brief), `REQUESTS.md` (every request and every note you sent the agent), `RESEARCH.md`, `PLAN.md` (steps with
checkboxes and gates), `PROGRESS.md` (done, gate output, next step), `BUGS.md` (QA's and your bug reports) and
`ENVIRONMENT.md` / `env.sh` (the tools the stack needs). `.law/.gitignore` is an allow-list: only these files are
ever committed, so a scratch file or a key an agent drops there cannot reach git. The agent keeps them current and continues from them, so a session that dies
halfway picks up where it stopped; a restarted job resumes its own agent session (`.law/session.json`, git-ignored).
With no folder given, the translator names the project folder (an existing one only when you name that project) and
LAW creates it directly under `~/SourceCode/`.

## The stack

| Layer | Component | Version | Licence | Why |
|---|---|---|---|---|
| LLM runtime | [oMLX](https://github.com/jundot/omlx) | 0.8.5 (pinned) | Apache-2.0 | MLX on Metal; OpenAI **and** Anthropic APIs; batching; SSD KV cache; load/unload API |
| LAN front door | Caddy | 2.11 | Apache-2.0 | Exposes the LLM API on the LAN without a key (oMLX requires one off-loopback) |
| Queue | Valkey | 9.1 | BSD-3 | Durable jobs, leases, events; Redis-compatible |
| API / CLI / worker | LAW (`src/law`) | 6.0 | — | FastAPI, Typer, pydantic; model-aware scheduler; quality loop |
| Chat UI | Open WebUI | 0.12.5 (pinned by digest) | Open WebUI licence | Chat, RAG, voice, image tools for every device |
| Search | SearXNG | 2026.10.17 | AGPL-3.0 | Private meta-search for agents and chat |
| Agents | OpenCode | 1.18.7 (pinned, npm) | MIT | Coding/operator agents on local models; per-role configs |
| Images | mflux | 0.23 | MIT | Qwen-Image 2.1 generate + edit, SeedVR2 upscaling |
| Workflows | ComfyUI | 0.41.3 | GPL-3.0 | Node-based image/video workflows (Metal) |
| Video | mlx-gen | 0.38 | MIT | Wan 2.2 14B text-to-video and image-to-video |
| Speech & music | mlx-audio | 0.5.9 | MIT | Kokoro TTS, Whisper STT, Chatterbox cloning, ACE-Step songs |
| Telegram | aiogram | 3.31 | MIT | Async bot, long polling (no inbound port) |
| Containers | Colima + Docker CLI | 0.10 | MIT / Apache-2.0 | Lightweight VM for the web apps |

## Models (64 GB: one large model at a time, swapped by the scheduler)

| Role | Model | Memory |
|---|---|---|
| Every Qwen role: reasoning, writing, research, architecture, design, coding agent, Tony's chat, router, operator, summaries | Qwen4-35B-A3B, 6-bit (`oQ6e`), multi-token prediction, vision, 96k context. One resident model instead of three: 2–7× faster writing and research than the Qwen3.8 it replaced, 22 of 23 eval cases (ADR-0035) | ~31 GB resident, 40 GB budget |
| Independent judge, reviewer and QA | Gemma 4 31B, 8-bit (different family → no self-grading; kept after two reviewer bake-offs, ADR-0033 and ADR-0036) | 41 GB |
| Document editor and fact-checker (`/rnd`) | Inkling 2 Mini (caught 7 of 7 planted errors where Gemma caught none, ADR-0030) | 26 GB |
| Embeddings / rerank | Qwen3-Embedding-4B · Qwen3-Reranker-0.6B | 4 GB |
| Images | Qwen-Image 2.1 (8-bit) generate and edit · SeedVR2 7B upscaling | 40 GB · 24 GB |
| Video | Wan 2.2 A14B T2V / I2V (8-bit), with a 4-step Lightning mode | 46 GB |
| Speech | Kokoro 82M (voices) · Whisper large-v3-turbo (transcription) · Chatterbox fp16 (voice cloning) | 2–4 GB each |
| Music | ACE-Step 1.5 with its 4B lyrics planner | 24 GB |

Exact repos and pinned revisions: `settings/registry.yaml`. Decisions and trade-offs: `docs/adr/0002-model-roster.md`.

## How quality is enforced

- **Independent judge**: a different model family scores every answer against a rubric; weak drafts are revised.
- **No mental arithmetic**: roles that handle numbers must use the `run_python` calculator; the judge recomputes figures.
- **Bounded reasoning**: each role has a reasoning effort, so the model can't think itself out of an answer.
- **Agent work is reviewed**: code and documents get a read-and-run review by the judge and a fix pass; projects
  also get black-box QA of the running product every round (above).
- **Reviews are real**: the judge keeps most of its context for reading (output capped at 6K tokens), and a review
  that ends without findings runs again instead of being turned into a score.
- **Stuck agents are caught**: a writing agent that saves nothing for 25 minutes is stopped and resumed in the same
  session with a nudge (coders: build and fix the first error; writers: save the next section), up to 3 times. A
  long single generation gets up to 45 minutes; an agent busy reading without saving does not.
- **Nothing is lost when a step dies**: agents keep a to-do list and progress in `.law/`, write big files section by
  section, and LAW records a step in `.law/PROGRESS.md` itself when the agent did not. Instructions are looked up
  when each step runs, so retries and long projects always use the current rules.
- **Agents are kept on track**: an agent that keeps looking up APIs without writing code (`law api` research
  budget), reads library internals (jars, `node_modules`, a library's source on GitHub), or reads LAW's own source or
  state (secrets) is stopped and pointed to the supported way. Coders print the exact data when a test fails on data,
  and search an unfamiliar error's text before guessing.
- **Agents going round in circles are caught**: any step (reviewers included) whose last 16 actions are at most 4
  different ones, none an edit, over 15 minutes is told at once to write down its findings and finish, and you get a
  lead note to approve. Read-only steps (QA, designer, reviewer) that do nothing for 30 minutes are resumed with a
  nudge, up to 3 times, then fail instead of hanging.
- **Done means every ticket is closed**: QA must report a result for every requirement of the spec (LAW writes them
  to `qa/requirements.md` each round), every open bug goes to the fixer, and `/bugfix` loops fix → QA retest →
  report until each ticket is verified (up to 6 rounds, then it asks you). A project cannot be marked done, or
  accepted with "all good", while any ticket is open or fixed but not yet verified.
- **Stop means stop**: `/stopall` (or asking Tony in words to stop all work) cancels every running job and keeps a
  list; `/resume` starts them again from the step they were on. Tony never claims it stopped something itself.
- **You can steer a running agent**: `/note <project> <text>` reaches it at its next action. When an agent stays
  stuck, a lead developer (the agent's own model) drafts a note and Tony sends it to you with Approve / Edit / Drop;
  only what you approve reaches the agent, and a draft waits for your answer however long it takes. Review rounds
  that close nothing count as stuck too: when two fix-and-review rounds in a row end with as many open findings or
  more, you get a lead note for the fixer. A blocker alert says the fix stage takes it next and shows the `/note`
  line to steer it.
- **LAW does the bookkeeping**: after each ticket LAW runs the project's gate itself, then commits, ticks the ticket
  and records progress; the agent's word is never taken for it. A gate step that never ran (an unknown command) fails.
- **The right specialist for each ticket**: in a document project, a ticket that is code (a service, a client, a
  batch job, build tooling) runs as the coder, with the document's rules still in its brief; the writer keeps the
  prose, research and diagrams.
- **Agents clean up after themselves**: after every agent session LAW stops any process it left running in the
  project (detached, started during the session, working inside the project folder), so no test server stays up on
  the network. A model server that is briefly out of memory is waited out instead of stopping the job.
- **Documents are written for their readers** (reports, papers and books from `/rnd`): facts come from saved,
  quoted sources, code samples compile and pass their tests, every term is explained where the reader first meets
  it, and a checker fails long sentences and unreadable diagrams. An editor of another model family checks every
  section against its sources and its intended readers (`docs/adr/0031-book-reader-panel-and-readability-gate.md`).
- **Measured claims**: agents that benchmark LAW itself run with no other request on the model and check
  `~/LAW/logs/omlx.log`; documents are checked as a reader sees them (text extraction and page images).
- **Safe updates**: `law install` never restarts the worker mid-step; it restarts between steps.
- **House standard** in every role: answer first, sourced claims, no invented facts, units or currencies.
- **Measured**: `law eval` runs a verified golden set through the real product; `scripts/test_report.py` writes `docs/TEST-REPORT.md`.

## Security posture

Chosen by the owner for a home network: user-facing services are open to the LAN **without login**, and agents act with
the user's permissions (open apps, run commands). Telegram, being internet-reachable, answers only allow-listed user IDs.
Valkey and oMLX bind to loopback. Secrets live only in `~/LAW/state/.env` (mode 600). Don't run LAW on untrusted
networks (hotel or office Wi-Fi). See `docs/adr/0006-network-and-access.md`.

This repo is public, so git hooks (`.githooks/`, set up by `law install`) and gitleaks rules (`.gitleaks.toml`) block
commits and pushes that contain secrets or personal data: email addresses, home-folder paths, Mac hostnames or LAN
addresses. Commits use the GitHub noreply address only. See `docs/adr/0023-privacy-guards-public-repo.md`.

## Ports

Every port LAW opens, from `settings/registry.yaml` (`ports:`). "LAN" means `0.0.0.0` with no login (see above).

| Port | Service | Binds to | Used by |
|---|---|---|---|
| 3000 | Open WebUI (chat, RAG, voice) | LAN | Browsers on any device |
| 3010 | Homepage dashboard | LAN | Browsers; embedded in the Console's Services tab |
| 3020 | Draw board (tldraw sync server, `law-board` container) | LAN | The Draw tab, the iPad |
| 3021 | Draw board over HTTPS (Caddy, its own local certificate) | LAN | The iPad's mic (Safari needs HTTPS) |
| 6379 | Valkey (job queue) | loopback | LAW API and worker only |
| 8000 | Caddy, the LAN front door to the LLM API | LAN | OpenAI/Anthropic clients, VS Code, Claude Code, apps the agents build |
| 8001 | oMLX (LLM, VLM, embeddings, rerank) | loopback | Caddy, the worker and OpenCode |
| 8100 | LAW job API and LAW Console | LAN | `law` CLI, Telegram bot, Console, `law` on other machines |
| 8110 | Read-only Console | loopback | The only port that is safe to forward to the internet (ADR-0022) |
| 8188 | ComfyUI | LAN | Image/video workflows |
| 8888 | SearXNG | LAN | Web search for agents and chat |
| 9000 | Portainer (own admin login) | LAN | Docker management |

The Telegram bot uses long polling, so it opens no inbound port. Projects the agents build publish their own ports while
they run (Pantry, for example, uses 443, 8080 and 5432); those come from each project's `compose.yaml`, not from LAW.
To change a port, edit `settings/registry.yaml` and run `law install`.

## Install

On a new or freshly formatted Mac with Homebrew and Python installed:

```bash
git clone -b v6-simplified-mlx https://github.com/mthaqifisa/local-ai-workstation.git ~/SourceCode/OpenSourceLocalAI/v6
cd ~/SourceCode/OpenSourceLocalAI/v6
./install.sh            # safe to run again any time
law doctor              # health check + the addresses to use from your other devices
```

The first run downloads about 200 GB of models. Later runs change only what differs from `settings/`.
The repo can live anywhere under any folder name. If you move or rename it after installing, run `./install.sh`
once from the new location: it points the `law` command, the services and your shell profile at the new place.

## Set up Telegram

LAW answers through a Telegram bot that you own. It only replies to the Telegram accounts you allow.

**The easy way: `./install.sh` asks you.** Whenever Telegram isn't set up and you run `./install.sh` in a Terminal, it:

1. Asks for the **bot token** (typing is hidden). Get it from **@BotFather** in Telegram:
   `/newbot` for a new bot, or `/mybots` → your bot (e.g. "Tony") → **API Token**.
2. Checks the token with Telegram and shows the bot's name, e.g. `Connected to @TonyBot`.
3. Asks you to **send the bot any message** from your phone or Mac, then press Enter.
   It lists who just messaged the bot (e.g. `1. Alex (@alex) [id 512345678]`); pick yourself (and anyone else to allow).
4. Saves both to `~/LAW/state/.env` (readable only by you, never in the repo) and starts the bot.
5. Asks for your **report email**: where LAW sends finished documents such as `/proposal` PDFs, through this
   Mac's Mail app (no mail password is stored). Change it any time in the **LAW Console → Settings**.

Press Enter at the first prompt to skip; it will ask again on the next run.
Before you start, make sure no other program is running the same bot (an old setup or another server):
a bot can only be connected to one program at a time.

Check it with `law doctor` (should show `Telegram: configured, 1 allowed id(s)`), then send the bot `hello`.

**Manual alternative** (scripts, or changing it later):

```bash
law secrets set LAW_TELEGRAM_TOKEN 123456789:AAH...
law secrets set LAW_TELEGRAM_USER_IDS 512345678            # several: 512345678,698765432
law install
```

**What you can send**

| Message | What happens |
|---|---|
| Any text | Answered on the fast model, remembering the conversation ("continue", "yes" carry on); long answers go through the quality loop (draft → independent review → revise). Work that needs files, commands or documents (a report, a PDF, building or fixing software, research) is handed to the right agent, which reports back in the same chat |
| Voice note | Transcribed on this Mac, then answered; the recording and transcript are not kept, and `/say` replies are deleted once sent |
| Photo (optionally with a caption) | Described or answered about, using the vision model |
| `/project init` | Start a **full project (SDLC)**: Tony sends a template (name, repo, repo URL, stack, thinking level, proposal depth `brief`/`full`, users: who it is for, summary, details). Send it back filled in, and Tony researches and emails a proposal (PDF, also posted in Telegram) that is also the **build spec**: product requirements feature by feature (F-1, F-2, … with Given/When/Then acceptance criteria), technical requirements, the app flow screen by screen, a design brief, the backend schema with who may see what, and the implementation plan that becomes the tickets (LAW checks every feature reaches the app flow and the plan). Then it asks **Go / No go**, sets up the tools the stack needs, builds in milestones (a ticket board in `.law/PLAN.md`; a fresh agent session per ticket, and after each one LAW itself runs the project's whole gate, `.law/check.sh`, and hands any failure to the next session), tests and fixes until an independent review passes, writes a **system handover document** with real screenshots (emailed), then asks you to **verify**. **Needs changes** brings an enhanced proposal (v2, v3, …) and the loop repeats until **All good**. Decide with the buttons or `/go`, `/nogo`, `/changes`, `/allgood`; `/projects` shows where each one is; `/email <project>` resends its latest document |
| `/code init` | **Code only**: the same template without the proposal depth. Tony posts a short **plan in the chat** (what it will build, stack and versions, milestones, tests, assumptions) and asks Go / No go (No go with notes revises the plan). On Go: tools, milestones, tests, independent review, then your verification with how to run it. No research, PDFs or email; add documents later with `/proposal <folder>` |
| `/code <task>` | The coding agent builds a new project in its own folder under `~/SourceCode/` (named after the project you describe) |
| `/code <folder> <task>` | Works in that project, e.g. `/code ~/SourceCode/my-app add a login page`; a new folder name (e.g. `~/SourceCode/new-app`) is created |
| `/proposal [brief] [<folder>] <request>` | A consultant-grade proposal (`brief`: a concise one, about a third of the length, with one container diagram, one user flow and one sequence diagram): web research with sources, then a full document (executive summary, market, solution, technical design, architecture, user and system flows, wireframes, delivery plan, cost, risks), independently reviewed, rendered to PDF and **emailed to you**. Give a project folder to present it as the working prototype |
| `/rnd init` | Start a **book, report or research paper** in `~/RnD`: Tony sends a template (name, readers: who it is for, code: any working code it includes, summary, details). An outline with sources comes back for your Go; then one chapter per ticket, each researched from saved sources, checked by an independent editor and built into PDF and HTML. With `code:`, the code gets its own repo in `~/SourceCode/<name>` (a folder per service, `compose.yaml`, `just check`): the chapters quote its files instead of pasted copies, and the book's check runs the code's checks and starts and stops the system (ADR-0032) |
| `/image <prompt>` | Generates an image and sends it back |
| `/music <request>` | A full song: theme, genre/vibe and length (e.g. `2 min`). Tony writes the lyrics, or add a `lyrics:` line with your own; say `instrumental` for no vocals |
| `/film <request>` | A short film (up to 2 min): shots planned from your theme or a `script:` section, rendered with fast Wan 2.2, scored and cut together. Say `no music` to skip the score |
| `/agent <role> <task>` | Runs a role, e.g. `/agent architect design a payments API` or `/agent operator play jazz on Spotify` |
| `/status [text]` | A dashboard picture (or text with `text`) of the Mac's health as used / total and %: CPU and GPU cores, RAM and swap, battery (mAh, health, cycles), chip, SSD and battery temperatures, fan speeds, storage. Then each running agent: its role and step, the project and the ticket it is on, its last action, and how long the step and the whole job have run |
| `/jobs [project or keyword]` | What's running and its health: 🟢 working, 🔵 thinking, 🟠 stalled/stuck, 🔴 failed. With a keyword: the step, last action, to-do progress and model activity, with **Retry / Skip / Restart / Cancel** buttons |
| `/retry <job>` | Run a failed job again from the step that failed (earlier work is kept). Every failed job also asks you **Retry / Skip** with buttons |
| `/note <project> <text>` | Tells the agent working on a project something while it works; it gets the note at its next action (also on the project's board) |
| `/bugfix <project> <what goes wrong>` | Reports a bug (in `.law/BUGS.md` and on the board). While the project builds, the working agent fixes it after its current step and QA retests it; otherwise the coder fixes it and QA retests the product, up to 3 rounds, and you get the result. `/bugfix <project>` alone fixes every open bug |
| `/qa <project>` | QA tests the running product now (black box, including the regression pack) and lists open bugs by severity. QA never runs on a schedule: only when you ask or inside a build you started. A new blocker is sent to you at once with its steps and screenshot, and the `/note` line to steer the fix |
| `/scrap <project>` | Removes a project from LAW after you press **Scrap it**: its jobs and logs, board notes and record; its folder goes to LAW's trash (`law reclaim` empties it after the retention days). A running job must be cancelled first |
| `/new` · `/hardreset` | Start a new conversation (Tony forgets the chat) · wipe all jobs, history and caches (asks first; keeps models, settings and projects) |

A status message updates live while the job runs. Messages from accounts that aren't on your list are ignored.

**Change or remove later:** run `law secrets set …` again, then `law install`. To move to a new Mac, `law secrets export ~/Desktop/law-secrets.env`
saves the token and IDs to a file you keep privately; on the new Mac run `./install.sh --secrets ~/Desktop/law-secrets.env`.

**Troubleshooting:** no reply → `law services logs telegram`. "Conflict: terminated by other getUpdates request" means another program
is still using the same bot (step 3).

## Draw tab

A whiteboard you and an AI work on together (ADR-0037). Open the Console's **Draw** tab, make a board, and draw.
**Open on the iPad** gives a QR code; both screens show the same board live. Boards save themselves as standard
`.tldr` files (in `~/LAW/boards`, or Downloads, iCloud Drive or any folder you choose), which also open in tldraw.com.

![The Draw tab: three phone screens of an app flow drawn by the board AI, with the AI bar and the list of boards](docs/images/screenshots/console-draw.png)

- **The board AI** reads the board (its shapes and a picture of it) and answers with drawing actions (add, move,
  label, connect, delete), which LAW checks before they reach the board. Each AI turn can be undone in one step.
- **Mockups.** Ask for a screen ("draw the login and home screens") and the AI places a clean, rendered wireframe
  picture of each screen, in the same style as the screens in LAW's project proposals: a phone, tablet or browser
  frame, about 60 built-in line icons, tiles, charts, keypad and QR code, and numbered notes beside the device. The
  AI writes HTML that LAW renders on this Mac (offline, no scripts) and places as a picture; LAW lines a flow up in a
  row and spaces the screens so the arrows and their labels fit. Sketch over a mockup, move it, resize or delete it
  like any shape.
- **Local by default, cloud only by choice.** The AI runs on this Mac (the `designer` role's vision model). In the
  Draw tab you may add a cloud AI for drawing only (Claude, OpenAI, Gemini or any OpenAI-compatible
  service): its key goes to `~/LAW/state/.env`, never the repo, each board chooses its AI, and the tab counts the
  cloud calls. Nothing else in LAW uses it. Voice and project briefs always stay on this Mac.
- **Voice.** Hold 🎙 to talk (Whisper on this Mac turns it into text; the recording is deleted after); turn on 🔊 to
  hear the AI's answer (Kokoro, also local; the spoken reply is not kept). Browsers allow the mic only on secure pages: on the Mac use
  `http://127.0.0.1:8100`; for the iPad see the HTTPS steps in the Draw tab and the RUNBOOK.
- **Phones and tunnels.** The board also works through the Console's own port, so one tunnel of port 8100 is enough
  (`/draw-board`). `/portforward default` in Telegram opens that tunnel without VS Code and sends you the link (see
  [Port forwarding](#port-forwarding)). A tunnel sometimes holds a request without answering: the page retries reads, the
  recording and the read-aloud request. On a narrow screen the AI bar puts the question on its own line.
- **Architecture diagrams, flows and sequence diagrams.** Ask for an architecture, system or deployment diagram, a
  process flow, a flowchart, a swimlane diagram or a sequence diagram (with each call's request and response
  payload) and the AI draws it to an enterprise standard (see
  [Architecture diagrams](#architecture-diagrams)) as one picture in empty space. Ask for a
  change ("add a Redis cache") and it redraws that diagram in place. Ask for "another page" and it draws on a new
  page.
- **Claude Code at the board.** In a Claude Code session on this Mac, `law draw show <board> --json` reads a board
  and `law draw apply <board> actions.json` draws on it live (checked the same way); `law draw undo <board>` takes
  the last turn back. It uses your own Claude Code sign-in; LAW never sees it.
- **Start a project…** The local AI drafts a `/project` brief (name, users, screens, flows, features, open
  questions) from the board; you edit it, choose full project or code only, and press Start. The board goes into
  the project's `docs/design/` as PNG, SVG and `.tldr`, and the gates come to Telegram as usual.
- **Delete…** removes a board from the list (file kept) or moves its file to `~/LAW/trash`.

**Licence.** The editor is [tldraw](https://tldraw.dev) under its own licence: free on `localhost` and plain-HTTP
LAN addresses. On an HTTPS address (the iPad's mic link, a VS Code tunnel) tldraw shows the board only with a
licence key for that address; a free hobby key is on tldraw.dev. Paste it in the Draw tab (it goes to
`~/LAW/state/.env`). LAW ships no key and does not work around the check.

A key covers only the addresses it was issued for, so you can add one per address (the Mac's `.local` name, a
tunnel); the board uses the one that matches, and the Draw tab lists what your keys cover and when a trial key ends.
Without a key for an address the board says which address needs one. **LAW can get the key for you**: set
`TLDRAW_NAME` and `TLDRAW_EMAIL` (`law secrets`; the email must be an account in the Mac's Mail app). When a board is
opened on an address without a key, or its trial key ends within 3 days, LAW fills tldraw's hobby form, waits for
tldraw's email in Mail (up to 5.5 h), saves the key and tells you on Telegram. It asks tldraw at most once a day in
all (once a week per address automatically), and if tldraw answers an ending trial with another trial, LAW keeps it
but stops asking on its own.

## Architecture diagrams

Every architecture diagram and process flow LAW makes, on the Draw tab or in a document, R&D report, book or
proposal, comes out in one house style (ADR-0038). An architecture diagram has a title, tier panels, each component
an icon tile with its name and technology, and labelled right-angled flows (solid request, dashed event or message,
dotted data flow) with a legend. A flow (`type: flow`) has start and end pills, step boxes and decision diamonds
whose Yes / No branches leave from their tips; give it groups and they become swimlanes, one per role or system.
A sequence diagram (`type: sequence`) puts the participants across the top as the same icon tiles, and runs the
numbered calls down the page: solid arrows for calls, open heads for async messages, dashed arrows for replies, each
with a card of the payload it carries (`amount: 25.00`, `status: APPLIED`), plus notes and alt / opt / loop / par
frames.

The agent writes only what the system is, never where to put things:

```yaml
title: Mobile Transaction & CDC Streaming
groups: [{id: stream, label: Data Streaming & CDC}]
nodes:
  - {id: tx, label: Transaction Service, tech: Go microservice, kind: service}
  - {id: db, label: Primary Database, tech: PostgreSQL, kind: database}
  - {id: kafka, label: Apache Kafka, tech: Kafka cluster, kind: stream, icon: brand:apachekafka, group: stream}
edges:
  - {from: tx, to: db, label: JDBC writes}
  - {from: db, to: kafka, label: WAL (CDC), style: data}
```

LAW lays it out with ELK (the layout engine Mermaid and D2 use), wraps a long flow into rows, draws it with open
icon sets (Tabler, Simple Icons for product logos) and checks it: nothing overlaps, no flow runs through a part or
across a panel, every text fits. `law diagram guide` prints the format; `law diagram render x.arch.yaml` writes
`x.svg` and `x.png` and lists any problem; `law diagram judge x.arch.yaml` asks an independent vision model
(the `diagram_reviewer` role) to score it; `law diagram eval` runs the reference cases in `evals/diagrams/` (five architectures, a swimlane flow, a
flowchart and a sequence diagram).
In proposals the agents write ```` ```{.architecture caption="..."} ```` blocks; in R&D and books,
`diagrams/<name>.arch.yaml`. Mermaid stays for state and ER diagrams. Wherever a document names a database, its
tables or stored records, the writer adds an entity-relationship diagram (entities, key fields with types,
relationships with cardinality), and the review counts a missing one as a gap.

## Port forwarding

Reach this Mac from anywhere, without keeping VS Code open. LAW runs its own tunnel on Microsoft Dev Tunnels (the
service behind VS Code's port forwarding) with Microsoft's free `devtunnel` tool, which `./install.sh` installs;
sign in with GitHub once (the installer offers it, or Console → Settings → Port forwarding → Sign in with GitHub).

- **Console → Settings → Port forwarding**: add a port, change its number, turn it on or off, make it **Private**
  (only your GitHub account can open it; the default) or **Public** (anyone with the link), and choose how long it
  stays open (always, or 1 hour to 1 week; LAW closes it on time and tells you on Telegram).
- **Same link every time**: LAW keeps one tunnel, so a port's address never changes, and ports that are on come back
  by themselves after the Mac restarts.
- **Telegram**: `/portforward` lists the ports and their links; `/portforward default` opens the Console (8100) if it
  is not open yet and sends its link; `/portforward 3000` opens another port; `/portforward off 3000` closes one; `/portforward login` gives a GitHub code when
  the tunnel's sign-in has expired. LAW checks the sign-in every ten minutes while a port is open; when it has expired,
  LAW starts the GitHub device sign-in itself and Tony sends you the page and the code (a new code hourly, three at
  most), then restarts the tunnel a minute after you have entered it.
- **Terminal**: `law tunnel` lists, `law tunnel 3000` opens, `law tunnel 3000 --off` closes.

The Console has no login, so a public 8100 lets anyone with the link control LAW: keep it private unless you mean it.

## Use this Mac as an offline AI server for other machines

Everything LAW needs runs on this Mac, so another laptop on the same Wi-Fi can use its AI to write code **with no
internet at all** (for example a home router that isn't connected to the internet). Verified on 2026-10-20 by running
OpenCode in a sandbox with internet blocked: it wrote and tested code using only this Mac's model.

### Before you go offline (once, on the other machine, with internet)

1. Install **OpenCode** (the coding agent): `brew install opencode` (macOS/Linux) or `npm install -g opencode-ai` (any OS).
2. Install the tools your projects need (Python, Node, JDK, `pytest`, `npm install` in each project, …).
   Offline, the AI can still write code, but **nothing can be downloaded**, so dependencies must already be there.
3. Optional: VS Code with the **Continue** extension (see below), also installed while online.

### At home without internet

1. Connect both machines to the same Wi-Fi.
2. On this Mac, check the server is up and note its address:

   ```bash
   law doctor        # all "up"; the address is shown under "LAN access"
   ```

   The Mac's name is `<mac-name>.local` (e.g. `my-macbook.local`); it works without internet
   (Bonjour). If the name doesn't resolve, use the IP address from `law doctor` instead.
3. On the other machine, run the one-line setup this Mac serves (writes the OpenCode config and settings into your shell
   profile; safe to run again):

   ```bash
   curl -fsSL http://<mac-name>.local:8100/client/install.sh | sh
   ```

4. Open a **new** terminal on the other machine, go to your project and start the agent:

   ```bash
   cd ~/code/my-project
   opencode
   ```

   It uses this Mac's coding model (Qwen4-35B-A3B) and edits the files **on the other machine**.

5. Check, if anything seems off:

   ```bash
   curl http://<mac-name>.local:8000/v1/models     # lists the models: the network path works
   ```

### VS Code (Continue extension)

In Continue's config (`~/.continue/config.yaml`):

```yaml
models:
  - name: LAW Qwen4 (home server)
    provider: openai
    model: qwen4-35b-a3b-oq6e-mtp
    apiBase: http://<mac-name>.local:8000/v1
    apiKey: local
    roles: [chat, edit, apply]
```

### Claude Code (optional)

Claude Code can also use this Mac's Anthropic-compatible endpoint. Install and start it once while online, then:

```bash
export ANTHROPIC_BASE_URL=http://<mac-name>.local:8000
export ANTHROPIC_AUTH_TOKEN=local
export ANTHROPIC_MODEL=qwen4-35b-a3b-oq6e-mtp
export ANTHROPIC_SMALL_FAST_MODEL=qwen4-35b-a3b-oq6e-mtp
export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
claude
```

OpenCode is the recommended client offline: it is open source and the setup above was tested with internet blocked.

### Good to know

- The Mac holds **one large model at a time**. While it runs a heavy job (an agent, an image or video), a request for a
  *different* large model gets a "cannot load … memory" error; retry when `law jobs` shows it finished, or use the
  model that's already loaded.
- `law code` / `law agent` jobs (and Telegram `/code`) run on **this Mac's** files in `~/SourceCode`. To work on the
  other machine's files, use OpenCode/Continue there as above.
- The `law` command also works from the other machine for non-coding jobs (images, music, questions):
  `export LAW_SERVER=http://<mac-name>.local:8100` (set by the setup script) and install `law` with
  `uv tool install --python 3.12 <path-to-v6>` while online.
- No login is needed on the LAN (owner's choice); don't run LAW on untrusted networks.

## Software the agents build can use LAW

Apps the agents build may call LAW at runtime (the development rules tell them how; ADR-0018 and the dev spec):

- **LLM**: `http://<host>:8000/v1` (OpenAI-compatible) with LAW's fast model; from a Docker container the Mac is
  `host.docker.internal`. HTTP 507 means another model holds LAW's memory (e.g. an agent is working): busy, not an
  answer. The first call after idle loads the model (~10 s).
- **Web search**: SearXNG on port 8888.
- **Message the owner**: `law send --message "…"` on the Mac, or from a container
  `POST http://host.docker.internal:8100/send` with `{"text": "…"}` (Telegram, allow-listed chats only; no bot token
  in the project).

## Where things live

| Location | What | Survives a format? |
|---|---|---|
| `v6/` (git) | Code, `settings/` (models, ports, roles), `knowledge/`, `trained/`, docs | Yes, via git |
| `~/LAW/` | Models, caches, containers, generated media, logs, secrets (`state/.env`) | No, and that's fine |
| LAW Console → **Overview** | CPU, memory, GPU and storage (each with its icon), the chip temperature as a thermometer (with the chip average, SSD and battery), each fan as a spinning turbine whose speed follows the fan's rpm, the models in memory and the queue | — |
| LAW Console → **Agents** | Live health of every running job (working / thinking / stalled / stuck / on hold / failed), its step, last actions, to-do progress and the model's activity, with Retry / Skip / Restart / Cancel, **Hold / Resume** (a held request keeps its place and its work; a running step stops and runs again on resume) and, when more than one request is live, **Run now** (holds the running request, runs this one first, then resumes the held one by itself) | — |
| `<project>/.law/` | A project's brief, requests, research, plan, progress and bug list (commit it with the project) | With the project |
| `<project>/qa/` | QA's regression pack: black-box checks of the product, re-run every QA round (written by QA only) | With the project |
| LAW Console → **Projects** | A Jira-style board per project, built from what the agents record (stages and their logs, the coder's `PLAN.md` tickets and commits, `BUGS.md`): proposal, QA, development, bug fixes, your approvals, with notes | — |
| LAW Console, any tab | A pop-up for each approval waiting for you (a project's Go / No go or All good / Needs changes, a lead note's Approve / Drop) that stays until you answer it, here or in Telegram, or hide it; the header shows how many are waiting | — |
| `~/LAW/boards/` (or the folder you chose) | Draw tab boards, as `.tldr` files | Copy them, or pick iCloud Drive |
| `<project>/docs/proposal/` or `~/LAW/outputs/docs/` | `/proposal` research, Markdown source, diagrams, wireframes, PDF | With the project |

Disk use is bounded: the LLM's SSD prompt cache is capped by `machine.llm_ssd_cache_gb` in
`settings/registry.yaml` (default 20 GB), agent build caches (Maven, npm, Gradle, pip, uv) go to `~/LAW/cache`,
and `law reclaim` removes retired models, stale downloads and old logs. History is kept for 14 days by default
(`retention:` in the registry: finished jobs, agent conversations, logs, trash), pruned every 6 hours. The
Console's **Storage** tab shows every cache with its size and what clearing it costs, clears them with a
button, and edits the retention and the prompt-cache limit.

Things you create in Open WebUI (model presets, prompts, tools, functions, knowledge-base definitions) are kept
in the repo with `law save`, which writes `settings/openwebui/`, refuses to save if it finds anything that
looks like a secret, and commits locally. `law install` on another Mac adds them back (`law restore-state` does
it on demand). Valves, chats, users and uploaded documents are not exported.

No secrets are ever stored in the repo. To reset everything machine-local: `law uninstall && rm -rf ~/LAW`.

## Docs

- [Quick start](docs/QUICKSTART.md): first 10 minutes
- [Runbook](docs/RUNBOOK.md): operate, update, troubleshoot
- [Architecture](docs/ARCHITECTURE.md) and [decision records](docs/adr/)
- [Research](RESEARCH.md): why these models and tools
- [Documentation page](docs/index.html): all of the above on one page (open it in a browser)
