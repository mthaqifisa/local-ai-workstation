"""Telegram bot: the primary channel. Thin adapter over the LAW job API.

Internet-reachable, so it answers only the allow-listed numeric user IDs in ~/LAW/state/.env
(LAW_TELEGRAM_USER_IDS). This is an allow-list, not a login.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from law import board, bugs, deliver, improve, lead, projects, registry, secrets
from law.paths import LawPaths, display
from law.project_memory import ProjectMemory
from law.tg_format import to_telegram_html

log = logging.getLogger("law.telegram")


class LawBot:
    def __init__(self, token: str, allowed: set[int], api_base: str, delivered: Path | None = None,
                 notify_sources: set[str] | None = None, history: Path | None = None) -> None:
        self.bot = Bot(token)
        self.dp = Dispatcher()
        self.allowed = allowed
        self.api = api_base.rstrip("/")
        self.delivered = Delivered(delivered or LawPaths.from_env().state / "telegram-delivered.txt")
        self.history = ChatHistory(history or LawPaths.from_env().state / "telegram-chats")
        self.improvements = improve.Improvements(LawPaths.from_env())
        self._tasks: set[asyncio.Task[None]] = set()
        self.notify_sources = notify_sources or set()
        self.pending: dict[int, tuple[str, str]] = {}  # chat -> (project, action) waiting for the owner's note
        self.following: set[str] = set()  # jobs whose progress this process is streaming to a chat
        self.leads = lead.Leads(LawPaths.from_env())
        self.lead_edit: dict[int, str] = {}  # chat -> lead draft waiting for the owner's own wording
        self._wire()

    def _ok(self, message: Message) -> bool:
        return message.from_user is not None and message.from_user.id in self.allowed

    def _wire(self) -> None:
        dp = self.dp

        @dp.message(Command("start", "help"))
        async def help_(message: Message) -> None:
            if self._ok(message):
                await self._send(message.chat.id, HELP_TEXT)

        @dp.message(Command("new"))
        async def new(message: Message) -> None:
            if self._ok(message):
                self.history.clear(message.chat.id)
                await self._send(message.chat.id, "🆕 New conversation: Tony has forgotten the earlier messages.")

        @dp.message(Command("ask"))
        async def ask(message: Message, command: CommandObject) -> None:
            if self._ok(message) and command.args:
                await self._job(message, "ask", {"prompt": command.args, "role": "assistant"})

        @dp.message(Command("code"))
        async def code(message: Message, command: CommandObject) -> None:
            if not self._ok(message) or not command.args:
                return
            args = command.args.strip()
            if args.lower() == "init" or re.match(r"(?i)new\s*\n", args):  # a template, not "/code newsletter ..."
                await self._start_project(message, args, "code")
                return
            await self._job(message, "task", {"role": "coder", **split_dir(args)})

        @dp.message(Command("rnd"))
        async def rnd(message: Message, command: CommandObject) -> None:
            if self._ok(message):
                await self._start_project(message, (command.args or "init").strip(), "rnd")

        @dp.message(Command("project"))
        async def project(message: Message, command: CommandObject) -> None:
            if self._ok(message):
                await self._start_project(message, (command.args or "init").strip(), "project")

        for name in ("go", "nogo", "changes", "allgood", "resume", "push", "email"):
            self._wire_decision(name)

        @dp.message(Command("note"))
        async def note(message: Message, command: CommandObject) -> None:
            if not self._ok(message):
                return
            pid, _, text = (command.args or "").strip().partition(" ")
            if not pid or not text.strip():
                await self._send(message.chat.id, "Usage: `/note <project> [ticket] <what the agent should know>` "
                                                  "(a finished ticket gets a follow-up ticket)")
                return
            try:
                project = projects.Projects(LawPaths.from_env()).get(pid)
            except KeyError as exc:
                await self._send(message.chat.id, str(exc))
                return
            first, _, rest = text.strip().partition(" ")
            ticket = first if TICKET_ID.match(first) and rest.strip() else None  # `/note <project> DB-4 <text>`
            text = rest.strip() if ticket else text
            how = board.deliver_note(Path(project.dir), ticket, text)
            board.add_note(LawPaths.from_env(), project.id, text, ticket=ticket, author="owner (Telegram)")
            await self._send(message.chat.id, f"📨 Noted for **{project.name}**: {how}.")

        @dp.message(Command("bugfix", "amend"))
        async def bugfix(message: Message, command: CommandObject) -> None:
            if not self._ok(message):
                return
            pid, _, text = (command.args or "").strip().partition(" ")
            if not pid:
                await self._send(message.chat.id, "Usage: `/bugfix <project> <what goes wrong, and what you expected>`"
                                                  ", or `/bugfix <project>` to fix every open bug")
                return
            try:
                project = projects.Projects(LawPaths.from_env()).get(pid)
            except KeyError as exc:
                await self._send(message.chat.id, str(exc))
                return
            if not text.strip():  # fix what QA (or earlier reports) left open
                if not bugs.unresolved(Path(project.dir)):
                    await self._send(message.chat.id, f"✅ **{project.name}** has no open bugs.")
                elif await self._project_busy(project.id):
                    await self._send(message.chat.id, f"⏳ **{project.name}** is busy; QA rounds take its open bugs.")
                else:
                    await self._submit(message.chat.id, "project_bugfix", {"project": project.id})
                return
            title, _, details = text.strip().partition("\n")
            bug = bugs.add(Path(project.dir), title, details, reporter="owner")
            if await self._project_busy(project.id):  # a build is running: the agent at work takes it now
                ProjectMemory(Path(project.dir)).add_note(
                    f"The owner reported {bug.id} (in .law/BUGS.md): {bug.title}. Finish your current step, then fix "
                    f"it with a test, set its status to fixed, and carry on. QA retests it in the next QA round.")
                await self._send(message.chat.id, f"🐞 **{bug.id}** logged for **{project.name}**. A build is running: "
                                                  "the agent fixes it after its current step, and QA retests it.")
                return
            await self._send(message.chat.id, f"🐞 **{bug.id}** logged for **{project.name}**: fixing it now; QA "
                                              "retests the product after the fix.")
            await self._submit(message.chat.id, "project_bugfix", {"project": project.id})

        @dp.message(Command("handover"))
        async def handover(message: Message, command: CommandObject) -> None:
            if not self._ok(message):
                return
            pid = (command.args or "").strip()
            if not pid:
                await self._send(message.chat.id, "Usage: `/handover <project>`: update its hand-over (new "
                                                  "screenshots) and email it again")
                return
            try:
                project = projects.Projects(LawPaths.from_env()).get(pid)
            except KeyError as exc:
                await self._send(message.chat.id, str(exc))
                return
            if await self._project_busy(project.id):
                await self._send(message.chat.id, f"⏳ **{project.name}** is busy; send /handover when it is done.")
                return
            await self._submit(message.chat.id, "project_handover", {"project": project.id})

        @dp.message(Command("qa"))
        async def qa(message: Message, command: CommandObject) -> None:
            if not self._ok(message):
                return
            pid = (command.args or "").strip()
            if not pid:
                await self._send(message.chat.id, "Usage: `/qa <project>`: QA tests the product now and reports bugs")
                return
            try:
                project = projects.Projects(LawPaths.from_env()).get(pid)
            except KeyError as exc:
                await self._send(message.chat.id, str(exc))
                return
            if await self._project_busy(project.id):
                await self._send(message.chat.id, f"⏳ **{project.name}** is busy; QA runs in its review rounds.")
                return
            await self._submit(message.chat.id, "project_qa", {"project": project.id})

        @dp.message(Command("projects"))
        async def projects_(message: Message) -> None:
            if self._ok(message):
                rows = projects.Projects(LawPaths.from_env()).all()
                lines = [f"`{p.id}` v{p.version}: {p.state.replace('_', ' ')}" for p in rows]
                await self._send(message.chat.id, "**Projects**\n" + ("\n".join(lines) or "none yet: `/code init`"))

        @dp.callback_query(F.data.startswith("j|"))
        async def job_button(query: CallbackQuery) -> None:
            if query.from_user.id not in self.allowed or not query.data or not isinstance(query.message, Message):
                return
            _, action, job_id = query.data.split("|", 2)
            await query.answer()
            await query.message.edit_reply_markup(reply_markup=None)
            await self._job_action(query.message.chat.id, job_id, action)

        @dp.message(Command("hardreset"))
        async def hardreset(message: Message) -> None:
            if not self._ok(message):
                return
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🧨 Reset now", callback_data="r|yes"),
                InlineKeyboardButton(text="Keep everything", callback_data="r|no")]])
            await self.bot.send_message(message.chat.id, to_telegram_html(HARD_RESET_TEXT), parse_mode="HTML",
                                        reply_markup=markup)

        @dp.message(Command("scrap"))
        async def scrap(message: Message, command: CommandObject) -> None:
            if not self._ok(message):
                return
            pid = (command.args or "").strip().split(" ", 1)[0]
            if not pid:
                await self._send(message.chat.id, "Usage: `/scrap <project>` (asks first)")
                return
            try:
                project = projects.Projects(LawPaths.from_env()).get(pid)
            except KeyError as exc:
                await self._send(message.chat.id, str(exc).strip("'\""))
                return
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🗑 Scrap it", callback_data=f"x|{project.id}"),
                InlineKeyboardButton(text="Keep it", callback_data="x|")]])
            await self.bot.send_message(message.chat.id, to_telegram_html(scrap_question(project.name, project.dir)),
                                        parse_mode="HTML", reply_markup=markup)

        @dp.message(Command("improve"))
        async def improve_cmd(message: Message, command: CommandObject) -> None:
            if not self._ok(message):
                return
            what = (command.args or "").strip()
            if not what:
                await self._send(message.chat.id, "Usage: `/improve <what LAW should do better>`")
                return
            p = self.improvements.add(what, "asked by the owner on Telegram", what, "owner")
            await self._send(message.chat.id, f"🔧 Building improvement {p.id}; you get Apply / Reject when it is "
                                              "built and tested.")

        @dp.callback_query(F.data.startswith("i|"))
        async def improve_button(query: CallbackQuery) -> None:
            if query.from_user.id not in self.allowed or not query.data or not isinstance(query.message, Message):
                return
            _, action, pid = query.data.split("|", 2)
            await query.answer()
            await query.message.edit_reply_markup(reply_markup=None)  # one decision per proposal
            await self._send(query.message.chat.id, await self._improve_decide(pid, action))

        @dp.callback_query(F.data.startswith("l|"))
        async def lead_button(query: CallbackQuery) -> None:
            if query.from_user.id not in self.allowed or not query.data or not isinstance(query.message, Message):
                return
            _, action, draft_id = query.data.split("|", 2)
            await query.answer()
            await query.message.edit_reply_markup(reply_markup=None)  # one decision per draft
            chat = query.message.chat.id
            if action == "edit":
                self.lead_edit[chat] = draft_id
                await self._send(chat, "Reply with the note the agent should get (or `drop`).")
                return
            await self._send(chat, self._lead_decide(draft_id, "approved" if action == "approve" else "dropped"))

        @dp.callback_query(F.data.startswith("r|"))
        async def reset_button(query: CallbackQuery) -> None:
            if query.from_user.id not in self.allowed or not query.data or not isinstance(query.message, Message):
                return
            await query.answer()
            await query.message.edit_reply_markup(reply_markup=None)  # one answer per question
            chat = query.message.chat.id
            if query.data != "r|yes":
                await self._send(chat, "Nothing was reset.")
                return
            status = await self.bot.send_message(chat, "🧨 resetting: stopping jobs, then clearing (a few minutes)…")
            reply = {"chat_id": chat, "status_id": status.message_id}
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(1800, connect=10)) as client:
                    r = await client.post(f"{self.api}/reset")
                    r.raise_for_status()
                    done = r.json()
            except (httpx.HTTPError, ValueError) as exc:
                await self._edit(reply, f"reset failed: {exc}")
                return
            self.pending.pop(chat, None)
            await self._edit(reply, reset_summary(done), rich=True)

        @dp.callback_query(F.data.startswith("x|"))
        async def scrap_button(query: CallbackQuery) -> None:
            if query.from_user.id not in self.allowed or not query.data or not isinstance(query.message, Message):
                return
            await query.answer()
            await query.message.edit_reply_markup(reply_markup=None)  # one answer per question
            await self._scrap(query.message.chat.id, query.data.split("|", 1)[1])

        @dp.callback_query(F.data.startswith("p|"))
        async def decision_button(query: CallbackQuery) -> None:
            if query.from_user.id not in self.allowed or not query.data or not isinstance(query.message, Message):
                return
            _, action, pid = query.data.split("|", 2)
            await query.answer()
            chat = query.message.chat.id
            await query.message.edit_reply_markup(reply_markup=None)  # one decision per question
            await self._decide(chat, pid, action, "")

        @dp.message(Command("agent"))
        async def agent(message: Message, command: CommandObject) -> None:
            if not self._ok(message):
                return
            parts = (command.args or "").split(maxsplit=1)
            if len(parts) < 2:
                await self._send(message.chat.id, "Usage: `/agent <role> <task>` — see /roles")
                return
            await self._job(message, "task", {"role": parts[0], **split_dir(parts[1])})

        @dp.message(Command("proposal"))
        async def proposal(message: Message, command: CommandObject) -> None:
            if self._ok(message) and command.args:
                await self._job(message, "proposal", proposal_args(command.args), file_field="pdf")

        @dp.message(Command("image"))
        async def image(message: Message, command: CommandObject) -> None:
            if self._ok(message) and command.args:
                await self._job(message, "image", {"prompt": command.args}, file_field="image")

        @dp.message(Command("video"))
        async def video(message: Message, command: CommandObject) -> None:
            if self._ok(message) and command.args:
                await self._job(message, "video", {"prompt": command.args}, file_field="video")

        @dp.message(Command("film"))
        async def film(message: Message, command: CommandObject) -> None:
            if self._ok(message) and command.args:
                await self._job(message, "film", {"prompt": command.args}, file_field="video")

        @dp.message(Command("music"))
        async def music(message: Message, command: CommandObject) -> None:
            if self._ok(message) and command.args:
                await self._job(message, "song", {"prompt": command.args, "duration": 60}, file_field="audio")

        @dp.message(Command("say"))
        async def say(message: Message, command: CommandObject) -> None:
            if self._ok(message) and command.args:
                await self._job(message, "tts", {"text": command.args, "ephemeral": True}, file_field="voice")

        @dp.message(Command("search"))
        async def search(message: Message, command: CommandObject) -> None:
            if self._ok(message) and command.args:
                await self._job(message, "ask", {"prompt": f"Search the web and answer with sources: {command.args}",
                                                 "role": "researcher"})

        @dp.message(Command("status"))
        async def status(message: Message, command: CommandObject) -> None:
            """`/status`: a dashboard picture of the Mac's health (CPU, GPU, memory, battery, temperatures, fans,
            storage) and what each agent is doing, on which project and ticket, and for how long.
            `/status text` sends the same as text (also the fallback when the picture cannot be drawn)."""
            if not self._ok(message):
                return
            async with httpx.AsyncClient(timeout=30) as client:
                mac = (await client.get(f"{self.api}/machine")).json()
                agents = (await client.get(f"{self.api}/agents")).json()
            if (command.args or "").strip().lower() != "text":
                from law import status_report

                try:
                    png = await status_report.render(mac, agents)
                except RuntimeError as exc:
                    log.warning("status picture: %s", exc)
                else:
                    await self.bot.send_photo(message.chat.id, BufferedInputFile(png, "status.png"))
                    return
            await self._send(message.chat.id, status_text(mac, agents))

        @dp.message(Command("roles"))
        async def roles_(message: Message) -> None:
            if self._ok(message):
                await self._send(message.chat.id, roles_text())

        @dp.message(Command("jobs", "job"))  # /job: the singular is a common slip
        async def jobs(message: Message, command: CommandObject) -> None:
            """`/jobs`: what is running (and what failed today) with health; `/jobs <keyword>`: details + buttons."""
            if not self._ok(message):
                return
            query = (command.args or "").strip()
            async with httpx.AsyncClient(timeout=20) as client:
                data = (await client.get(f"{self.api}/agents", params={"q": query})).json()
            found = data.get("jobs", [])
            if not query:
                lines = [job_line(j) for j in found] or ["Nothing running, and nothing failed today."]
                await self._send(message.chat.id, "**Jobs**\n" + "\n".join(lines) +
                                 "\n\nDetails and buttons: `/jobs <project or keyword>`")
                return
            if not found:
                await self._send(message.chat.id, f"No running or recent job matches `{query}`.")
                return
            for j in found[:3]:
                await self._ask(message.chat.id, job_card(j, data.get("model") or {}),
                                {"job": j["id"], "actions": j.get("actions", [])})

        @dp.message(Command("retry"))
        async def retry(message: Message, command: CommandObject) -> None:
            if not self._ok(message):
                return
            job_id = (command.args or "").strip()
            if not job_id:
                await self._send(message.chat.id, "Usage: `/retry <job id>` (see /jobs)")
                return
            await self._job_action(message.chat.id, job_id, "retry")

        @dp.message(Command("cancel"))
        async def cancel(message: Message, command: CommandObject) -> None:
            if not self._ok(message):
                return
            job_id = (command.args or "").strip()
            async with httpx.AsyncClient(timeout=10) as client:
                if not job_id:  # newest unfinished job
                    data = (await client.get(f"{self.api}/jobs", params={"limit": 30})).json()
                    live = [j for j in data if j.get("parent") is None and j["status"] in LIVE]
                    job_id = live[0]["id"] if live else ""
                if not job_id:
                    await self._send(message.chat.id, "Nothing is running.")
                    return
                r = await client.post(f"{self.api}/jobs/{job_id}/cancel")
            reply = f"Cancelling `{job_id}`." if r.status_code == 200 else f"No job `{job_id}`."
            await self._send(message.chat.id, reply)

        @dp.message(F.voice | F.audio)
        async def voice_note(message: Message) -> None:
            if not self._ok(message):
                return
            media = message.voice or message.audio
            if media is None:
                return
            path = await self._download(media.file_id, "ogg", "audio", keep=False)
            await self._job(message, "stt", {"audio": path, "delete_audio": True}, then="ask")

        @dp.message(F.photo)
        async def photo(message: Message) -> None:
            if not self._ok(message) or not message.photo:
                return
            path = await self._download(message.photo[-1].file_id, "jpg", "images")
            caption = (message.caption or "").strip()
            verb, _, rest = caption.partition(" ")
            if verb in {"/edit", "/animate"} and not rest.strip():
                await self._send(message.chat.id, f"Add what to do after `{verb}`, e.g. `{verb} make the sky stormy`.")
            elif verb == "/edit":
                await self._job(message, "edit", {"image": path, "prompt": rest.strip()}, file_field="image")
            elif verb == "/animate":
                await self._job(message, "animate", {"prompt": rest.strip(), "image": path}, file_field="video")
            else:
                await self._job(message, "ask", {"prompt": caption or "Describe this image.", "role": "assistant",
                                                 "image": path})

        @dp.message(Command("stopall"))
        async def stop_all(message: Message) -> None:
            if self._ok(message):
                await self._stop_all(message.chat.id)

        @dp.message(Command("portforward"))
        async def port_forward(message: Message, command: CommandObject) -> None:
            if self._ok(message):
                await self._port_forward(message.chat.id, command.args or "")

        @dp.message(F.text)
        async def text(message: Message) -> None:
            if not self._ok(message) or not message.text:
                return
            if message.chat.id in self.lead_edit and not message.text.startswith("/"):
                draft_id, words = self.lead_edit.pop(message.chat.id), message.text.strip()
                decision = "dropped" if words.lower() == "drop" else "edited"
                await self._send(message.chat.id, self._lead_decide(draft_id, decision, words))
                return
            if message.chat.id in self.pending and not message.text.startswith("/"):
                pid, action = self.pending.pop(message.chat.id)
                note = "" if message.text.strip().lower() == "stop" else message.text.strip()
                await self._submit(message.chat.id, "project_step",
                                   {"project": pid, "action": action, "note": note, "chat": message.chat.id})
                return
            if message.text.startswith("/"):
                await self._send(message.chat.id, "Unknown command. Send /help for the list.")
                return
            if STOP_ASK.search(message.text):  # a stop asked in words is done, not just answered (seen 2026-12-08:
                await self._stop_all(message.chat.id)  # the chat model replied "I have stopped all work" and nothing
                return  # stopped)
            if await self._repeated(message.chat.id, message.text):
                await self._send(message.chat.id, "♻️ Same message as a moment ago, and that one is in hand, so I did "
                                                  "not start it again.")
                return
            await self._job(message, "ask", {"prompt": message.text, "role": "assistant"})

    def _lead_decide(self, draft_id: str, decision: str, text: str = "") -> str:
        """Record the owner's decision on a lead draft; approved or edited notes reach the agent at its next step."""
        done = self.leads.decide(draft_id, decision, text if decision == "edited" else "")
        if done is None:
            return "That lead note was already decided."
        return {"approved": "✅ Sent to the agent.", "edited": "✏️ Your wording was sent to the agent.",
                "dropped": "🗑 Dropped; the agent carries on with LAW's usual nudges.",
                "outdated": "📌 That ticket is already done, so the note was not sent (it was about that ticket)."
                }[done.status]

    async def watch_leads(self, poll_s: float = 15.0) -> None:
        """Send each new lead draft to the owner with Approve / Edit / Drop. Drafts wait for the owner's answer."""
        while True:
            try:
                for draft in self.leads.unsent():
                    markup = InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="✅ Approve", callback_data=f"l|approve|{draft.id}"),
                        InlineKeyboardButton(text="✏️ Edit", callback_data=f"l|edit|{draft.id}"),
                        InlineKeyboardButton(text="🗑 Drop", callback_data=f"l|drop|{draft.id}")]])
                    for chat in self.allowed:
                        await self.bot.send_message(chat, to_telegram_html(lead.message(draft)), parse_mode="HTML",
                                                    disable_web_page_preview=True, reply_markup=markup)
                    self.leads.mark_sent(draft)
            except Exception:  # never let a bad draft file or a Telegram hiccup stop the watcher
                log.exception("lead watcher round failed")
            await asyncio.sleep(poll_s)

    async def _improve_decide(self, pid: str, action: str) -> str:
        """Apply: merge the branch, push, reinstall (detached, since it restarts this bot). Reject: delete it."""
        try:
            p = self.improvements.get(pid)
            if action != "apply":
                self.improvements.reject(p)
                return f"🗑 Improvement {pid} rejected; its branch is deleted."
            self.improvements.apply(p)
        except (KeyError, ValueError, RuntimeError) as exc:
            return f"Improvement {pid}: {exc}"
        paths = LawPaths.from_env()
        log_file = paths.logs / f"improve-{pid}.log"
        with log_file.open("a") as out:
            await asyncio.create_subprocess_exec(
                "/bin/sh", "-c", f'git -C "{paths.repo}" push -q origin HEAD; '
                f'"{paths.runtime / "law-venv" / "bin" / "law"}" install',
                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        return f"✅ Improvement {pid} merged; pushing and reinstalling now (log: {display(log_file)})."

    async def watch_improvements(self, poll_s: float = 20.0) -> None:
        """Start a build for each new proposal, record finished builds, offer ready ones with Apply / Reject."""
        while True:
            try:
                for p in self.improvements.all():
                    if p.status != "building":
                        continue
                    if not p.job:
                        folder = self.improvements.prepare(p)
                        async with httpx.AsyncClient(timeout=30) as client:
                            r = await client.post(f"{self.api}/jobs", json={
                                "kind": "task", "payload": improve.build_payload(p, folder), "source": "improve"})
                        p.job = r.json()["id"]
                        self.improvements.save(p)
                        await self._broadcast(f"🔧 Building an improvement ({p.id}): {p.problem}")
                        continue
                    job = await self._get(p.job)
                    if job and job.get("status") in TERMINAL:
                        result = job.get("result") or {}
                        self.improvements.built(p, str(job.get("status")),
                                                str(result.get("answer") or job.get("error") or ""))
                for p in self.improvements.to_notify():
                    markup = InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="✅ Apply", callback_data=f"i|apply|{p.id}"),
                        InlineKeyboardButton(text="🗑 Reject", callback_data=f"i|reject|{p.id}")]]) \
                        if p.status == "ready" else None
                    for chat in self.allowed:
                        await self.bot.send_message(chat, improve.message(p, LawPaths.from_env()),
                                                    disable_web_page_preview=True, reply_markup=markup)
                    self.improvements.mark_notified(p)
            except Exception:  # a bad proposal or a Telegram hiccup must not stop the watcher
                log.exception("improvement watcher round failed")
            await asyncio.sleep(poll_s)

    async def _repeated(self, chat: int, text: str) -> bool:
        async with httpx.AsyncClient(timeout=30) as client:
            jobs = (await client.get(f"{self.api}/jobs", params={"limit": 50})).json()
        return is_repeat(jobs, chat, text, time.time())

    async def _scrap(self, chat: int, pid: str) -> None:
        """The Scrap button: delete the project through the API (the Console's delete, folder to LAW's trash)."""
        if not pid:
            await self._send(chat, "Nothing was scrapped.")
            return
        async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10)) as client:
            r = await client.delete(f"{self.api}/board/{pid}", params={"code": "true"})
        if r.status_code != 200:
            is_json = r.headers.get("content-type", "").startswith("application/json")
            detail = r.json().get("detail", r.text) if is_json else r.text
            await self._send(chat, f"Couldn't scrap `{pid}`: {detail}")
            return
        await self._send(chat, scrap_summary(r.json()))

    async def _job_action(self, chat: int, job_id: str, action: str) -> None:
        """Retry, skip, restart or cancel a job from a button, then follow it again in this chat."""
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(f"{self.api}/jobs/{job_id}/{action}")
        if r.status_code != 200:
            is_json = r.headers.get("content-type", "").startswith("application/json")
            detail = r.json().get("detail", r.text) if is_json else r.text
            await self._send(chat, f"Couldn't {action} `{job_id}`: {detail}")
            return
        if action == "cancel":
            await self._send(chat, f"Cancelling `{job_id}`.")
            return
        follow = r.json().get("parent") or r.json()["id"]  # a pipeline continues under its root
        label = {"retry": "🔁 retrying", "skip": "⏭ skipped the failed step; continuing",
                 "restart": "🔄 restarting the stuck step"}[action]
        status = await self.bot.send_message(chat, f"{label} `{follow}`")
        reply = {"chat_id": chat, "status_id": status.message_id, "file_field": None, "then": None}
        # followed in the background: awaited here, it held this message for hours and Tony heard nothing else
        # (seen 2026-12-08: the owner's "stop" waited behind a /retry that was still following its job)
        task = asyncio.create_task(self._deliver(follow, reply, again=True))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _port_forward(self, chat: int, arg: str) -> None:
        """`/portforward`: the ports and their links; `/portforward default|<port>`: open it (nothing to do when it
        already is) and send the link; `/portforward off <port>`: close it. LAW's own dev tunnel, no VS Code
        (owner 2026-12-11, law.tunnel); the same settings as Console → Settings → Port forwarding.
        `/portforward login`: a GitHub device code to sign the tunnel in again."""
        from law import tunnel

        t = tunnel.Tunnel(LawPaths.from_env())
        words = arg.split()
        try:
            if not words or words[0].lower() in ("status", "list"):
                await self._send(chat, "🔌 **Port forwarding**\n" + tunnel.describe(await asyncio.to_thread(t.status))
                                 + "\n\n`/portforward default` opens the Console · `/portforward off 3000` closes a "
                                 "port · more choices (public, hours) in Console → Settings")
                return
            if words[0].lower() == "login":
                code = await asyncio.to_thread(t.start_login)
                await self._send(chat, f"🔑 Open {code['url']} and enter `{code['code']}` (GitHub, about 15 minutes). "
                                 "The tunnel picks the sign-in up within ten minutes, or send `/portforward default`.")
                return
            if words[0].lower() == "off":
                port = tunnel.parse_port(words[1] if len(words) > 1 else "")
                entry = t.load()["ports"].get(str(port))
                if not entry or not entry.get("on"):
                    await self._send(chat, f"Port {port} is not open.")
                    return
                hours = entry.get("hours")
                t.set_port(port, on=False, public=bool(entry.get("public")),
                           hours=float(hours) if hours is not None else None)
                await asyncio.to_thread(t.apply)
                await self._send(chat, f"🔒 Port {port} closed. `/portforward {port}` opens it again at the same link.")
                return
            port = tunnel.parse_port(words[0])
            await self._send(chat, f"🔌 Checking port {port}…")
            fwd = await asyncio.to_thread(t.forward, port)
        except tunnel.TunnelError as exc:
            await self._send(chat, f"⚠️ Port forward failed: {exc}")
            return
        entry = t.load()["ports"].get(str(fwd.port), {})
        access = ("public: anyone with the link can open it" if entry.get("public")
                  else "private: open it in a browser signed in to your GitHub account")
        state = "is already open" if fwd.already else "is open now"
        await self._send(chat, f"✅ Port {fwd.port} {state} ({access}):\n{fwd.url}")

    async def _stop_all(self, chat: int) -> None:
        """`/stopall`: cancel every running job and remember them for `/resume` (owner 2026-12-08)."""
        async with httpx.AsyncClient(timeout=15) as client:
            data = (await client.get(f"{self.api}/jobs", params={"limit": 200, "live": "true"})).json()
            roots = [j for j in data if j.get("parent") is None and j.get("status") in LIVE]
            stopped = []
            for job in roots:
                r = await client.post(f"{self.api}/jobs/{job['id']}/cancel")
                if r.status_code == 200:
                    stopped.append({"id": job["id"], "kind": job.get("kind", ""),
                                    "project": (job.get("payload") or {}).get("project", ""), "at": time.time()})
        stopped_file().parent.mkdir(parents=True, exist_ok=True)
        earlier = json.loads(stopped_file().read_text()) if stopped_file().exists() else []
        stopped_file().write_text(json.dumps(earlier + stopped, indent=2))
        if not stopped:
            await self._send(chat, "⏹ Nothing is running." + (f" {len(earlier)} job(s) stopped earlier wait for "
                                                              "/resume." if earlier else ""))
            return
        names = ", ".join(f"`{j['id']}` {j['project'] or j['kind']}" for j in stopped)
        await self._send(chat, f"⏹ Stopped {len(stopped)} job(s): {names}. Their work so far is kept. Send /resume "
                               "to start them again from the step they were on.")

    async def _resume_stopped(self, chat: int) -> None:
        """`/resume` with no project: start again every job `/stopall` stopped, from the step it was on."""
        stopped = json.loads(stopped_file().read_text()) if stopped_file().exists() else []
        if not stopped:
            await self._send(chat, "Nothing was stopped with /stopall. To revive a parked project: "
                                   "`/resume <project> <what to change>`.")
            return
        resumed: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=60) as client:
            for job in stopped:
                r = await client.post(f"{self.api}/jobs/{job['id']}/retry")
                (resumed if r.status_code == 200 else failed).append(job)
        stopped_file().write_text(json.dumps(failed, indent=2))
        lines = [f"▶️ Resumed {len(resumed)} job(s): " + ", ".join(f"`{j['id']}` {j['project'] or j['kind']}"
                                                                 for j in resumed)] if resumed else []
        if failed:
            lines.append(f"Could not resume: {', '.join(j['id'] for j in failed)} (see /jobs).")
        await self._send(chat, " ".join(lines))

    async def _start_project(self, message: Message, args: str, mode: str) -> None:
        """`init` sends the template for this mode; a filled template (`new ...`) starts the project."""
        if args.lower() == "init":
            await self._send(message.chat.id, projects.INTROS[mode])
            await self.bot.send_message(message.chat.id, f"<pre>{projects.TEMPLATES[mode]}</pre>", parse_mode="HTML")
            return
        try:
            fields = projects.parse_template(args)
        except projects.TemplateError as exc:
            await self._send(message.chat.id, f"Not started: {exc}. Send `/{mode} init` for the template.")
            return
        if mode == "rnd":  # a document project: the code flow (plan in the chat, go, tickets), written by the writer
            fields, mode = {**fields, "kind": "document"}, "code"
        await self._submit(message.chat.id, "project_new", {"fields": fields, "chat": message.chat.id, "mode": mode})

    def _wire_decision(self, action: str) -> None:
        """/go <project>, /nogo <project> [what to change], /changes <project> <what>, /allgood, /resume, /push."""

        @self.dp.message(Command(action))
        async def handler(message: Message, command: CommandObject) -> None:
            if not self._ok(message):
                return
            pid, _, note = (command.args or "").strip().partition(" ")
            if not pid and action == "resume":  # no project: what /stopall stopped
                await self._resume_stopped(message.chat.id)
                return
            if not pid:
                await self._send(message.chat.id, f"Usage: `/{action} <project>` (see /projects)")
                return
            await self._decide(message.chat.id, pid, action, note.strip())

    async def _decide(self, chat: int, pid: str, action: str, note: str) -> None:
        """Run the decision, or first ask for the note it needs."""
        if action in NEEDS_NOTE and not note:
            self.pending[chat] = (pid, action)
            extra = " Or send `stop` to park the project." if action == "nogo" else ""
            await self._send(chat, f"What should change in **{pid}**? Reply with your notes.{extra}")
            return
        await self._submit(chat, "project_step", {"project": pid, "action": action, "note": note, "chat": chat})

    async def _download(self, file_id: str, ext: str, folder: str, *, keep: bool = True) -> str:
        """A file the owner sent; `keep=False` (a voice note) goes to LAW's tmp folder and is removed once used."""
        file = await self.bot.get_file(file_id)
        if not file.file_path:
            raise RuntimeError("Telegram returned no file path")
        paths = LawPaths.from_env()
        base = paths.outputs / folder / "telegram" if keep else paths.tmp / "voice"
        dest = base / f"tg-{file_id[:16]}.{ext}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        await self.bot.download_file(file.file_path, str(dest))
        return str(dest)

    async def _job(self, message: Message, kind: str, payload: dict[str, Any], *,
                   file_field: str | None = None, then: str | None = None) -> None:
        await self._submit(message.chat.id, kind, payload, file_field=file_field, then=then)

    async def _submit(self, chat: int, kind: str, payload: dict[str, Any], *,
                      file_field: str | None = None, then: str | None = None) -> None:
        """Submit a job that remembers where to reply, then deliver the result (resumable after restarts).
        A chat question carries the recent conversation, so "continue" or "yes" means something."""
        if kind == "ask":
            payload = {**payload, "history": self.history.get(chat)}
        status = await self.bot.send_message(chat, "⏳ queued")
        reply = {"chat_id": chat, "status_id": status.message_id, "file_field": file_field, "then": then}
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(f"{self.api}/jobs", json={"kind": kind, "payload": payload,
                                                            "source": "telegram", "reply_to": reply})
        if r.status_code != 201:
            await self._edit(reply, f"error: {r.text[:200]}")
            return
        job_id = r.json()["id"]
        ahead = await self._ahead_of(job_id)
        if ahead:
            await self._edit(reply, f"⏳ queued: {ahead} job{'s' if ahead > 1 else ''} ahead")
        await self._deliver(job_id, reply)

    async def _project_busy(self, pid: str) -> bool:
        """A pipeline of this project is queued or running."""
        async with httpx.AsyncClient(timeout=30) as client:
            data = (await client.get(f"{self.api}/jobs", params={"limit": 200})).json()
        return any(j.get("parent") is None and j.get("status") in LIVE  # a held pipeline still owns the project
                   and (j.get("payload") or {}).get("project") == pid for j in data)

    async def _ahead_of(self, job_id: str) -> int:
        """Top-level jobs already running or waiting that this one queues behind."""
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                jobs = (await client.get(f"{self.api}/jobs", params={"limit": 100})).json()
        except (httpx.HTTPError, ValueError):
            return 0
        return queued_ahead(jobs, job_id)

    async def _deliver(self, job_id: str, reply: dict[str, Any], *, again: bool = False) -> None:
        """Stream progress, then send the result. `again` delivers a retried job whose first outcome was sent."""
        if (self.delivered.seen(job_id) and not again) or job_id in self.following:
            return
        self.following.add(job_id)
        typing = asyncio.create_task(self._typing(reply["chat_id"]))
        try:
            # following a retried job again: its history is old news, show only what happens from now on
            await self._follow(job_id, reply, since=time.time() - 5 if again else 0.0)
        finally:
            typing.cancel()
            self.following.discard(job_id)

    async def _typing(self, chat: int, every_s: float = 4.5, limit_s: float | None = None) -> None:
        """Telegram's "typing…" in the chat header while Tony works (it fades after ~5 s, so it is renewed). Long
        agent work stops it after a while; its status message keeps showing progress."""
        end = time.monotonic() + (TYPING_LIMIT_S if limit_s is None else limit_s)
        while time.monotonic() < end:
            with contextlib.suppress(Exception):  # cosmetic: never let it disturb delivery
                await self.bot.send_chat_action(chat, "typing")
            await asyncio.sleep(every_s)

    async def _follow(self, job_id: str, reply: dict[str, Any], since: float = 0.0) -> None:
        last, edited = "", 0.0
        while True:  # stream progress; reconnect and poll if the API restarts
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10)) as client, \
                        client.stream("GET", f"{self.api}/jobs/{job_id}/stream") as stream:
                    async for line in stream.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        ev = json.loads(line[6:])
                        if float(ev.get("t", 0)) < since:
                            continue
                        if ev.get("event") == "started" and not last:
                            await self._edit(reply, "working…")
                        msg = ev.get("data", {}).get("message")
                        if ev.get("event") == "progress" and msg and msg != last:
                            last = msg
                            if time.monotonic() - edited >= EDIT_EVERY_S:  # flood control: the latest line wins
                                edited = time.monotonic()
                                await self._edit(reply, f"… {msg}")
            except httpx.HTTPError:
                pass
            final = await self._get(job_id)
            if final and final.get("status") in TERMINAL:
                break
            await asyncio.sleep(3)
        await self._send_result(final, reply)
        self.delivered.add(job_id)
        self.delivered.add(outcome_key(final))

    async def _send_result(self, final: dict[str, Any], reply: dict[str, Any]) -> None:
        from aiogram.types import FSInputFile

        chat = reply["chat_id"]
        result = final.get("result") or {}
        self.history.remember(chat, final)
        if final.get("status") != "done":
            self.delivered.add(stopped_key(final))  # its follower reports this stop; the job watcher need not
            await self._edit(reply, outcome_line(final))
            await self._offer_recovery(chat, final)
            return
        if reply.get("then") == "ask" and result.get("text"):
            await self._edit(reply, f"heard: {result['text'][:300]}")
            async with httpx.AsyncClient(timeout=30) as client:
                status = await self.bot.send_message(chat, "working…")
                follow = {"chat_id": chat, "status_id": status.message_id, "file_field": None, "then": None}
                r = await client.post(f"{self.api}/jobs", json={
                    "kind": "ask", "payload": {"prompt": result["text"], "role": "assistant",
                                               "history": self.history.get(chat)},
                    "source": "telegram", "reply_to": follow})
            if r.status_code == 201:
                await self._deliver(r.json()["id"], follow)
            return
        if result.get("gate"):  # a project question: the PDF (if any), then the question with its buttons
            await self._edit(reply, "done")
            if result.get("pdf"):
                try:
                    await self.bot.send_document(chat, FSInputFile(str(result["pdf"])))
                except Exception:  # the email already has it; the question matters more
                    log.warning("could not attach %s", result["pdf"])
            await self._ask(chat, str(result.get("answer", "")), result["gate"])
            return
        field = reply.get("file_field")
        source = result.get("audio") if field == "voice" else result.get(field) if field else None
        if field and source:
            path = FSInputFile(source)
            await self._edit(reply, "done")
            if field == "image":
                await self.bot.send_photo(chat, path)
            elif field == "video":
                await self.bot.send_video(chat, path)
            elif field == "pdf":
                await self.bot.send_document(chat, path, caption=f"📧 also emailed to {result.get('emailed', 'you')}")
            elif field == "voice":
                await self.bot.send_audio(chat, path, title="Tony")
                await asyncio.to_thread(forget_spoken, Path(source), LawPaths.from_env().tmp)
            else:
                await self.bot.send_audio(chat, path)
            return
        text = str(result.get("answer") or result.get("text") or "done")
        parts = split_message(text, limit=3500)  # split Markdown first; HTML tags add length
        await self._edit(reply, parts[0], rich=True)
        for part in parts[1:]:
            await self._send(chat, part)
        attached = [Path(f) for f in result.get("files") or []]  # Tony's send_file (checked when attached)
        for doc in attached or deliverables(final):  # an agent's documents arrive with its answer, not on request
            try:
                await self.bot.send_document(chat, FSInputFile(str(doc)))
            except Exception:  # the answer names the file; a failed upload must not lose the reply
                log.warning("could not attach %s", doc)

    async def _offer_recovery(self, chat: int, job: dict[str, Any]) -> None:
        """Every failed or cancelled job asks the owner what to do: Retry (and Skip for multi-step jobs)."""
        pipeline = bool((job.get("payload") or {}).get("_stages"))
        actions = ["retry", "skip"] if pipeline else ["retry"]
        text = (f"`{job['id']}` ({job.get('kind')}) stopped. " +
                ("**Retry** runs the failed step again, keeping earlier work; **Skip** carries on without it."
                 if pipeline else "**Retry** runs it again."))
        await self._ask(chat, text, {"job": job["id"], "actions": actions})

    async def _ask(self, chat: int, markdown: str, gate: dict[str, Any]) -> None:
        """A message with buttons: a project decision (`project`) or a job action (`job`: retry, skip, ...)."""
        if "job" in gate:
            buttons = [InlineKeyboardButton(text=JOB_BUTTONS[a], callback_data=f"j|{a}|{gate['job']}")
                       for a in gate.get("actions", []) if a in JOB_BUTTONS]
        else:
            buttons = [InlineKeyboardButton(text=BUTTONS[a], callback_data=f"p|{a}|{gate['project']}")
                       for a in gate.get("actions", []) if a in BUTTONS]
        markup = InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else None
        # A long plan is over Telegram's limit (2026-11-25: a 28-step plan was never delivered and the project
        # waited 4 hours): earlier parts go as plain messages, the last one carries the buttons.
        *head, last = split_message(markdown, limit=3500)
        for part in head:
            await self._send(chat, part)
        try:
            await self.bot.send_message(chat, to_telegram_html(last), parse_mode="HTML",
                                        disable_web_page_preview=True, reply_markup=markup)
        except Exception:  # bad markup: plain text, keep the buttons
            await self.bot.send_message(chat, last, reply_markup=markup)

    async def _send(self, chat: int, markdown: str) -> None:
        """Send Markdown as HTML, split under Telegram's 4,096-character limit (/help is longer)."""
        for part in split_message(markdown, limit=3500):
            try:
                await self.bot.send_message(chat, to_telegram_html(part), parse_mode="HTML",
                                            disable_web_page_preview=True)
            except Exception:  # Telegram rejected the markup: never lose the answer, send it plain
                await self.bot.send_message(chat, part)

    async def _edit(self, reply: dict[str, Any], text: str, *, rich: bool = False) -> None:
        """Update the job's status message in place. Without one (a job submitted elsewhere or resumed after a
        restart) or when it can no longer be edited, send a new one and keep editing that, so progress never
        floods the chat with a message per step."""
        chat, msg = reply["chat_id"], reply.get("status_id")
        body = to_telegram_html(text) if rich else text
        mode = "HTML" if rich else None
        if msg:
            try:
                # progress lines name the pages agents read: never let Telegram turn them into link previews
                await self.bot.edit_message_text(body, chat_id=chat, message_id=msg, parse_mode=mode,
                                                 disable_web_page_preview=True)
                return
            except Exception as exc:
                if "not modified" in str(exc).lower():  # the same text again: nothing to do
                    return
                if is_rate_limited(exc):  # Telegram's flood control: skip this update, never post a new message
                    return
                if rich:  # maybe the markup: try plain text in the same message before giving up on it
                    try:
                        await self.bot.edit_message_text(text, chat_id=chat, message_id=msg,
                                                         disable_web_page_preview=True)
                        return
                    except Exception as plain_exc:
                        if "not modified" in str(plain_exc).lower():
                            return
        try:
            sent = await self.bot.send_message(chat, body, parse_mode=mode, disable_web_page_preview=True)
        except Exception:
            sent = await self.bot.send_message(chat, text, disable_web_page_preview=True)
        reply["status_id"] = sent.message_id  # later updates edit this message

    async def _get(self, job_id: str) -> dict[str, Any] | None:
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.get(f"{self.api}/jobs/{job_id}")
                r.raise_for_status()
                job: dict[str, Any] = r.json()
                return job
        except httpx.HTTPError:
            return None

    async def resume(self) -> None:
        """After a restart, deliver replies for Telegram jobs from the last day that were never delivered."""
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                jobs = (await client.get(f"{self.api}/jobs", params={"limit": 200})).json()
        except (httpx.HTTPError, ValueError):
            return
        cutoff = time.time() - 86400
        for job in jobs:
            if (job.get("source") == "telegram" and job.get("reply_to") and job.get("parent") is None
                    and job["created"] > cutoff and not self.delivered.seen(job["id"])):
                # resumed after a restart: show progress from now on, not the job's whole history again
                task = asyncio.create_task(self._deliver(job["id"], dict(job["reply_to"]), again=True))
                self._tasks.add(task)  # keep a reference so the task isn't garbage-collected
                task.add_done_callback(self._tasks.discard)
        await self._resume_reopened()

    async def _resume_reopened(self) -> None:
        """A retried pipeline is followed by the process that saw it reopen; after a restart nobody followed it, and
        its delivered first outcome kept `resume` away (seen 2026-11-29: the trial's approval question, asked at
        22:12 after a bot restart, never reached Telegram). Follow such a run again, or send what it ended with."""
        for key in sorted(k for k in self.delivered.ids if k.startswith("run")):
            runs, _, jid = key[3:].partition(":")
            if self.delivered.seen(f"out{runs}:{jid}") or jid in self.following:
                continue
            job = await self._get(jid)
            if not job or not job.get("reply_to") or str((job.get("payload") or {}).get("_runs", 0)) != runs:
                continue
            fresh = time.time() - float(job.get("finished") or 0) < RESUME_WINDOW_S
            if job.get("status") not in LIVE and not (job.get("status") == "done" and fresh):
                continue  # a stop is reported by the job watcher; an old outcome is not news
            chat = job["reply_to"]["chat_id"]
            note = "🔁 still running; following it here again" if job.get("status") in LIVE else \
                "finished while I was restarting"
            status = await self.bot.send_message(chat, f"`{jid}` {note}")
            reply = {**job["reply_to"], "status_id": status.message_id}
            if job.get("status") in LIVE:
                task = asyncio.create_task(self._deliver(jid, reply, again=True))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            else:
                self.delivered.add(outcome_key(job))
                await self._send_result(job, reply)

    async def watch_other_jobs(self, poll_s: float = 5.0) -> None:
        """Report jobs started outside Telegram (CLI, Console, API) to every allowed user: start and result."""
        started_at = time.time() - 60
        tracked: set[str] = set()  # live Telegram pipelines, followed until they end even when they leave the list
        while True:
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    jobs = (await client.get(f"{self.api}/jobs", params={"limit": 50, "live": "true"})).json()
                    listed = {j["id"] for j in jobs}
                    for jid in sorted(tracked - listed):  # ended since the last round: check it once more
                        r = await client.get(f"{self.api}/jobs/{jid}")
                        if r.status_code == 200:
                            jobs.append(r.json())
                tracked = {j["id"] for j in jobs if j.get("source") == "telegram" and j.get("parent") is None
                           and j["status"] in LIVE}
                for job in reversed(jobs):
                    await self._reattach(job)
                    if (job.get("parent") is None and job.get("source") in self.notify_sources
                            and (job["created"] >= started_at or job["status"] in LIVE)):
                        await self._notify(job)
                    elif self._stopped_unreported(job, started_at):
                        await self._report_stopped(job)
            except (httpx.HTTPError, ValueError):
                pass  # API restarting; try again next round
            except Exception:  # a Telegram hiccup (502, flood control) once ended this watcher for good
                log.exception("job watcher round failed")
            await asyncio.sleep(poll_s)

    def _stopped_unreported(self, job: dict[str, Any], since: float) -> bool:
        """A Telegram job that stopped while nobody was following it (seen 2026-10-29: the Pantry pipeline, started
        days before the bot's last restart, failed and Telegram heard nothing; only followed jobs reported)."""
        return (job.get("source") == "telegram" and job.get("parent") is None and job["status"] in STOPPED
                and float(job.get("finished") or 0) >= since and job["id"] not in self.following
                and not self.delivered.seen(stopped_key(job)))

    async def _report_stopped(self, job: dict[str, Any]) -> None:
        self.delivered.add(stopped_key(job))
        chats = [job["reply_to"]["chat_id"]] if job.get("reply_to") else list(self.allowed)
        for chat in chats:
            await self._send(chat, outcome_line(job))
            await self._offer_recovery(chat, job)

    async def _reattach(self, job: dict[str, Any]) -> None:
        """A Telegram job reopened elsewhere (Retry/Skip/Restart in the Console) is followed in its chat again."""
        runs = int((job.get("payload") or {}).get("_runs", 0))
        key = f"run{runs}:{job['id']}"
        # also jobs for a Telegram chat that were submitted elsewhere (API, Console), once old enough that this
        # process would already be following them if it had submitted them itself
        external = not runs and time.time() - float(job.get("created", 0)) > 10 and not self.delivered.seen(job["id"])
        if ((runs or external) and job.get("source") == "telegram" and job.get("parent") is None
                and job["status"] in LIVE and job.get("reply_to") and job["id"] not in self.following
                and not self.delivered.seen(key)):
            self.delivered.add(key)
            chat = job["reply_to"]["chat_id"]
            note = "🔁 resumed" if runs else "▶️ started"  # started: e.g. an agent Tony handed the work to
            status = await self.bot.send_message(chat, f"`{job['id']}` {note}; following it here")
            reply = {**job["reply_to"], "status_id": status.message_id}
            task = asyncio.create_task(self._deliver(job["id"], reply, again=True))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _notify(self, job: dict[str, Any]) -> None:
        jid = job["id"]
        if not self.delivered.seen(f"start:{jid}"):
            await self._broadcast(notice_started(job))
            self.delivered.add(f"start:{jid}")
        if job["status"] in TERMINAL and not self.delivered.seen(f"end:{jid}"):
            await self._broadcast(notice_finished(job))
            if job["status"] in {"failed", "dead", "cancelled"}:
                for chat in self.allowed:
                    await self._offer_recovery(chat, job)
            media = media_path(job)
            if media:
                await self._broadcast_file(media)
            self.delivered.add(f"end:{jid}")

    async def _broadcast(self, markdown: str) -> None:
        for chat in self.allowed:
            for part in split_message(markdown, limit=3500):
                await self._send(chat, part)

    async def _broadcast_file(self, path: str) -> None:
        from aiogram.types import FSInputFile

        suffix = Path(path).suffix.lower()
        for chat in self.allowed:
            if suffix in {".png", ".jpg", ".jpeg", ".webp"}:
                await self.bot.send_photo(chat, FSInputFile(path))
            elif suffix in {".mp4", ".mov"}:
                await self.bot.send_video(chat, FSInputFile(path))
            elif suffix == ".pdf":
                await self.bot.send_document(chat, FSInputFile(path))
            else:
                await self.bot.send_audio(chat, FSInputFile(path))

    async def run(self) -> None:
        from aiogram.types import BotCommand

        await self.bot.set_my_commands([BotCommand(command=c, description=d) for c, d, _ in COMMANDS])
        await self.resume()
        for watcher_fn in (self.watch_leads, self.watch_improvements):
            task = asyncio.create_task(watcher_fn())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        if self.notify_sources:
            watcher = asyncio.create_task(self.watch_other_jobs())
            self._tasks.add(watcher)
            watcher.add_done_callback(self._tasks.discard)
        await self.dp.start_polling(self.bot)


