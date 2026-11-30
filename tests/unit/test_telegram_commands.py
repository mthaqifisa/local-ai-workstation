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
