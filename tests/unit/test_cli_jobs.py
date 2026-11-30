"""`law` AI commands: each submits the right job to the LAW API (LAW_SERVER) and prints its result or failure."""

from __future__ import annotations

from typing import Any

import pytest
from typer.testing import CliRunner

from law import cli, client

runner = CliRunner()


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    monkeypatch.setenv("LAW_SERVER", "http://law.test:8100/")
    monkeypatch.delenv("LAW_AGENT", raising=False)
    sent: list[dict[str, Any]] = []
    result: dict[str, Any] = {"status": "done", "result": {"answer": "an answer", "image": "/out/i.png",
                                                            "audio": "/out/a.wav", "video": "/out/v.mp4",
                                                            "text": "heard", "pdf": "/out/p.pdf"}}

    def submit(base: str, kind: str, payload: dict[str, Any], source: str = "cli") -> dict[str, Any]:
        sent.append({"base": base, "kind": kind, "payload": payload, "source": source})
        return {"id": "j1"}

    def wait(base: str, job_id: str, on_event: Any) -> dict[str, Any]:
        on_event({"event": "progress", "data": {"message": "working"}})
        on_event({"event": "failed", "data": {"error": "a step failed and was retried"}})
        return result

    monkeypatch.setattr(client, "submit", submit)
    monkeypatch.setattr(client, "wait", wait)
    sent.append({"result": result})  # the first entry lets a test change the result
    return sent


@pytest.mark.parametrize("args,kind,check,shown", [
    (["ask", "what", "is", "TCP?"], "ask", {"prompt": "what is TCP?", "role": "assistant"}, "an answer"),
    (["agent", "architect", "design", "an", "API"], "task", {"role": "architect"}, "an answer"),
    (["qa", "office-chat"], "project_qa", {"project": "office-chat"}, "an answer"),
    (["image", "a", "lighthouse"], "image", {"prompt": "a lighthouse"}, "/out/i.png"),
    (["edit", "/in/x.png", "make", "it", "dusk"], "edit", {"image": "/in/x.png", "prompt": "make it dusk"},
     "/out/i.png"),
    (["tts", "good", "morning"], "tts", {}, "/out/a.wav"),
    (["stt", "/in/a.ogg"], "stt", {"audio": "/in/a.ogg"}, "heard"),
    (["song", "rainy", "KL", "--duration", "90"], "song", {"prompt": "rainy KL", "duration": 90}, "/out/a.wav"),
    (["film", "a", "garden", "on", "Mars"], "film", {"prompt": "a garden on Mars", "duration": 20}, "/out/v.mp4"),
    (["music", "lofi", "beat"], "music", {"caption": "lofi beat", "duration": 30}, "/out/a.wav"),
    (["video", "drone", "shot"], "video", {}, "/out/v.mp4"),
    (["search", "MAS", "guidelines"], "search", {}, "an answer"),
    (["proposal", "a", "chat", "app"], "proposal", {}, "/out/p.pdf"),
])
def test_each_command_submits_its_job(api: list[dict[str, Any]], args: list[str], kind: str,
                                      check: dict[str, Any], shown: str) -> None:
    out = runner.invoke(cli.app, args)
    assert out.exit_code == 0, out.output
    job = api[-1]
    assert job["kind"] == kind and job["base"] == "http://law.test:8100" and job["source"] == "cli"
    assert check.items() <= job["payload"].items()
    assert shown in out.stdout


def test_a_failed_job_exits_non_zero_with_its_error(api: list[dict[str, Any]]) -> None:
    api[0]["result"].clear()
    api[0]["result"].update({"status": "failed", "error": "the model ran out of memory"})
    out = runner.invoke(cli.app, ["ask", "hello"])
    assert out.exit_code == 1 and "the model ran out of memory" in out.output


def test_a_result_without_a_known_field_is_printed_as_json(api: list[dict[str, Any]]) -> None:
    api[0]["result"]["result"] = {"files": ["a.txt"]}
    out = runner.invoke(cli.app, ["ask", "hello", "--quiet"])
    assert out.exit_code == 0 and '"files"' in out.stdout and "working" not in out.output


def test_an_agent_calling_law_is_marked_as_the_agent(api: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
                                                     ) -> None:
    monkeypatch.setenv("LAW_AGENT", "1")
    runner.invoke(cli.app, ["ask", "hello"])
    assert api[-1]["source"] == "agent"


def test_jobs_cancel_and_retry_talk_to_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAW_SERVER", "http://law.test:8100")
    calls: list[tuple[str, str]] = []

    class Resp:
        def __init__(self, code: int, data: Any) -> None:
            self.status_code, self._data, self.text = code, data, str(data)

        def json(self) -> Any:
            return self._data

        def raise_for_status(self) -> None:
            return None

    def get(url: str, **k: Any) -> Resp:
        calls.append(("GET", url))
        return Resp(200, [{"id": "abc", "kind": "task", "status": "running", "created": 0, "source": "cli",
                           "payload": {"prompt": "Build it"}, "parent": None}])

    def post(url: str, **k: Any) -> Resp:
        calls.append(("POST", url))
        return Resp(404 if "nope" in url else 200, {"id": "abc", "detail": "no such job", "stage": 2, "kind": "task"})

    monkeypatch.setattr(cli.httpx, "get", get)
    monkeypatch.setattr(cli.httpx, "post", post)
    assert runner.invoke(cli.app, ["jobs"]).exit_code == 0
    assert runner.invoke(cli.app, ["cancel", "abc"]).exit_code == 0
    assert runner.invoke(cli.app, ["retry", "abc"]).exit_code == 0
    assert runner.invoke(cli.app, ["cancel", "nope"]).exit_code != 0
    assert ("POST", "http://law.test:8100/jobs/abc/cancel") in calls
    assert ("POST", "http://law.test:8100/jobs/abc/retry") in calls
    assert "from stage 3: task" in runner.invoke(cli.app, ["retry", "abc"]).stdout