TERMINAL = {"done", "failed", "cancelled", "dead"}
STOPPED = {"failed", "cancelled", "dead"}


RESUME_WINDOW_S = 2 * 86400  # a reopened run's outcome older than this is not sent after a restart


def outcome_key(job: dict[str, Any]) -> str:
    """A run's outcome was sent: a retried pipeline (`_runs`) ends once per run."""
    return f"out{(job.get('payload') or {}).get('_runs', 0)}:{job['id']}"


def stopped_key(job: dict[str, Any]) -> str:
    """One report per stop: a job retried and stopped again finishes at another time."""
    return f"stopped:{job['id']}:{job.get('finished')}"
def scrap_question(name: str, folder: str) -> str:
    return (f"🗑 Scrap **{name}**? This deletes its jobs and their logs, its board notes and its LAW record, and moves "
            f"its folder `{display(Path(folder))}` to LAW's trash (`law reclaim` empties it after the retention "
            "days). A running job must be cancelled first.")


def scrap_summary(done: dict[str, Any]) -> str:
    where = f" Folder moved to `{display(Path(done['trashed']))}`." if done.get("trashed") else ""
    return f"🗑 **{done['deleted']}** scrapped: {done.get('jobs', 0)} job(s) deleted.{where}"


BUTTONS = {"go": "✅ Go", "nogo": "❌ No go", "allgood": "👍 All good", "changes": "🛠 Needs changes",
           "push": "⬆️ Push", "resume": "▶️ Resume", "email": "📧 Email it"}
