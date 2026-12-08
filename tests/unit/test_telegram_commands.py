"""Tony's commands end to end inside the bot: real Telegram updates go through aiogram's dispatcher, a recording
session stands in for Telegram, and a fake LAW API records the jobs Tony submits. No network."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
from aiogram.client.session.base import BaseSession
from aiogram.methods import TelegramMethod
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from law import projects, telegram_bot
from law.paths import LawPaths

TOKEN = "123456:" + "A" * 35  # syntactically valid, never used against Telegram
OWNER, STRANGER, CHAT = 42, 99, 4242


class RecordingSession(BaseSession):
    """Telegram as the bot sees it: every request is recorded; sends return a message."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def make_request(self, bot: Any, method: TelegramMethod[Any], timeout: int | None = None) -> Any:  # noqa: ASYNC109 - aiogram's signature
        fields = method.model_dump(exclude_none=True)
        self.calls.append((type(method).__name__, fields))
        if type(method).__name__ in {"SendMessage", "SendDocument", "SendPhoto", "SendVoice", "SendAudio"}:
            return Message(message_id=len(self.calls), date=dt.datetime.now(), text=str(fields.get("text", "")),
                           chat=Chat(id=int(fields.get("chat_id", CHAT)), type="private"))
        return True

    async def stream_content(self, *a: Any, **k: Any) -> Any:  # pragma: no cover - no downloads in these tests
        raise NotImplementedError

    async def close(self) -> None:
        return None

    def texts(self) -> list[str]:
        return [str(f.get("text", "")) for name, f in self.calls if name in {"SendMessage", "EditMessageText"}]