def test_version() -> None:
    out = runner.invoke(cli.app, ["version"])
    assert out.exit_code == 0 and cli.__version__ in out.stdout


def test_send_reports_where_files_went_and_fails_plainly(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    from law import deliver

    pdf = tmp_path / "report.pdf"
    pdf.write_text("%PDF")
    sent: list[tuple[str, Any]] = []
    monkeypatch.setattr(deliver, "to_telegram", lambda env, items, msg: sent.append(("tg", items)) or 2)
    monkeypatch.setattr(deliver, "by_email", lambda env, tmp, items, subject, msg, to: sent.append(("mail", to))
                        or (to or "owner@example.com"))
    out = runner.invoke(cli.app, ["send", str(pdf), "--email", "--to", "you@example.com", "-m", "here"])
    assert out.exit_code == 0 and "sent to Telegram (2 chats): report.pdf" in out.stdout
    assert "emailed to you@example.com" in out.stdout and sent[1] == ("mail", "you@example.com")
    assert runner.invoke(cli.app, ["send"]).exit_code != 0  # nothing to send
    assert runner.invoke(cli.app, ["send", "-m", "hi", "--email"]).exit_code != 0  # email needs a file

    def refuse(*a: Any) -> int:
        raise deliver.DeliveryError("no Telegram token")

    monkeypatch.setattr(deliver, "to_telegram", refuse)
    out = runner.invoke(cli.app, ["send", "-m", "hi"])
    assert out.exit_code == 1 and "not sent: no Telegram token" in out.output


def test_bugfix_logs_the_bug_then_runs_the_fix(api: list[dict[str, Any]]) -> None:
    from law import bugs, projects
    from law.paths import LawPaths

    store = projects.Projects(LawPaths.from_env())
    p = store.create(projects.parse_template("name: Office Chat\nsummary: s\ndetails: d"), chat=None)
    store.save(p)
    out = runner.invoke(cli.app, ["bugfix", "office", "the", "send", "button", "does", "nothing"])
    assert out.exit_code == 0 and api[-1]["kind"] == "project_bugfix" and api[-1]["payload"] == {"project": p.id}
    from pathlib import Path

    assert [b.title for b in bugs.unresolved(Path(p.dir))] == ["the send button does nothing"]


def test_board_show_and_note(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAW_SERVER", "http://law.test:8100")
    posted: list[Any] = []

    class Resp:
        def __init__(self, code: int, data: Any) -> None:
            self.status_code, self._data, self.text = code, data, str(data)

        def json(self) -> Any:
            return self._data

    board = {"columns": [{"id": "todo", "label": "To do"}, {"id": "done", "label": "Completed"}],
             "tickets": [{"id": "OC-1", "title": "Join a room", "column": "done", "state": ""},
                         {"id": "OC-2", "title": "Send a message", "column": "todo", "state": "blocked"}]}
    monkeypatch.setattr(cli.httpx, "get", lambda url, **k: Resp(200, board) if "office" in url
                        else Resp(404, {"detail": "no such project"}))
    monkeypatch.setattr(cli.httpx, "post", lambda url, json=None, **k: posted.append(json) or Resp(200, {"id": "n1"}))
    out = runner.invoke(cli.app, ["board", "show", "office-chat"])
    assert out.exit_code == 0 and "To do (1)" in out.stdout and "OC-2" in out.stdout and "blocked" in out.stdout
    assert runner.invoke(cli.app, ["board", "show", "nope"]).exit_code == 1
    out = runner.invoke(cli.app, ["board", "note", "office-chat", "use", "PEM", "--ticket", "OC-2", "--at",
                                  "2026-11-30 10:00", "--to-agent"])
    assert out.exit_code == 0 and "noted on office-chat OC-2: n1" in out.stdout
    assert posted[-1]["text"] == "use PEM" and posted[-1]["to_agent"] is True and posted[-1]["at"] > 0


def test_api_lookup_prints_the_signatures_or_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    from law import apilookup

    monkeypatch.setattr(apilookup, "lookup", lambda name, member, **k: f"{name}: func Do(req *Request)")
    out = runner.invoke(cli.app, ["api", "http.Client", "Do", "--lang", "go"])
    assert out.exit_code == 0 and "http.Client: func Do" in out.stdout

    def missing(*a: Any, **k: Any) -> str:
        raise apilookup.ApiLookupError("no go.mod found")

    monkeypatch.setattr(apilookup, "lookup", missing)
    out = runner.invoke(cli.app, ["api", "http.Client"])
    assert out.exit_code == 1 and "no go.mod found" in out.output