NEEDS_NOTE = {"nogo", "changes", "resume"}
JOB_BUTTONS = {"retry": "🔁 Retry", "skip": "⏭ Skip", "restart": "🔄 Restart step", "cancel": "🛑 Cancel"}
HEALTH = {"working": "🟢 working", "thinking": "🔵 thinking", "queued": "🔵 queued", "stalled": "🟠 stalled",
          "stuck": "🟠 stuck", "held": "⏸ on hold", "failed": "🔴 failed", "cancelled": "🔴 cancelled",
          "done": "✅ done"}


def _ago(t: float | None) -> str:
    return "" if not t else f"{max(0, round((time.time() - t) / 60))} min ago"


def _span(seconds: float) -> str:
    """A duration in words: 45 s, 12 min, 3 h 05 min, 2 d 4 h."""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        return f"{s // 3600} h {s % 3600 // 60:02d} min"
    return f"{s // 86400} d {s % 86400 // 3600} h"


def _bar(percent: float) -> str:
    full = round(max(0.0, min(100.0, percent)) / 10)
    return "▰" * full + "▱" * (10 - full)


def machine_lines(m: dict[str, Any]) -> list[str]:
    """The Mac's health as value / total (%) lines; a reading the Mac does not offer is left out."""
    lines = []
    c = m.get("cpu") or {}
    if c:
        lines.append(f"🧮 CPU {_bar(c['percent'])} {c['busy_cores']} / {c['cores']} cores ({c['percent']:.0f}%)"
                     + (f" · load {c['load'][0]}" if c.get("load") else ""))
    g = m.get("gpu")
    if g:
        cores = f"{g['busy_cores']} / {g['cores']} cores " if g.get("cores") else ""
        lines.append(f"🎮 GPU {_bar(g['percent'])} {cores}({g['percent']}%)"
                     + (f" · holds {g['memory_gb']} GB" if g.get("memory_gb") is not None else ""))
    r = m.get("memory") or {}
    if r:
        swap = f" · swap {r['swap_used_gb']} / {r['swap_total_gb']} GB" if r.get("swap_total_gb") else ""
        lines.append(f"🧠 RAM {_bar(r['percent'])} {r['used_gb']} / {r['total_gb']} GB ({r['percent']:.0f}%){swap}")
    b = m.get("battery")
    if b:
        mah = f"{b['mah']} / {b['full_mah']} mAh, " if b.get("mah") else ""
        health = (f" · health {b['full_mah']} / {b['design_mah']} mAh ({b['health_percent']:.0f}%), "
                  f"{b.get('cycles', '?')} cycles" if b.get("health_percent") else "")
        left = f", {b['remaining']} left" if b.get("remaining") else ""
        lines.append(f"🔋 Battery {_bar(b['percent'])} {mah}{b['percent']}% · {b['state']}{left}{health}")
    t = m.get("temperature") or {}
    if t.get("chip"):
        ch = t["chip"]
        extra = "".join(f" · {name} {t[key]['c']} °C" for key, name in (("ssd", "SSD"), ("battery", "battery"))
                        if t.get(key))
        lines.append(f"🌡 Chip {_bar(ch['percent'])} {ch['max_c']} / {ch['limit_c']} °C ({ch['percent']:.0f}%), "
                     f"average {ch['avg_c']} °C{extra}")
    for i, f in enumerate(m.get("fans") or [], start=1):
        lines.append(f"🌀 Fan {i} {_bar(f['percent'])} {f['rpm']} / {f['max_rpm']} rpm ({f['percent']:.0f}%)")
    for d in m.get("storage") or []:
        lines.append(f"💾 {d['name']} {_bar(d['percent'])} {d['used_gb']} / {d['total_gb']} GB "
                     f"({d['percent']:.0f}%) · {d['free_gb']} GB free")
    return lines