class FakeApi:
    """LAW's API: records each request; answers from `jobs` and `status`."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, Any]] = []
        self.jobs: list[dict[str, Any]] = []
        self.status = {"delete": 200, "post": 201}
        self.body: dict[str, Any] = {}

    def client(self) -> Any:
        api = self

        class Resp:
            def __init__(self, code: int, data: Any) -> None:
                self.status_code, self._data = code, data
                self.headers = {"content-type": "application/json"}
                self.text = json.dumps(data)

            def json(self) -> Any:
                return self._data

            def raise_for_status(self) -> None:
                return None

        class Client:
            def __init__(self, *a: Any, **k: Any) -> None: ...
            async def __aenter__(self) -> Client:
                return self
            async def __aexit__(self, *a: Any) -> None:
                return None

            async def get(self, url: str, params: Any = None) -> Resp:
                api.requests.append(("GET", url, params))
                return Resp(200, api.jobs if url.endswith("/jobs") else api.body.get(url.rsplit("/", 1)[-1], {}))

            async def post(self, url: str, json: Any = None, **k: Any) -> Resp:
                api.requests.append(("POST", url, json))
                code = api.status["post"] if url.endswith("/jobs") else 200
                return Resp(code, {"id": "job1", "parent": None, **(api.body.get("post") or {})})

            async def delete(self, url: str, params: Any = None) -> Resp:
                api.requests.append(("DELETE", url, params))
                return Resp(api.status["delete"], api.body.get("delete") or {"detail": "refused"})

        return Client

    def submitted(self) -> list[dict[str, Any]]:
        return [body for verb, url, body in self.requests if verb == "POST" and url.endswith("/jobs")]


@pytest.fixture
def tony(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, RecordingSession, FakeApi]:
    api = FakeApi()
    monkeypatch.setattr(telegram_bot.httpx, "AsyncClient", api.client())
    b = telegram_bot.LawBot(TOKEN, {OWNER}, "http://api", delivered=tmp_path / "d.txt", history=tmp_path / "chats")
    session = RecordingSession()
    b.bot.session = session

    async def no_follow(*a: Any, **k: Any) -> None:  # following a job's stream is tested elsewhere
        return None

    monkeypatch.setattr(b, "_deliver", no_follow)
    return b, session, api


_update_id = 0


def _message(text: str, user: int = OWNER) -> Update:
    global _update_id
    _update_id += 1
    return Update(update_id=_update_id, message=Message(
        message_id=_update_id, date=dt.datetime.now(), text=text, chat=Chat(id=CHAT, type="private"),
        from_user=User(id=user, is_bot=False, first_name="Owner"),
        entities=[{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}] if text.startswith("/")
        else None))


def _press(data: str, user: int = OWNER) -> Update:
    global _update_id
    _update_id += 1
    msg = Message(message_id=_update_id, date=dt.datetime.now(), text="question", chat=Chat(id=CHAT, type="private"))
    return Update(update_id=_update_id, callback_query=CallbackQuery(
        id=str(_update_id), from_user=User(id=user, is_bot=False, first_name="Owner"), chat_instance="c",
        data=data, message=msg))


async def _say(b: Any, *updates: Update) -> None:
    for u in updates:
        await b.dp.feed_update(b.bot, u)


def _make_project(name: str = "Office Chat") -> projects.Project:
    store = projects.Projects(LawPaths.from_env())
    p = store.create(projects.parse_template(f"name: {name}\nsummary: s\ndetails: d"), chat=CHAT)
    Path(p.dir).mkdir(parents=True, exist_ok=True)
    store.save(p)
    return p


async def test_a_stranger_gets_no_answer_to_anything(tony: Any) -> None:
    b, session, api = tony
    await _say(b, _message("/help", STRANGER), _message("/projects", STRANGER), _message("hello", STRANGER),
               _message("/scrap x", STRANGER), _press("x|office-chat", STRANGER))
    assert session.calls == [] and api.requests == []


async def test_help_projects_and_roles(tony: Any) -> None:
    b, session, _ = tony
    await _say(b, _message("/help"), _message("/projects"))
    texts = session.texts()
    assert any("/scrap" in t for t in texts) and any("none yet" in t for t in texts)
    _make_project()
    await _say(b, _message("/projects"), _message("/roles"))
    assert "office-chat" in session.texts()[-2] and "coder" in " ".join(session.texts()[-1:])


async def test_a_question_becomes_an_ask_job_with_the_conversation(tony: Any) -> None:
    b, session, api = tony
    await _say(b, _message("What is double-entry bookkeeping?"))
    job = api.submitted()[-1]
    assert job["kind"] == "ask" and job["source"] == "telegram"
    assert "double-entry" in json.dumps(job["payload"]) and job["reply_to"]["chat_id"] == CHAT
    assert "⏳ queued" in session.texts()


async def test_project_templates_and_a_filled_one_starts_the_project(tony: Any) -> None:
    b, session, api = tony
    await _say(b, _message("/project init"), _message("/code init"), _message("/rnd init"))
    texts = "\n".join(session.texts())
    assert "proposal: full" in texts or "proposal: brief" in texts
    assert "code:" in texts and "readers:" in texts
    await _say(b, _message("/project new\nname: Office Chat\nsummary: chat for the office\ndetails: one room"))
    job = api.submitted()[-1]
    assert job["kind"] == "project_new" and job["payload"]["fields"]["name"] == "Office Chat"
    await _say(b, _message("/project new\nname: X\nthinking: max\nsummary: s\ndetails: d"))
    assert "low, medium or high" in session.texts()[-1]


async def test_bugfix_logs_the_bug_and_starts_a_fix_unless_a_build_runs(tony: Any) -> None:
    b, session, api = tony
    p = _make_project()
    await _say(b, _message("/bugfix"))
    assert "Usage" in session.texts()[-1]
    await _say(b, _message("/bugfix nope the button"))
    assert "no single project" in session.texts()[-1]
    await _say(b, _message(f"/bugfix {p.id}"))
    assert "has no open bugs" in session.texts()[-1]
    await _say(b, _message(f"/bugfix {p.id} the send button does nothing"))
    assert "BUG-1" in session.texts()[-2] and api.submitted()[-1]["kind"] == "project_bugfix"
    api.jobs = [{"id": "r", "parent": None, "status": "running", "payload": {"project": p.id}}]
    await _say(b, _message(f"/bugfix {p.id} emoji break the layout"))
    assert "A build is running" in session.texts()[-1] and len(api.submitted()) == 1
    assert "BUG-2" in (Path(p.dir) / ".law" / "NOTES.md").read_text() or "BUG-2" in session.texts()[-1]


async def test_scrap_asks_then_deletes_through_the_api(tony: Any) -> None:
    b, session, api = tony
    p = _make_project()
    await _say(b, _message("/scrap"))
    assert "Usage" in session.texts()[-1]
    await _say(b, _message("/scrap nope"))
    assert "no single project" in session.texts()[-1]
    await _say(b, _message(f"/scrap {p.id}"))
    question = [f for name, f in session.calls if name == "SendMessage"][-1]
    assert "Scrap" in question["text"] and "x|office-chat" in json.dumps(question["reply_markup"])
    await _say(b, _press("x|"))
    assert session.texts()[-1].endswith("Nothing was scrapped.") and not [r for r in api.requests if r[0] == "DELETE"]
    api.status["delete"] = 409
    api.body["delete"] = {"detail": "Office Chat has a job running; cancel it first"}
    await _say(b, _press(f"x|{p.id}"))
    assert "cancel it first" in session.texts()[-1]
    api.status["delete"] = 200
    api.body["delete"] = {"deleted": p.id, "jobs": 3, "trashed": None}
    await _say(b, _press(f"x|{p.id}"))
    assert "scrapped: 3 job(s)" in session.texts()[-1]


async def test_cancel_and_jobs(tony: Any) -> None:
    b, session, api = tony
    await _say(b, _message("/cancel"))
    assert "Nothing" in session.texts()[-1] or "nothing" in session.texts()[-1].lower()
    api.jobs = [{"id": "abc123", "kind": "task", "status": "running", "parent": None, "source": "telegram",
                 "created": 0, "payload": {"prompt": "Build it", "role": "coder"}}]
    await _say(b, _message("/cancel"))
    assert ("POST", "http://api/jobs/abc123/cancel", None) in api.requests
    await _say(b, _message("/jobs"))
    assert any(r[0] == "GET" for r in api.requests)


async def test_media_commands_submit_their_jobs(tony: Any) -> None:
    b, _, api = tony
    await _say(b, _message("/image a lighthouse at dawn"), _message("/video 8s drone shot"),
               _message("/music 2 min upbeat pop"), _message("/say good morning"),
               _message("/search MAS AI guidelines"), _message("/agent architect design a payments API"))
    kinds = [j["kind"] for j in api.submitted()]
    assert kinds[:3] == ["image", "video", "song"] and len(kinds) == 6
    assert "lighthouse" in json.dumps(api.submitted()[0]["payload"])


async def test_new_forgets_the_conversation(tony: Any) -> None:
    b, session, _ = tony
    b.history.add(CHAT, "user", "remember this")
    await _say(b, _message("/new"))
    assert b.history.get(CHAT) == [] and session.texts()


async def test_decisions_by_command_button_and_follow_up_note(tony: Any) -> None:
    b, session, api = tony
    await _say(b, _message("/go"))
    assert "Usage: `/go <project>`" in session.texts()[-1] or "/go &lt;project&gt;" in session.texts()[-1]
    await _say(b, _message("/go office-chat"))
    assert api.submitted()[-1]["payload"] == {"project": "office-chat", "action": "go", "note": "", "chat": CHAT}
    await _say(b, _message("/nogo office-chat"))  # a no go needs to know what to change
    assert "What should change" in session.texts()[-1] and "stop" in session.texts()[-1]
    await _say(b, _message("make it mobile-first"))
    assert api.submitted()[-1]["payload"]["note"] == "make it mobile-first"
    await _say(b, _press("p|changes|office-chat"))
    await _say(b, _message("stop"))  # `stop` parks: an empty note
    assert api.submitted()[-1]["payload"] == {"project": "office-chat", "action": "changes", "note": "",
                                             "chat": CHAT}
    await _say(b, _message("/changes office-chat add file sharing"), _press("p|allgood|office-chat"))
    assert [j["payload"]["action"] for j in api.submitted()[-2:]] == ["changes", "allgood"]
    assert api.submitted()[-2]["payload"]["note"] == "add file sharing"


async def test_notes_reach_the_project_and_its_board(tony: Any) -> None:
    from law import board

    b, session, _ = tony
    p = _make_project()
    await _say(b, _message("/note"), _message("/note nope hi"))
    assert "Usage" in session.texts()[-2] and "no single project" in session.texts()[-1]
    await _say(b, _message(f"/note {p.id} use the PEM files"))
    assert "Noted for" in session.texts()[-1]
    notes = board.notes(LawPaths.from_env(), p.id)
    assert notes[-1].text == "use the PEM files" and notes[-1].ticket is None
    await _say(b, _message(f"/note {p.id} OC-4 the send button needs a label"))
    assert board.notes(LawPaths.from_env(), p.id)[-1].ticket == "OC-4"


async def test_qa_runs_only_when_the_project_is_free(tony: Any) -> None:
    b, session, api = tony
    p = _make_project()
    await _say(b, _message("/qa"), _message("/qa nope"))
    assert "Usage" in session.texts()[-2] and "no single project" in session.texts()[-1]
    api.jobs = [{"id": "r", "parent": None, "status": "waiting", "payload": {"project": p.id}}]
    await _say(b, _message(f"/qa {p.id}"))
    assert "is busy" in session.texts()[-1] and not api.submitted()
    api.jobs = []
    await _say(b, _message(f"/qa {p.id}"))
    assert api.submitted()[-1] == {"kind": "project_qa", "payload": {"project": p.id}, "source": "telegram",
                                   "reply_to": api.submitted()[-1]["reply_to"]}


async def test_unknown_commands_and_repeated_messages(tony: Any) -> None:
    b, session, api = tony
    await _say(b, _message("/frobnicate now"))
    assert "Unknown command" in session.texts()[-1] and not api.submitted()
    import time

    ask = "Plan my week around the two client workshops, the board pack and the gym " * 2
    api.jobs = [{"id": "q1", "kind": "ask", "status": "running", "parent": None, "source": "telegram",
                 "created": time.time(), "payload": {"prompt": ask, "role": "assistant"},
                 "reply_to": {"chat_id": CHAT}}]
    await _say(b, _message(ask))
    assert "Same message as a moment ago" in session.texts()[-1] and not api.submitted()
    api.jobs[0]["status"] = "done"  # answered: asking again is a real request
    await _say(b, _message(ask))
    assert api.submitted()[-1]["kind"] == "ask"


async def test_a_rejected_job_says_why(tony: Any) -> None:
    b, session, api = tony
    api.status["post"] = 422
    await _say(b, _message("/image"))
    await _say(b, _message("/image a cat"))
    assert any("error" in t for t in session.texts())


async def test_agent_and_proposal_usage(tony: Any) -> None:
    b, session, api = tony
    await _say(b, _message("/agent architect"))
    assert "Usage: `/agent" in session.texts()[-1] or "/agent &lt;role&gt;" in session.texts()[-1]
    await _say(b, _message("/agent coder ~/SourceCode/app add a login page"))
    job = api.submitted()[-1]
    assert job["kind"] == "task" and job["payload"]["role"] == "coder"


def _sent(session: RecordingSession, name: str) -> list[dict[str, Any]]:
    return [f for n, f in session.calls if n == name]


async def test_a_stopped_job_offers_retry_and_a_pipeline_also_skip(tony: Any) -> None:
    b, session, _ = tony
    reply = {"chat_id": CHAT, "status_id": 0}
    await b._send_result({"id": "j1", "kind": "task", "status": "failed", "error": "agent crashed",
                          "payload": {"_stages": [{}]}}, reply)
    buttons = json.dumps(_sent(session, "SendMessage")[-1].get("reply_markup"))
    assert "j|retry|j1" in buttons and "j|skip|j1" in buttons
    await b._send_result({"id": "j2", "kind": "image", "status": "cancelled", "payload": {}}, dict(reply))
    buttons = json.dumps(_sent(session, "SendMessage")[-1].get("reply_markup"))
    assert "j|retry|j2" in buttons and "skip" not in buttons


async def test_a_project_question_sends_its_pdf_then_the_buttons(tony: Any, tmp_path: Path) -> None:
    b, session, _ = tony
    pdf = tmp_path / "proposal.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    gate = {"project": "office-chat", "actions": ["go", "nogo"]}
    await b._send_result({"id": "g", "status": "done", "result": {"gate": gate, "pdf": str(pdf),
                                                                  "answer": "Proposal v1 is ready."}},
                         {"chat_id": CHAT, "status_id": 0})
    assert _sent(session, "SendDocument")
    last = _sent(session, "SendMessage")[-1]
    assert "Proposal v1 is ready." in last["text"] and "p|go|office-chat" in json.dumps(last["reply_markup"])


@pytest.mark.parametrize("field,method", [("image", "SendPhoto"), ("video", "SendVideo"), ("pdf", "SendDocument"),
                                          ("audio", "SendAudio"), ("voice", "SendAudio")])
async def test_files_go_back_as_the_right_kind_of_message(tony: Any, tmp_path: Path, field: str,
                                                          method: str) -> None:
    b, session, _ = tony
    f = tmp_path / "out.bin"
    f.write_bytes(b"x")
    result = {"audio" if field == "voice" else field: str(f), "emailed": "you@example.com"}
    await b._send_result({"id": "m", "status": "done", "result": result},
                         {"chat_id": CHAT, "status_id": 0, "file_field": field})
    assert _sent(session, method)


async def test_a_long_answer_is_split_and_its_files_attached(tony: Any, tmp_path: Path) -> None:
    b, session, _ = tony
    doc = tmp_path / "memo.pdf"
    doc.write_bytes(b"%PDF")
    answer = "\n\n".join(f"Paragraph {n}: " + "words " * 120 for n in range(12))
    await b._send_result({"id": "a", "status": "done", "result": {"answer": answer, "files": [str(doc)]}},
                         {"chat_id": CHAT, "status_id": 0})
    texts = session.texts()
    assert len(texts) >= 2 and "Paragraph 0" in texts[0] and "Paragraph 11" in texts[-1]
    assert _sent(session, "SendDocument")


async def test_a_voice_note_is_answered_as_a_question(tony: Any) -> None:
    b, session, api = tony
    api.status["post"] = 201
    await b._send_result({"id": "v", "status": "done", "result": {"text": "what's on my calendar today"}},
                         {"chat_id": CHAT, "status_id": 0, "then": "ask"})
    assert any("heard: what's on my calendar today" in t for t in session.texts())
    assert api.submitted()[-1]["kind"] == "ask"
    assert api.submitted()[-1]["payload"]["prompt"] == "what's on my calendar today"


async def test_following_a_job_shows_its_progress_then_its_answer(tony: Any, monkeypatch: pytest.MonkeyPatch
                                                                  ) -> None:
    import contextlib

    b, session, _ = tony
    lines = ['data: {"event": "started", "t": 5}', "keepalive",
             'data: {"event": "progress", "t": 6, "data": {"message": "reading the brief"}}',
             'data: {"event": "progress", "t": 1, "data": {"message": "an old line"}}']

    class Stream:
        async def aiter_lines(self) -> Any:
            for line in lines:
                yield line

    class Client:
        def __init__(self, *a: Any, **k: Any) -> None: ...
        async def __aenter__(self) -> Client:
            return self
        async def __aexit__(self, *a: Any) -> None:
            return None

        @contextlib.asynccontextmanager
        async def stream(self, method: str, url: str) -> Any:
            yield Stream()

    async def final(job_id: str) -> dict[str, Any]:
        return {"id": job_id, "status": "done", "payload": {"_runs": 1}, "result": {"answer": "All done."}}

    monkeypatch.setattr(telegram_bot.httpx, "AsyncClient", Client)
    monkeypatch.setattr(b, "_get", final)
    monkeypatch.setattr(telegram_bot, "EDIT_EVERY_S", 0)
    await b._follow("job9", {"chat_id": CHAT, "status_id": 0}, since=2)
    texts = session.texts()
    assert "working…" in texts[0] and any("reading the brief" in t for t in texts)
    assert not any("an old line" in t for t in texts) and "All done." in texts[-1]
    assert b.delivered.seen("job9") and b.delivered.seen("out1:job9")


async def test_improve_asks_then_apply_or_reject(tony: Any) -> None:
    from types import SimpleNamespace

    b, session, _ = tony
    decided: list[tuple[str, str]] = []

    class Improvements:
        def add(self, what: str, why: str, problem: str, who: str) -> Any:
            return SimpleNamespace(id="imp1")

        def get(self, pid: str) -> Any:
            if pid == "gone":
                raise KeyError("no such improvement")
            return SimpleNamespace(id=pid)

        def reject(self, p: Any) -> None:
            decided.append(("reject", p.id))

    b.improvements = Improvements()
    await _say(b, _message("/improve"))
    assert "Usage" in session.texts()[-1]
    await _say(b, _message("/improve answer follow-up questions about a memo"))
    assert "Building improvement imp1" in session.texts()[-1]
    await _say(b, _press("i|reject|imp1"))
    assert decided == [("reject", "imp1")] and "rejected" in session.texts()[-1]
    await _say(b, _press("i|apply|gone"))
    assert "no such improvement" in session.texts()[-1]


async def test_lead_notes_are_approved_edited_or_dropped(tony: Any) -> None:
    from types import SimpleNamespace

    b, session, _ = tony
    calls: list[tuple[str, str, str]] = []

    class Leads:
        def decide(self, draft_id: str, decision: str, text: str) -> Any:
            calls.append((draft_id, decision, text))
            return None if draft_id == "old" else SimpleNamespace(status=decision)

    b.leads = Leads()
    await _say(b, _press("l|approve|d1"))
    assert calls[-1] == ("d1", "approved", "") and "Sent to the agent" in session.texts()[-1]
    await _say(b, _press("l|edit|d2"))
    assert "Reply with the note" in session.texts()[-1]
    await _say(b, _message("Use the PEM files in certs/, not a new key"))
    assert calls[-1] == ("d2", "edited", "Use the PEM files in certs/, not a new key")
    assert "Your wording was sent" in session.texts()[-1]
    await _say(b, _press("l|drop|d3"))
    assert calls[-1][1] == "dropped" and "Dropped" in session.texts()[-1]
    await _say(b, _press("l|approve|old"))
    assert "already decided" in session.texts()[-1]


async def test_hard_reset_asks_first(tony: Any) -> None:
    b, session, api = tony
    await _say(b, _message("/hardreset"))
    question = _sent(session, "SendMessage")[-1]
    assert "r|yes" in json.dumps(question["reply_markup"]) and "r|no" in json.dumps(question["reply_markup"])
    await _say(b, _press("r|no"))
    assert session.texts()[-1].endswith("Nothing was reset.") and not [r for r in api.requests if "/reset" in r[1]]
    api.body["post"] = {"cancelled": 2, "jobs_deleted": 40, "freed_bytes": 3 * 1024 ** 3}
    await _say(b, _press("r|yes"))
    assert ("POST", "http://api/reset", None) in api.requests
    assert "Hard reset done" in session.texts()[-1] and "40 deleted" in session.texts()[-1]
    assert "3.0 GB freed" in session.texts()[-1]


async def test_handover_updates_and_resends_unless_the_project_is_busy(tony: Any) -> None:
    """Owner 2026-12-06: after a fix the hand-over's screenshots must be updated and the PDF sent again."""
    b, session, api = tony
    p = _make_project()
    await _say(b, _message("/handover"))
    assert "Usage" in session.texts()[-1]
    await _say(b, _message(f"/handover {p.id}"))
    assert api.submitted()[-1] == {"kind": "project_handover", "payload": {"project": p.id}} or \
        api.submitted()[-1]["kind"] == "project_handover"
    api.jobs = [{"id": "r", "parent": None, "status": "running", "payload": {"project": p.id}}]
    await _say(b, _message(f"/handover {p.id}"))
    assert "busy" in session.texts()[-1] and len(api.submitted()) == 1


