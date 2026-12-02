# Quick start

## 1. Check it's healthy

```bash
law doctor
```

All rows should say **up**. On the Mac itself, the services are at:

```
Chat / Open WebUI : http://127.0.0.1:3000
LLM API           : http://127.0.0.1:8000/v1
Dashboard         : http://127.0.0.1:3010
LAW Console       : http://127.0.0.1:8100
```

From your other devices, use the Mac's address instead of `127.0.0.1`: the bottom of `law doctor`'s output prints
it, or use the Mac's network name, `http://<mac-name>.local:3000`.

Open the **LAW Console** at `http://127.0.0.1:8100` (or the Mac's address from another device): live CPU/memory/GPU/storage of the Mac,
running jobs with a Cancel button, persona editing, and Telegram settings.

## 2. Ask something

```bash
law ask "Compare leasing vs buying a company car for a 10-person firm"
law ask --role architect "Design a document-approval workflow for a small bank"
law ask --quick "What is 17% of 2,340?"      # skips the review loop for quick questions
```

By default every answer is drafted, reviewed by an independent model, and revised if the review finds gaps.
Progress lines (`… stage 2/3: judge`) show where it is.

Roles: `assistant` (default), `architect`, `coder`, `reviewer`, `writer`, `analyst`, `designer`, `researcher`, `operator`.

## 3. Create things

```bash
law image "A clean isometric illustration of a data centre, pastel colours"
law edit photo.jpg "Remove the background and make it pure white"
law tts "Good morning. Here is today's summary."
law stt meeting.m4a
law music "Calm lo-fi piano for focus" --duration 60
law video "A paper boat drifting down a rain-soaked street at dusk, cinematic" --seconds 5
law video --image boat.png "The boat slowly drifts forward as rain falls"
```

Video uses Wan 2.2 (14B) and takes several minutes per clip; it runs one at a time in the queue.

Files land in `~/LAW/outputs/{images,audio,video,docs}`; the command prints the path.

## 4. Code with an agent

```bash
mkdir -p ~/SourceCode/expense-tracker
law code --dir ~/SourceCode/expense-tracker "Build a FastAPI expense tracker with SQLite, tests and a README"
```

## 5. Let an agent use your Mac

The **operator** role can open apps, play music, change the volume, run Shortcuts and take screenshots to check its work.

```bash
law agent operator "Play some calm jazz on Spotify and set the volume to 25%"
```

macOS asks once for permission (Accessibility, Automation, Screen Recording) the first time each app is controlled.
Approve it in System Settings → Privacy & Security.

## 6. Telegram

1. In Telegram, talk to **@BotFather** → `/newbot` → copy the token.
2. Get your numeric user ID from **@userinfobot**.
3. Put both in LAW and restart the bot:

   ```bash
   ./install.sh --secrets my-secrets.env   # file with LAW_TELEGRAM_TOKEN=... and LAW_TELEGRAM_USER_IDS=...
   ```

4. Message your bot: plain text to ask, a voice note to talk, a photo with a caption. Tap the menu button next to the
   attachment icon (or send `/help`) for every command: `/image`, `/edit` (photo caption), `/video`, `/animate` (photo
   caption), `/music` (add `lyrics:` for your own words, and a duration like `90s`), `/say`, `/code`, `/agent`, `/search`,
   `/jobs`, `/cancel`. While Tony works, its status message shows live thinking.

## 7. Build a project end to end

1. Send `/project init`, fill in the template Tony returns (name, stack, who will use it, what it must do) and
   send it back. For a book, report or paper, send `/rnd init` instead; its template asks who the readers are.
2. Tony researches and emails a proposal PDF that is also the build spec (features with acceptance criteria, the
   app flow screen by screen, a design brief, the data and who may see it, the build order); press **Go** to build
   (or **No go** with what to change). The same question also pops up in the LAW Console, on any tab, until you answer it
   there or in Telegram. A book's template has `code:` for working code, which gets its own repo.
3. The agents set up the tools, build milestone by milestone (one fresh session per ticket, each checked by LAW's own run of `.law/check.sh`), then run review rounds: black-box **QA** tests the
   running product against your requirements and files bugs, the coder fixes them, QA retests. Follow it on the
   Console's **Projects** board.
4. While it builds: `/note <project> <text>` tells the agent something; `/bugfix <project> <what goes wrong>` reports a
   bug; `/qa <project>` re-tests the product whenever you want (QA never runs on a schedule).
5. You get a handover document (with a "check on your phone" list and the steps only you can do, such as a test on
   a real device or a store submission) and verify: **All good** or **Needs changes**.
6. Done with a project, or started one by mistake? `/scrap <project>` removes it (asks first; the folder goes to
   LAW's trash).

## 8. Use it from another computer

```bash
export LAW_SERVER=http://<mac-name>.local:8100
law ask "…"        # runs on the AI Mac
```

Any OpenAI-compatible app can use `http://127.0.0.1:8000/v1` on the Mac (from another computer, the Mac's
address in place of `127.0.0.1`) with any API key.