def agent_lines(agents: dict[str, Any], now: float | None = None) -> list[str]:
    """Each running job: its agent and step, the project and ticket, what it is doing, and for how long."""
    now = now or time.time()
    live = [j for j in agents.get("jobs", []) if j.get("health") in {"working", "thinking", "stalled", "stuck",
                                                                       "queued", "held"}]
    if not live:
        return ["No agent is running."]
    out = []
    for j in live:
        s = j.get("stage")
        who = (f"{s.get('role') or s['kind']} (step {s['index']}/{s['total']} {s['kind']})" if s
               else j.get("kind", "job"))
        project = Path(j["project"]).name if j.get("project") else None
        block = [f"{HEALTH.get(j['health'], j['health'])} **{j['title'][:60]}** `{j['id']}`",
                 f"  🤖 Agent: {who}" + (f" · project `{project}`" if project else "")]
        plan = j.get("plan") or {}
        if plan.get("next"):
            block.append(f"  📌 Task: {plan['next'][:110]}" + (f" ({plan['done']}/{plan['total']} done)"
                                                              if plan.get("total") else ""))
        last = j.get("last_action")
        if last:
            block.append(f"  ⚙️ Doing: {last['message'][:110]} ({_ago(last['t'])})")
        started = (s or {}).get("started")
        block.append("  ⏱ " + (f"this step {_span(now - started)}, " if started else "")
                     + f"whole job {_span(now - j['created'])}")
        out.append("\n".join(block))
    return out