async def test_stopall_stops_every_running_job_and_resume_starts_them_again(tony: Any, tmp_path: Path,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """Owner 2026-12-08: "maybe introduce /stopall and /resume" (Tony had answered a stop in words without stopping)."""
    b, session, api = tony
    monkeypatch.setattr(telegram_bot, "stopped_file", lambda: tmp_path / "stopped-jobs.json")
    api.jobs = [{"id": "p1", "kind": "project_bugfix", "status": "waiting", "parent": None,
                 "payload": {"project": "habit-spend"}},
                {"id": "s1", "kind": "task_review", "status": "running", "parent": "p1", "payload": {}},
                {"id": "a1", "kind": "ask", "status": "running", "parent": None, "payload": {}}]
    await _say(b, _message("/stopall"))
    cancels = [u for v, u, _ in api.requests if v == "POST" and u.endswith("/cancel")]
    assert cancels == ["http://api/jobs/p1/cancel", "http://api/jobs/a1/cancel"]  # roots only: a stage goes with it
    assert "Stopped 2 job(s)" in session.texts()[-1] and "/resume" in session.texts()[-1]
    await _say(b, _message("/resume"))
    retries = [u for v, u, _ in api.requests if v == "POST" and u.endswith("/retry")]
    assert retries == ["http://api/jobs/p1/retry", "http://api/jobs/a1/retry"]
    assert "Resumed 2 job(s)" in session.texts()[-1]
    await _say(b, _message("/resume"))
    assert "Nothing was stopped" in session.texts()[-1]


async def test_a_stop_asked_in_words_really_stops(tony: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-12-08: "Please stop working on HabitSpend" got "I have stopped all work" and nothing stopped."""
    b, _session, api = tony
    monkeypatch.setattr(telegram_bot, "stopped_file", lambda: tmp_path / "stopped-jobs.json")
    api.jobs = [{"id": "p1", "kind": "project_bugfix", "status": "waiting", "parent": None, "payload": {}}]
    await _say(b, _message("Please stop working on HabitSpend"))
    assert ("POST", "http://api/jobs/p1/cancel", None) in api.requests and not api.submitted()
    assert telegram_bot.STOP_ASK.search("stop all agents") and not telegram_bot.STOP_ASK.search("why did it stop?")
