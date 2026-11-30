"""The Console's approval pop-ups: every gate and lead note waiting for the owner, answered as Telegram's buttons
would (the same project_step job, the same lead decision), and refused once answered elsewhere."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import fakeredis
import pytest
from fastapi.testclient import TestClient

from law import lead
from law.api import create_app
from law.paths import LawPaths
from law.project_memory import ProjectMemory
from law.projects import Project, Projects
from law.queue.store import JobStore

REPO = Path(__file__).resolve().parents[2]
Client = tuple[TestClient, LawPaths, JobStore]


@pytest.fixture
def client(sandbox: Path, tmp_path: Path) -> Iterator[Client]:
    repo = tmp_path / "repo"
    shutil.copytree(REPO / "settings", repo / "settings")
    paths = LawPaths(repo=repo, home=sandbox / "LAW", user_home=sandbox)
    paths.env_file.parent.mkdir(parents=True, exist_ok=True)
    paths.env_file.write_text("LAW_TELEGRAM_USER_IDS=42\n")
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    with TestClient(create_app(paths, store=store, resolve=lambda j: j)) as c:
        yield c, paths, store


def _project(paths: LawPaths, state: str, pid: str = "pantry", mode: str = "project") -> Project:
    folder = paths.projects / pid
    (folder / ".law").mkdir(parents=True, exist_ok=True)
    project = Project(id=pid, name=pid.title(), dir=str(folder), summary="s", details="d", state=state,  # type: ignore[arg-type]
                      mode=mode, version=2)  # type: ignore[arg-type]
    project.log("proposal emailed")
    Projects(paths).save(project)
    return project


def _draft(paths: LawPaths, folder: Path) -> lead.Draft:
    return lead.Leads(paths).add(project="pantry", folder=folder, ticket="P-3 scan screen", job="j1",
                                 diagnosis="reading for 40 minutes with no code", note="Write the view first.")


def _job(c: TestClient, store: JobStore, item: str, body: dict[str, Any]) -> Any:
    r = c.post(f"/approvals/{item}", json=body)
    assert r.status_code == 200, r.text
    jobs = asyncio.run(store.history(10))
    return r.json()["done"], jobs[0]


def test_open_items_are_gates_and_lead_notes_with_their_choices(client: Client) -> None:
    c, paths, _ = client
    _project(paths, "awaiting_go")
    _project(paths, "awaiting_verification", "habit")
    _project(paths, "developing", "busy")
    _project(paths, "awaiting_go", "tool", mode="code")
    draft = _draft(paths, paths.projects / "busy")
    items = {i["id"]: i for i in c.get("/approvals").json()}
    assert set(items) == {"gate-pantry-v2-awaiting_go", "gate-habit-v2-awaiting_verification",
                          "gate-tool-v2-awaiting_go", f"lead-{draft.id}"}
    go = items["gate-pantry-v2-awaiting_go"]
    assert (go["approve"], go["reject"], go["reject_note"]) == ("Go", "No go", "optional")
    assert go["title"] == "Proposal v2 for Pantry is ready" and "park" in go["note_hint"]
    assert items["gate-tool-v2-awaiting_go"]["title"] == "Plan v2 for Tool is ready"
    verify = items["gate-habit-v2-awaiting_verification"]
    assert (verify["approve"], verify["reject"], verify["reject_note"]) == ("All good", "Needs changes", "required")
    note = items[f"lead-{draft.id}"]
    assert (note["approve"], note["reject"], note["edit"]) == ("Approve", "Drop", "Write the view first.")


@pytest.mark.parametrize("state,decision,note,action", [
    ("awaiting_go", "approve", "", "go"),
    ("awaiting_go", "reject", "make it mobile-first", "nogo"),
    ("awaiting_go", "reject", "", "nogo"),  # an empty No go parks the project, as `stop` does in Telegram
    ("awaiting_verification", "approve", "ignored", "allgood"),
    ("awaiting_verification", "reject", "add a dark mode", "changes"),
])
def test_a_gate_answer_is_telegrams_decision_job(client: Client, state: str, decision: str, note: str,
                                                 action: str) -> None:
    c, paths, store = client
    _project(paths, state)
    done, job = _job(c, store, f"gate-pantry-v2-{state}", {"decision": decision, "note": note})
    assert job.kind == "project_step" and job.reply_to["chat_id"] == 42  # the result is reported in Telegram too
    assert job.payload == {"project": "pantry", "action": action, "note": "" if decision == "approve" else note,
                           "chat": 42}
    assert done
    # its job is live: a second answer (another browser, a double click) changes nothing
    assert c.post(f"/approvals/gate-pantry-v2-{state}", json={"decision": decision}).status_code == 422


def test_needs_changes_needs_a_note_and_bad_answers_are_refused(client: Client) -> None:
    c, paths, store = client
    _project(paths, "awaiting_verification")
    r = c.post("/approvals/gate-pantry-v2-awaiting_verification", json={"decision": "reject", "note": " "})
    assert r.status_code == 422 and "what should change" in r.text
    assert c.post("/approvals/gate-pantry-v2-awaiting_verification", json={"decision": "maybe"}).status_code == 422
    assert asyncio.run(store.history(10)) == []


def test_an_item_answered_elsewhere_is_gone(client: Client) -> None:
    c, paths, _ = client
    project = _project(paths, "awaiting_go")
    project.state = "developing"  # Go was tapped in Telegram
    Projects(paths).save(project)
    r = c.post("/approvals/gate-pantry-v2-awaiting_go", json={"decision": "approve"})
    assert r.status_code == 409 and "already answered" in r.text
    assert c.get("/approvals").json() == []


@pytest.mark.parametrize("decision,note,status,sent", [
    ("approve", "", "approved", "Write the view first."),
    ("approve", "Write the view first.", "approved", "Write the view first."),  # the draft unchanged
    ("approve", "Write ScanView, then its test.", "edited", "Write ScanView, then its test."),
    ("reject", "whatever", "dropped", None),
])
def test_a_lead_note_is_approved_edited_or_dropped(client: Client, decision: str, note: str, status: str,
                                                   sent: str | None) -> None:
    c, paths, _ = client
    folder = paths.projects / "pantry"
    (folder / ".law").mkdir(parents=True)
    draft = _draft(paths, folder)
    r = c.post(f"/approvals/lead-{draft.id}", json={"decision": decision, "note": note})
    assert r.status_code == 200
    decided = lead.Leads(paths).get(draft.id)
    assert decided is not None and decided.status == status
    notes = ProjectMemory(folder).take_notes() or ""
    assert (sent in notes) if sent else notes == ""
    assert c.post(f"/approvals/lead-{draft.id}", json={"decision": "approve"}).status_code == 409


def test_the_console_page_has_the_pop_ups_and_the_public_gateway_hides_them(client: Client) -> None:
    page = client[0].get("/").text
    assert 'id="asks"' in page and 'id="asks-bell"' in page and "/approvals" in page
    assert "html[data-readonly] :is(#asks, #asks-bell)" in page