def status_text(machine: dict[str, Any], agents: dict[str, Any], now: float | None = None) -> str:
    """Tony's /status: the Mac first, then the agents and the model they share."""
    model = agents.get("model") or {}
    last = model.get("last") or {}
    gen = ("generating" if model.get("active") else "idle" if model.get("active") is False else "unknown")
    speed = f" · last step {last['tok_s']} tok/s, context {round(last['context'] / 1000)}K" if last else ""
    return ("**Mac**\n" + "\n".join(machine_lines(machine) or ["No readings."])
            + "\n\n**Agents**\n" + "\n\n".join(agent_lines(agents, now))
            + f"\n\n🧩 Model: {gen}{speed}")


def job_line(j: dict[str, Any]) -> str:
    s = j.get("stage")
    where = f" · step {s['index']}/{s['total']} {s.get('role') or ''} {s['kind']}" if s else ""
    last = j.get("last_action")
    tail = f" · {last['message'][:60]} ({_ago(last['t'])})" if last and j["health"] in {"working", "thinking",
                                                                                          "stalled"} else ""
    return f"{HEALTH.get(j['health'], j['health'])} `{j['id']}` **{j['title'][:40]}**{where}{tail}"


def job_card(j: dict[str, Any], model: dict[str, Any]) -> str:
    """A job's full status for Telegram: health, step, last action, to-do list, model activity."""
    lines = [f"{HEALTH.get(j['health'], j['health'])} **{j['title']}** `{j['id']}`"]
    s = j.get("stage")
    if s:
        lines.append(f"Step {s['index']}/{s['total']}: {s.get('role') or ''} {s['kind']} ({s['status']}"
                     + (f", {_ago(s['started']).replace(' ago', '')}" if s.get("started") else "") + ")")
    last = j.get("last_action")
    if last:
        lines.append(f"Last action: {last['message'][:120]} ({_ago(last['t'])})")
    c = j.get("last_10min") or {}
    lines.append(f"Last 10 min: {c.get('reads', 0)} reads · {c.get('commands', 0)} commands · "
                 f"{c.get('edits', 0)} edits · {c.get('web', 0)} web")
    if j.get("last_write"):
        lines.append(f"Last file change: {_ago(j['last_write'])}")
    p = j.get("plan")
    if p and p.get("total"):
        lines.append(f"To-do: {p['done']}/{p['total']} done" + (f" · next: {p['next'][:80]}" if p.get("next") else ""))
    if j["health"] in {"working", "thinking", "stalled"}:
        last_step = model.get("last") or {}
        lines.append("Model: " + ("generating now" if model.get("active") else "idle")
                     + (f" · last step {last_step['tok_s']} tok/s, context {round(last_step['context'] / 1000)}K"
                        if last_step else ""))
    if j.get("error"):
        lines.append(f"Error: {j.get('error_line') or j['error'][:240]}")
    if j.get("project"):
        lines.append(f"Folder: `{j['project']}`")
    return "\n".join(lines)
LIVE = {"queued", "running", "waiting", "held"}
def stopped_file() -> Path:
    """What /stopall stopped, for /resume."""
    return LawPaths.from_env().state / "stopped-jobs.json"
STOP_ASK = re.compile(r"^\s*(?:please\s+)?(?:stop|halt|pause)\b.{0,40}\b(?:all|every|agents?|work(?:ing)?|jobs?|"
                      r"everything|activit(?:y|ies))\b", re.IGNORECASE)

# (command, menu description, help example) — one table drives the "/" menu, /help and the handlers above.
def forget_spoken(audio: Path, tmp: Path) -> None:
    """A spoken reply is not kept once sent (owner 2026-12-12); only a file in LAW's tmp folder is ever removed."""
    if audio.resolve().is_relative_to(tmp.resolve()):
        audio.unlink(missing_ok=True)


COMMANDS: list[tuple[str, str, str]] = [
    ("help", "Everything Tony can do", "/help"),
    ("status", "A dashboard picture of the Mac's health (CPU, GPU, RAM, battery, temperature, fans, storage: used / "
     "total and %) and what each agent is doing, on which project and task, and for how long; `/status text` for "
     "text", "/status"),
    ("rnd", "Start a book, report or research paper as a project in ~/RnD (template)", "/rnd init"),
    ("amend", "Ask for a change in a project (same as /bugfix): a ticket the agent fixes, then QA (code) or the "
     "editor (R&D) re-checks", "/amend digital-bank Chapter 3: add the DuitNow QR flow"),
    ("improve", "Have LAW improve itself: an agent builds and tests it, you Apply or Reject", "/improve answer "
     "follow-up questions about a memo without starting an agent"),
    ("new", "Start a new conversation (Tony forgets the earlier messages)", "/new"),
    ("hardreset", "Stop all jobs and clear all history, chat memory and caches (asks first; keeps models, "
     "projects, outputs and settings)", "/hardreset"),
    ("ask", "Ask anything (same as just typing)", "/ask Should we lease or buy our office laptops?"),
    ("search", "Web search with sources", "/search latest MAS guidelines on AI risk management"),
    ("project", "Full project (SDLC): template → research and proposal PDF (emailed) → your go → build and test → "
     "handover document → your verification → enhancements", "/project init"),
    ("code", "Code only: template → a short plan in the chat → your go → build and test → your verification. "
     "Or `/code [folder] <task>` for a quick task", "/code init"),
    ("projects", "Your projects and where each one is (go/no go, building, verification)", "/projects"),
    ("go", "Approve a proposal and start development", "/go office-chat"),
    ("nogo", "Reject a proposal: say what to change (revised proposal), or `stop` to park it",
     "/nogo office-chat make it mobile-first"),
    ("changes", "After you try it: what to change or add (enhanced proposal, then build)",
     "/changes office-chat add file sharing"),
    ("allgood", "Accept the build: the project is done", "/allgood office-chat"),
    ("email", "Email a project's latest document (proposal or handover) again", "/email office-chat"),
    ("note", "Tell a project's agent something; name a finished ticket to get a follow-up ticket for it",
     "/note digital-bank DB-1 the ledger diagram should show the hold account"),
    ("qa", "QA tests a project's running product now and reports bugs", "/qa office-chat"),
    ("handover", "Update a project's hand-over (new screenshots after fixes) and email it again",
     "/handover office-chat"),
    ("bugfix", "Report a bug: the agent fixes it and QA retests the product",
     "/bugfix office-chat the send button does nothing"),
    ("proposal", "Consultant-grade proposal: research, full document (design, architecture, flows, "
     "wireframes, plan, cost), reviewed, PDF emailed to you; `brief` first for a concise one; a project folder "
     "first to use it as the prototype",
     "/proposal ~/SourceCode/my-app Propose this as a product for small offices"),
    ("agent", "Run a specific role", "/agent architect Design a payments API for a small bank"),
    ("roles", "List the roles for /agent", "/roles"),
    ("image", "Generate an image", "/image A minimalist poster of a lighthouse at dawn"),
    ("edit", "Edit a photo: send a photo with this caption", "(photo) /edit make the sky stormy"),
    ("video", "Make a video: duration, theme, style", "/video 8s, cinematic drone shot over Kuala Lumpur at sunset"),
    ("film", "A short film from a theme or 'script:' (several shots + score)",
     "/film 30s, a lone astronaut finds a garden on Mars, cinematic"),
    ("animate", "Animate a photo: send a photo with this caption", "(photo) /animate slow push-in, leaves moving"),
    ("music", "Make a song: theme, genre/vibe, duration; Tony writes lyrics unless you add a 'lyrics:' line",
     "/music 90s upbeat Malay pop about rainy KL nights, 2 min"),
    ("say", "Reply with a voice message", "/say Good morning, here is today's plan"),
    ("jobs", "What's running and its health (working / thinking / stalled / failed); add a project or keyword for "
     "details with Retry / Skip / Restart buttons", "/jobs lan-chat"),
    ("cancel", "Stop a job (newest if no id)", "/cancel"),
    ("stopall", "Stop every running job (work so far is kept); /resume starts them again", "/stopall"),
    ("portforward", "Open a port of this Mac over the internet without VS Code and get its link (default = the LAW "
     "Console, 8100; the link stays the same); no argument lists the ports, `off <port>` closes one, `login` sends a "
     "GitHub code when the tunnel's sign-in has expired; public/private and open hours in Console → Settings",
     "/portforward default"),
    ("scrap", "Delete a project from LAW: its jobs, board and record; its folder goes to LAW's trash "
     "(asks first)", "/scrap office-chat"),
    ("retry", "Run a failed job again from the step that failed (earlier work is kept)", "/retry 8f22ebbaef49"),
]

PROJECT_CHEATSHEET = (
    "**Projects cheat sheet**\n"
    "Three kinds, each starts with `init` (a template to fill in and send back):\n"
    "• `/code init`: software, a short plan here → your go → build and test (folder in ~/SourceCode)\n"
    "• `/project init`: software with research, a proposal PDF and a handover document\n"
    "• `/rnd init`: a book, report or research paper (folder in ~/RnD), written chapter by chapter\n"
    "Or just tell Tony (\"write a book about …\", \"build an app that …\"): it starts the right kind.\n"
    "Every project has a board (Console → Projects): a plan, tickets, progress notes, and your **Go / No go** and "
    "**All good / Needs changes** buttons here.\n"
    "While it runs:\n"
    "• `/note <project> <text>`: the agent gets it at its next action\n"
    "• `/note <project> <ticket> <text>` on a finished ticket (e.g. chapter 1 while chapter 2 is written): a new "
    "ticket to revise it, done right after the current one\n"
    "• `/amend` (or `/bugfix`) `<project> <what to change>`: a ticket the agent fixes; QA (code) or the editor "
    "(R&D: fact-check and page check) re-checks it\n"
    "• `/qa <project>`: test it now; `/jobs <project>`: progress with Retry / Skip / Restart\n"
    "At the end, QA (code) or the editor (R&D) checks everything; each problem becomes a ticket the agent fixes, "
    "until the check passes. Then you verify.\n"
    "**Files**: an agent's documents arrive here with its answer; ask \"send me the memo\" for an earlier one.\n"
    "**LAW improves itself**: `/improve <what>`, or Tony proposes one; you get **Apply / Reject** after it is "
    "built and tested."
)

HELP_TEXT = (
    "**Tony — your local AI** (runs on your Mac; nothing leaves it)\n\n"
    "Just type to ask anything; Tony remembers the recent conversation (/new starts over). Short replies come "
    "straight back; longer answers are checked by an independent reviewer and revised if needed. Work that needs "
    "files, code, documents or apps (\"study this project and email me a PDF report\") goes to an agent, which "
    "reports progress and the result here.\n"
    "**Voice note** → transcribed and answered. **Photo** → described or answered about "
    "(add a question as caption).\n\n"
    + "\n".join(f"/{c} — {d}\n  e.g. `{ex}`" for c, d, ex in COMMANDS if c != "help")
    + "\n\n" + PROJECT_CHEATSHEET + "\n"
    "\n**Music**: say the genre/vibe, duration (up to 4 min) and theme; add your own lyrics after a line "
    "`lyrics:` or Tony writes them.\n"
    "**Video**: say the duration (2-10 s), subject and style; or send a photo with /animate."
)


HARD_RESET_TEXT = (
    "**Hard reset?**\n"
    "Stops every running or queued job, then deletes:\n"
    "• all job history and progress logs\n"
    "• agents' saved conversations\n"
    "• Tony's chat memory (all chats)\n"
    "• every LAW cache: model prompt cache (the model server restarts), Python/npm/Maven packages, temp files, "
    "unused Docker images\n\n"
    "**Kept:** models, settings, secrets, your projects and their plans, generated files (images, videos, "
    "documents), and the jobs of unfinished projects so **Retry** still continues their build."
)


def reset_summary(done: dict[str, Any]) -> str:
    gb = int(done.get("freed_bytes", 0)) / 1024 ** 3
    lines = [
        "✅ **Hard reset done**",
        f"• {done.get('cancelled', 0)} job(s) stopped, {done.get('jobs_deleted', 0)} deleted from history",
        f"• {done.get('agent_sessions_deleted', 0)} agent conversation(s) and {done.get('chats_cleared', 0)} chat "
        "memory file(s) cleared",
        f"• caches cleared: {gb:.1f} GB freed",
    ]
    if done.get("project_jobs_kept"):
        lines.append(f"• kept {done['project_jobs_kept']} job(s) of unfinished projects (Retry continues them)")
    if done.get("skipped_busy"):
        lines.append(f"• not cleared because a job was still stopping: {', '.join(done['skipped_busy'])}; "
                     "run /hardreset again in a minute")
    return "\n".join(lines)


def roles_text() -> str:
    from law import roles

    loaded = roles.load(LawPaths.from_env().settings / "roles.yaml")
    return "**Roles for /agent**\n" + "\n".join(f"`{n}` — {r.summary}" for n, r in loaded.roles.items())
DOC_SUFFIXES = {".md", ".pdf", ".docx", ".xlsx", ".pptx", ".csv", ".txt", ".html", ".png", ".jpg", ".jpeg",
                ".svg", ".mp3", ".wav", ".mp4"}
DOCS_SENT = 5
DOC_MAX_BYTES = 45 * 1024 * 1024  # Telegram bots may send up to 50 MB


def deliverables(job: dict[str, Any]) -> list[Path]:
    """Documents an agent task wrote in its folder during the job (newest first): reports, memos, PDFs, sheets,
    images, audio. Code projects and LAW's own .law/ notes are not documents."""
    payload = job.get("payload") or {}
    if job.get("kind") != "task" or not payload.get("dir") or payload.get("project"):
        return []
    folder, since = Path(str(payload["dir"])), float(job.get("started") or job.get("created") or 0)
    sent = deliver.already_sent(LawPaths.from_env().data / deliver.SENT_LOG)  # the agent sent these itself
    skip = {".law", ".git", "node_modules", ".venv", "venv", "__pycache__", "build", "dist", "pages", "qa"}
    found = []
    for f in folder.rglob("*") if folder.is_dir() else []:
        if (f.is_file() and f.suffix.lower() in DOC_SUFFIXES and not skip & set(f.relative_to(folder).parts)
                and since <= f.stat().st_mtime and f.stat().st_size <= DOC_MAX_BYTES and str(f.resolve()) not in sent):
            found.append(f)
    return sorted(found, key=lambda f: f.stat().st_mtime, reverse=True)[:DOCS_SENT]


TICKET_ID = re.compile(r"^[A-Z]{1,6}-\d+(?:\.\d+)*$")  # DB-4, P-37.1
EDIT_EVERY_S = 3.0  # Telegram allows about one edit per second per chat; agents report several actions a second


def is_rate_limited(exc: Exception) -> bool:
    """Telegram's flood control ("Too Many Requests: retry after N")."""
    return type(exc).__name__ == "TelegramRetryAfter" or "too many requests" in str(exc).lower()


TELEGRAM_LIMIT = 4000
TYPING_LIMIT_S = 600.0
REPEAT_CHARS = 20  # "yes" and "go on" are meant each time
REPEAT_WINDOW_S = 600.0


def is_repeat(jobs: list[dict[str, Any]], chat: int, text: str, now: float) -> bool:
    """The same long message from this chat while the first is still in progress: a double send, not a new request
    (2026-11-01: one message arrived twice 36 s apart and queued two coders). Once the first is answered or has
    failed, sending it again is a real request (2026-11-23: a re-asked question was dropped)."""
    return len(text) >= REPEAT_CHARS and any(
        j.get("kind") == "ask" and j.get("parent") is None and (j.get("reply_to") or {}).get("chat_id") == chat
        and (j.get("payload") or {}).get("prompt") == text and j.get("status") in LIVE
        and now - float(j.get("created", 0)) < REPEAT_WINDOW_S for j in jobs)


def queued_ahead(jobs: list[dict[str, Any]], job_id: str) -> int:
    """How many top-level jobs submitted before `job_id` are still queued, running or waiting (newest first)."""
    ids = [j["id"] for j in jobs]
    older = jobs[ids.index(job_id) + 1:] if job_id in ids else []
    return sum(1 for j in older if j.get("parent") is None and j.get("status") in {"queued", "running", "waiting"})


def split_dir(args: str) -> dict[str, str]:
    """`/code ~/SourceCode/app Add login` works in that folder (a new folder is created when its parent exists, e.g.
    `/code ~/SourceCode/new-app ...`); otherwise the translator names a new project folder."""
    first, _, rest = args.strip().partition(" ")
    path = Path(first).expanduser()
    if first.startswith(("~/", "/")) and rest.strip() and (path.is_dir() or path.parent.is_dir()):
        return {"dir": str(path), "prompt": rest.strip()}
    return {"prompt": args.strip()}


def proposal_args(args: str) -> dict[str, str]:
    """`/proposal brief <request>`: the concise layout (about a third of the length, the same checks); `full` or no
    word: the consultant-grade document. A project folder may follow the word, as for /code."""
    first, _, rest = args.strip().partition(" ")
    if first.lower() in ("brief", "full") and rest.strip():
        return {**split_dir(rest), "depth": first.lower()}
    return split_dir(args)


def split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Split long answers on paragraph or line boundaries so Telegram's message limit never truncates them."""
    parts: list[str] = []
    rest = text.strip() or "done"
    while len(rest) > limit:
        cut = rest.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    parts.append(rest)
    return parts


SOURCE_LABEL = {"cli": "the law command", "api": "the API", "console": "the LAW Console"}


def _what(job: dict[str, Any]) -> str:
    p = job.get("payload") or {}
    return str(p.get("prompt") or p.get("caption") or p.get("text") or p.get("query") or p.get("audio") or "")


def notice_started(job: dict[str, Any]) -> str:
    who = SOURCE_LABEL.get(str(job.get("source")), str(job.get("source")))
    role = (job.get("payload") or {}).get("role")
    head = f"🆕 **Started** `{job['id']}` · {job['kind']}{f' ({role})' if role else ''} · from {who}"
    what = _what(job)
    # The whole prompt (long ones are split across messages by _broadcast); capped only to avoid floods.
    return head + ("\n\n" + (what[:6000] + ("…" if len(what) > 6000 else "")) if what else "")


def outcome_line(job: dict[str, Any]) -> str:
    """The status line for a job that did not finish: cancelled is not a failure."""
    if job.get("status") == "cancelled":
        return "🚫 cancelled"
    return f"❌ failed: {job.get('error') or 'unknown error'}"


def notice_finished(job: dict[str, Any]) -> str:
    result = job.get("result") or {}
    if job["status"] != "done":
        icon = "🚫" if job["status"] == "cancelled" else "❌"
        head = f"{icon} **{job['status'].capitalize()}** `{job['id']}` · {job['kind']}"
        return f"{head}\n\n{job.get('error') or ''}"[:3500]
    head = f"✅ **Done** `{job['id']}` · {job['kind']}"
    review = result.get("review") or result.get("verdict")
    if isinstance(review, dict) and review.get("score") is not None:
        head += f" · reviewer {review['score']}/5" + (" (fixed after review)" if result.get("fixed") else "")
    if result.get("dir"):
        head += f"\nProject: `{result['dir']}`"
    body = str(result.get("answer") or result.get("text") or "")
    return head + ("\n\n" + body[:3000] + ("…" if len(body) > 3000 else "") if body else "")


def media_path(job: dict[str, Any]) -> str | None:
    result = job.get("result") or {}
    for key in ("image", "video", "audio"):
        value = result.get(key)
        if value and Path(str(value)).is_file():
            return str(value)
    return None


class ChatHistory:
    """The recent conversation per chat (question, answer, agent results), kept in ~/LAW/state across restarts."""

    def __init__(self, folder: Path, messages: int = 16, chars: int = 6000) -> None:
        self.folder = folder
        self.messages = messages
        self.chars = chars

    def _file(self, chat: int) -> Path:
        return self.folder / f"{chat}.json"

    def get(self, chat: int) -> list[dict[str, str]]:
        try:
            data = json.loads(self._file(chat).read_text())
        except (OSError, ValueError):
            return []
        return [m for m in data if isinstance(m, dict) and m.get("role") in {"user", "assistant"}] \
            if isinstance(data, list) else []

    def add(self, chat: int, role: str, content: str) -> None:
        text = content.strip()
        if len(text) > self.chars:
            text = text[:self.chars] + " … (cut)"
        if not text:
            return
        items = self.get(chat)
        if items and items[-1]["role"] == role:  # chat templates expect turns to alternate
            items[-1] = {"role": role, "content": f"{items[-1]['content']}\n\n{text}"}
        else:
            items.append({"role": role, "content": text})
        items = items[-self.messages:]
        while items and items[0]["role"] != "user":  # a conversation starts with the user
            items.pop(0)
        self.folder.mkdir(parents=True, exist_ok=True)
        self._file(chat).write_text(json.dumps(items, ensure_ascii=False))

    def remember(self, chat: int, job: dict[str, Any]) -> None:
        """Record a finished job delivered in this chat: a question and its answer, or an agent's outcome."""
        payload = job.get("payload") or {}
        result = job.get("result") or {}
        if job.get("kind") == "ask" and payload.get("prompt"):
            self.add(chat, "user", str(payload["prompt"]))
            answer = result.get("answer") if job.get("status") == "done" else None
            self.add(chat, "assistant", str(answer or f"(no answer: {job.get('status')}, {job.get('error')})"))
            return
        role = payload.get("role") or ""
        outcome = (result.get("answer") or result.get("text") or "") if job.get("status") == "done" \
            else f"{job.get('status')}: {job.get('error')}"
        files = "".join(f"\nFile: {f}" for f in deliverables(job))  # so "send me the memo" can attach it
        self.add(chat, "assistant", f"[{job.get('kind')} job {job.get('id')}{f' ({role} agent)' if role else ''} "
                                    f"{job.get('status')}] {outcome}{files}".strip())

    def clear(self, chat: int) -> None:
        self._file(chat).unlink(missing_ok=True)


class Delivered:
    """Job ids whose reply was sent, persisted so a restart never sends a reply twice."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.ids: set[str] = set(path.read_text().split()) if path.exists() else set()

    def seen(self, job_id: str) -> bool:
        return job_id in self.ids

    def add(self, job_id: str) -> None:
        self.ids.add(job_id)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        keep = sorted(self.ids)[-2000:]
        self.path.write_text("\n".join(keep) + "\n")


def main(paths: LawPaths | None = None) -> None:
    logging.basicConfig(level=logging.INFO)
    paths = paths or LawPaths.from_env()
    reg = registry.load(paths.registry_file)
    values = secrets.read(paths.env_file)
    token = values.get("LAW_TELEGRAM_TOKEN")
    if not token:
        log.error("no LAW_TELEGRAM_TOKEN in %s; not starting", paths.env_file)
        return
    allowed = secrets.allowed_telegram_ids(values)
    if not allowed:
        log.error("no LAW_TELEGRAM_USER_IDS set; refusing to start an open bot")
        return
    bot = LawBot(token, allowed, f"http://127.0.0.1:{reg.ports.law_api}",
                 notify_sources=set(reg.telegram.notify_sources))
    asyncio.run(bot.run())


if __name__ == "__main__":
    main()
