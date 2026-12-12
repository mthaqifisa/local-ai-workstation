"""Project lifecycle: template, state machine, phases and gates (agents and git faked where needed)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from law import bugs, projects, secrets, specs
from law.handlers import project as project_handlers
from law.handlers.tasks import agent_env, build_section, plan_complete, project_env
from law.paths import LawPaths
from law.queue.worker import Done, Stages

REPO = Path(__file__).resolve().parents[2]
FILLED = """/code new
name: Office Chat
repo:
repo_url:
stack: Spring Boot + Angular
thinking: high
summary: Chat for everyone on the office Wi-Fi
details:
One username per device.
Modern UI.
"""


def test_template_round_trip():
    fields = projects.parse_template(FILLED)
    assert fields["proposal"] == "brief"  # the default depth
    assert projects.parse_template(FILLED.replace("thinking: high", "thinking: high\nproposal: full"))[
        "proposal"] == "full"
    assert fields["repo"] == "office-chat" and fields["thinking"] == "high"
    assert fields["details"] == "One username per device.\nModern UI."
    assert projects.parse_template(projects.TEMPLATE.replace("name:", "name: X").replace(
        "summary:", "summary: s").replace("details:", "details: d"))["repo"] == "x"


@pytest.mark.parametrize("change,error", [
    (("name: Office Chat", "name:"), "name"),
    (("thinking: high", "thinking: max"), "low, medium or high"),
    (("repo:", "repo: Bad Name"), "folder name"),
    (("repo_url:", "repo_url: https://user:secret@github.com/me/x.git"), "without a password"),
])
def test_template_errors_say_what_is_wrong(change, error):
    with pytest.raises(projects.TemplateError, match=error):
        projects.parse_template(FILLED.replace(*change))


def test_repo_urls():
    for url in ("https://github.com/me/office-chat.git", "git@github.com:me/office-chat.git"):
        assert projects.parse_template(FILLED.replace("repo_url:", f"repo_url: {url}"))["repo_url"] == url


def _project(**kw: Any) -> projects.Project:
    base = dict(id="office-chat", name="Office Chat", dir="/x", summary="s", details="d")
    return projects.Project(**{**base, **kw})


def test_state_machine():
    p = _project(state="awaiting_go")
    assert projects.decide(p, "go") == "develop" and p.state == "developing"
    with pytest.raises(ValueError, match="will ask for your decision when it is ready"):
        projects.decide(p, "go")
    p.state = "awaiting_verification"
    assert projects.decide(p, "changes", "add file sharing") == "proposal"
    assert (p.state, p.version, p.feedback) == ("proposing", 2, "add file sharing")
    p.state = "awaiting_go"
    assert projects.decide(p, "nogo", "") == "" and p.state == "parked"
    assert projects.decide(p, "resume", "smaller scope") == "proposal" and p.version == 3
    p.state = "awaiting_verification"
    assert projects.decide(p, "allgood") == "" and p.state == "done"
    with pytest.raises(ValueError, match="no repo_url"):
        projects.decide(p, "push")
    with pytest.raises(ValueError, match="say what should change"):
        projects.decide(_project(state="awaiting_verification"), "changes", " ")
    assert [e.event for e in p.history] == ["go", "changes", "nogo", "resume", "allgood"]


def test_store_finds_projects_by_prefix(tmp_path: Path):
    store = projects.Projects(LawPaths(repo=REPO, home=tmp_path / "LAW", user_home=tmp_path))
    p = store.create(projects.parse_template(FILLED), chat=7)
    store.save(p)
    assert store.get("office").name == "Office Chat" and store.get("office-chat").chat == 7
    assert (Path(p.dir) / ".law" / "project.json").exists()
    with pytest.raises(projects.TemplateError, match="already exists"):
        store.create(projects.parse_template(FILLED), chat=7)
    with pytest.raises(KeyError, match="office-chat"):
        store.get("nope")


def _rt(tmp_path: Path) -> Any:
    paths = LawPaths(repo=REPO, home=tmp_path / "LAW", user_home=tmp_path)
    paths.projects.mkdir(parents=True, exist_ok=True)
    secrets.write(paths.env_file, {"LAW_REPORT_EMAIL": "me@example.com"})
    return SimpleNamespace(paths=paths, reg=SimpleNamespace(ports=SimpleNamespace(searxng=8888)))


def _ctx(payload: dict[str, Any]) -> Any:
    async def progress(_: str) -> None:
        return None

    return SimpleNamespace(job=SimpleNamespace(payload=payload, id="j", parent=None), progress=progress,
                           cancel_event=asyncio.Event())


def _run(rt: Any, kind: str, payload: dict[str, Any]) -> Any:
    return asyncio.run(project_handlers.make_handlers(rt)[kind](_ctx(payload)))


def test_new_project_makes_a_repo_and_runs_the_proposal_to_the_gate(tmp_path: Path):
    rt = _rt(tmp_path)
    out = _run(rt, "project_new", {"fields": projects.parse_template(FILLED), "chat": 7})
    assert isinstance(out, Stages)
    kinds = [s["kind"] for s in out.specs]
    assert kinds[0] == "task_translate" and "task_work" in kinds and kinds[-3:] == ["proposal_mail", "project_tickets", "project_gate"]
    folder = rt.paths.projects / "office-chat"
    assert (folder / ".git").is_dir() and (folder / "docs" / "proposal" / "assets").is_dir()
    # documents don't use the project's thinking level (that is for its code): sections are written with thinking
    # off, research at the researcher's own level
    work = [s["payload"] for s in out.specs if s["kind"] == "task_work"]
    assert all(w.get("effort") == "off" for w in work if w.get("section"))
    assert all("effort" not in w for w in work if not w.get("section"))
    assert all(s["payload"].get("spec_args", {}).get("depth") in (None, "brief") for s in out.specs)
    headings = [w["spec_args"]["heading"] for w in work if w.get("section")]
    assert "Design brief" in headings and "Implementation plan, effort and risks" in headings  # it is the build spec
    check = next(s["payload"] for s in out.specs if s["kind"] == "proposal_check")
    assert check["spec"] is True


def test_go_runs_environment_milestones_reviews_then_the_verify_gate(tmp_path: Path):
    rt = _rt(tmp_path)
    store = projects.Projects(rt.paths)
    p = store.create(projects.parse_template(FILLED), chat=7)
    p.state = "awaiting_go"
    store.save(p)
    out = _run(rt, "project_step", {"project": "office", "action": "go", "chat": 7})
    stages = out.specs
    assert "prepares the Mac" in specs.resolve(stages[0]["payload"]) and stages[0]["payload"]["stall_min"] == 45
    assert stages[0]["payload"]["effort"] == "xhigh"  # the project's thinking level drives development
    milestones = [s for s in stages if s["payload"].get("milestone")]
    assert len(milestones) == project_handlers.MILESTONE_STAGES
    assert [s["kind"] for s in stages[-10:]] == ["task_review", "task_fix"] * 3 + [
        "task_work", "proposal_render", "proposal_mail", "project_gate"]
    assert "proposal.md (version 1)" in specs.resolve(stages[-5]["payload"], "rubric")
    handover = specs.resolve(stages[-4]["payload"])
    assert "SYSTEM HANDOVER" in handover and "screenshots" in handover and "docs/handover/handover.md" in handover
    assert stages[-3]["payload"]["doc"] == "handover" and stages[-2]["payload"]["out"] == "docs/handover"
    assert store.get("office-chat").state == "developing"


def test_a_decision_at_the_wrong_moment_is_refused_as_information(tmp_path: Path):
    rt = _rt(tmp_path)
    store = projects.Projects(rt.paths)
    store.save(store.create(projects.parse_template(FILLED), chat=7))  # state: proposing
    done = _run(rt, "project_step", {"project": "office-chat", "action": "go"})  # e.g. an old Go button
    assert isinstance(done, Done) and done.result["refused"] is True
    assert "proposing (version 1)" in done.result["answer"] and "gate" not in done.result
    assert store.get("office-chat").state == "proposing"
    unknown = _run(rt, "project_step", {"project": "nope", "action": "go"})
    assert "no single project matches" in unknown.result["answer"]


def test_gates_record_the_state_and_offer_buttons(tmp_path: Path):
    rt = _rt(tmp_path)
    store = projects.Projects(rt.paths)
    p = store.create(projects.parse_template(FILLED), chat=7)
    Path(p.dir, ".law").mkdir(parents=True)
    Path(p.dir, ".law", "PLAN.md").write_text("## Proposal v1 sections\n- [ ] appendix\n"
                                              "## Build version 1\n- [x] backend\n- [ ] frontend UI\n")
    store.save(p)
    done = _run(rt, "project_gate", {"project": p.id, "gate": "proposal", "_carry": {"review": {"score": 5}}})
    assert isinstance(done, Done) and done.result["gate"]["actions"] == ["go", "nogo"]
    assert "5/5" in done.result["answer"] and store.get(p.id).state == "awaiting_go"
    done = _run(rt, "project_gate", {"project": p.id, "gate": "verify", "_carry": {"review": {"score": 4}}})
    assert done.result["gate"]["actions"] == ["allgood", "changes"] and "frontend UI" in done.result["answer"]
    assert "appendix" not in done.result["answer"]  # only the build's unfinished milestones are reported
    assert store.get(p.id).state == "awaiting_verification"
    assert "still open" not in done.result["answer"]
    bugs.add(Path(p.dir), "Totals wrong", "Severity: blocker", reporter="QA")
    bugs.add(Path(p.dir), "Typo", "Severity: minor", reporter="QA")
    done = _run(rt, "project_gate", {"project": p.id, "gate": "verify", "_carry": {"review": {"score": 3}}})
    assert done.result["answer"].startswith("⚠️") and "2 bug(s) still open (1 blocking)" in done.result["answer"]


def test_a_finished_document_project_sends_its_pdf_with_the_verify_question(tmp_path: Path, monkeypatch: Any):
    mailed: list[tuple[list[Path], str]] = []
    monkeypatch.setattr(project_handlers.deliver, "by_email",
                        lambda env, work, files, subject, message, to=None: mailed.append((files, subject)) or "x")
    rt = _rt(tmp_path)
    store = projects.Projects(rt.paths)
    p = store.create(projects.parse_template(FILLED), chat=7)
    p.kind = "document"
    Path(p.dir).mkdir(parents=True)
    store.save(p)
    done = _run(rt, "project_gate", {"project": p.id, "gate": "verify", "_carry": {"review": {"score": 4}}})
    assert "pdf" not in done.result  # not built yet: nothing to attach
    Path(p.dir, "book.pdf").write_bytes(b"%PDF-1.7")
    done = _run(rt, "project_gate", {"project": p.id, "gate": "verify", "_carry": {"review": {"score": 4}}})
    assert done.result["pdf"] == str(Path(p.dir, "book.pdf")) and "attached here" in done.result["answer"]
    assert done.result["gate"]["actions"] == ["allgood", "changes"] and "README" not in done.result["answer"]
    assert [files for files, _ in mailed] == [[Path(p.dir, "book.pdf")]] and "emailed to you" in done.result["answer"]


def test_plan_complete_counts_only_this_versions_build_section(tmp_path: Path):
    law = tmp_path / ".law"
    law.mkdir()
    assert not plan_complete(tmp_path, 1)
    (law / "PLAN.md").write_text("## Build version 1\n- [x] a\n- [x] b\n")
    assert plan_complete(tmp_path, 1) and not plan_complete(tmp_path, 2)
    (law / "PLAN.md").write_text("## Build version 1\n- [x] a\n## Build version 2\n- [ ] c\n")
    assert plan_complete(tmp_path, 1) and not plan_complete(tmp_path, 2)
    # a finished proposal checklist for v2 must not look like a finished v2 build
    (law / "PLAN.md").write_text("## Proposal v2 sections\n- [x] summary\n## Build version 1\n- [x] a\n")
    assert not plan_complete(tmp_path, 2)
    # unticked research steps elsewhere don't block a finished build
    (law / "PLAN.md").write_text("## Research\n- [ ] more sources\n## Build version 2\n- [x] c\n### Notes\nx\n")
    assert plan_complete(tmp_path, 2)


def test_project_env_and_thinking_level_reach_the_agent(tmp_path: Path):
    (tmp_path / ".law").mkdir()
    (tmp_path / ".law" / "env.sh").write_text('export JAVA_HOME=/opt/jdk21\nexport PATH="/opt/jdk21/bin:$PATH"\n')
    env = project_env(tmp_path)
    assert env["JAVA_HOME"] == "/opt/jdk21" and env["PATH"].startswith("/opt/jdk21/bin:")
    assert project_env(tmp_path / "nope") == {}
    rt = _rt(tmp_path)
    rt.paths.config.mkdir(parents=True, exist_ok=True)
    (rt.paths.config / "opencode-coder-xhigh.json").write_text("{}")
    assert agent_env(rt, "coder", "xhigh")["OPENCODE_CONFIG"].endswith("opencode-coder-xhigh.json")
    assert agent_env(rt, "coder", "low")["OPENCODE_CONFIG"].endswith("opencode-coder.json")  # no such file
    assert agent_env(rt, "coder")["COLIMA_HOME"] == str(rt.paths.home / "colima")  # never a second VM
    assert agent_env(rt, "coder")["DOCKER_HOST"].endswith("/colima/default/docker.sock")
    assert agent_env(rt, "coder")["TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE"] == "/var/run/docker.sock"


def test_cloning_uses_the_repo_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rt = _rt(tmp_path)
    calls: list[list[str]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        calls.append(cmd)
        Path(cmd[-1]).mkdir(parents=True)  # noqa: ASYNC240 - the clone creates the folder
        return ""

    monkeypatch.setattr(project_handlers, "run_cmd", fake_run_cmd)
    fields = projects.parse_template(FILLED.replace("repo_url:", "repo_url: https://github.com/me/office-chat.git"))
    _run(rt, "project_new", {"fields": fields, "chat": 7})
    assert calls[0][:2] == ["git", "clone"] and calls[0][2] == "https://github.com/me/office-chat.git"


def test_tickets_under_milestones_decide_completion(tmp_path: Path):
    law = tmp_path / ".law"
    law.mkdir()
    board = ("## Build version 1\n### M1 Backend API\n- [x] LC-1 domain\n- [x] LC-2 join endpoint\n"
             "### M2 Frontend\n- [ ] LC-3 chat screen\n## Proposal v2 sections\n- [x] summary\n")
    (law / "PLAN.md").write_text(board)
    assert not plan_complete(tmp_path, 1)  # an unticked ticket in a later milestone keeps the build open
    (law / "PLAN.md").write_text(board.replace("- [ ] LC-3", "- [x] LC-3"))
    assert plan_complete(tmp_path, 1)


def test_development_spec_asks_for_a_ticket_board(tmp_path: Path):
    rt = _rt(tmp_path)
    store = projects.Projects(rt.paths)
    p = store.create(projects.parse_template(FILLED), chat=7)
    p.state = "awaiting_go"
    store.save(p)
    out = _run(rt, "project_step", {"project": "office-chat", "action": "go"})
    spec = next(specs.resolve(s["payload"]) for s in out.specs if s["payload"].get("milestone"))
    assert "### M1" in spec and 'commits the work as the ticket' in spec and "## Build version 1" in spec

CODE_FILLED = FILLED.replace("/code new", "/code new").replace("thinking: high", "thinking: low")


def test_code_projects_plan_in_the_chat_then_build_without_documents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rt = _rt(tmp_path)
    out = _run(rt, "project_new", {"fields": projects.parse_template(CODE_FILLED), "chat": 7, "mode": "code"})
    assert [s["kind"] for s in out.specs] == ["code_plan", "project_gate"]  # no research, proposal or email
    store = projects.Projects(rt.paths)
    assert store.get("office-chat").mode == "code"

    async def fake_answer(*a: Any, **k: Any) -> str:
        return "**What I'll build**: an office chat.\n**Stack**: Spring Boot 4.1 on JDK 21."

    monkeypatch.setattr(project_handlers, "answer", fake_answer)
    plan = _run(rt, "code_plan", {"project": "office-chat"})
    assert "Spring Boot 4.1" in plan.result["plan"]
    assert "Spring Boot 4.1" in (Path(store.get("office-chat").dir) / ".law" / "PROMPT.md").read_text()
    gate = _run(rt, "project_gate", {"project": "office-chat", "gate": "plan", "_carry": plan.result})
    assert gate.result["gate"]["actions"] == ["go", "nogo"] and "Plan v1: Office Chat" in gate.result["answer"]
    dev = _run(rt, "project_step", {"project": "office-chat", "action": "go"})
    kinds = [s["kind"] for s in dev.specs]
    assert "proposal_render" not in kinds and kinds[-1] == "project_gate"  # no handover document
    assert ".law/PROMPT.md" in specs.resolve(dev.specs[1]["payload"])  # builds from the agreed plan


def test_a_no_go_on_a_code_plan_revises_the_plan(tmp_path: Path):
    rt = _rt(tmp_path)
    store = projects.Projects(rt.paths)
    p = store.create(projects.parse_template(CODE_FILLED), chat=7, mode="code")
    p.state = "awaiting_go"
    store.save(p)
    out = _run(rt, "project_step", {"project": "office-chat", "action": "nogo", "note": "use Postgres"})
    assert [s["kind"] for s in out.specs] == ["code_plan", "project_gate"]
    assert store.get("office-chat").version == 2 and "use Postgres" in store.get("office-chat").request()


def test_an_adopted_plan_can_become_a_first_proposal_with_new_tickets(tmp_path: Path):
    rt = _rt(tmp_path)
    store = projects.Projects(rt.paths)
    p = store.create(projects.parse_template(CODE_FILLED), chat=7, mode="code")
    p.state = "awaiting_go"
    store.save(p)
    Path(p.dir).mkdir(parents=True, exist_ok=True)
    out = _run(rt, "project_step", {"project": "office-chat", "action": "nogo", "note": "replan", "proposal": True})
    kinds = [s["kind"] for s in out.specs]
    assert store.get("office-chat").mode == "project" and store.get("office-chat").version == 2
    assert kinds[-2:] == ["project_tickets", "project_gate"]
    refs = [s["payload"].get("spec_ref") for s in out.specs]
    assert "proposal.research" in refs  # no document to revise: it researches and writes the first one


def test_a_proposals_tickets_reach_the_build_section_before_the_go(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rt = _rt(tmp_path)
    store = projects.Projects(rt.paths)
    p = store.create(projects.parse_template(FILLED), chat=7)
    p.version = 2
    store.save(p)
    (Path(p.dir) / ".law").mkdir(parents=True, exist_ok=True)
    assert _run(rt, "project_tickets", {"project": "office-chat"}).result == {}  # no document: the build writes them
    (Path(p.dir) / "docs" / "proposal").mkdir(parents=True)
    (Path(p.dir) / "docs" / "proposal" / "proposal.md").write_text("# The proposal")

    prompts: list[str] = []

    async def reply(_rt: Any, _role: str, messages: list[dict[str, str]], *_: Any, **__: Any) -> str:
        prompts.append(messages[0]["content"])
        return "### M1 Setup\n- [ ] OC-1 Repo (acceptance: builds)"

    monkeypatch.setattr(project_handlers, "answer", reply)
    _run(rt, "project_tickets", {"project": "office-chat"})
    plan = (Path(p.dir) / ".law" / "PLAN.md").read_text()
    assert "## Build version 2" in plan and "OC-1 Repo" in plan
    # owner 2026-12-02: the tickets are written from the owner's request too (its requested tests reach them), and
    # steps only the owner can do go to the hand-over checklist instead of a ticket no agent can finish
    assert p.request() in prompts[0] and "owner hand-over checklist" in prompts[0] and "UI" in prompts[0]


def test_email_resends_the_latest_document_and_unsent_gates_offer_it(tmp_path: Path):
    rt = _rt(tmp_path)
    store = projects.Projects(rt.paths)
    p = store.create(projects.parse_template(FILLED), chat=7)
    store.save(p)
    assert "no document" in _run(rt, "project_step", {"project": "office-chat", "action": "email"}).result["answer"]
    docs = Path(p.dir) / "docs" / "proposal"
    docs.mkdir(parents=True)
    (docs / "proposal-v2.pdf").write_bytes(b"%PDF")
    out = _run(rt, "project_step", {"project": "office-chat", "action": "email"})
    assert out.specs[0]["kind"] == "proposal_mail" and out.carry["pdf"].endswith("proposal-v2.pdf")
    gate = _run(rt, "project_gate", {"project": "office-chat", "gate": "proposal",
                                     "_carry": {"pdf": str(docs / "proposal-v2.pdf"), "emailed": None}})
    assert gate.result["gate"]["actions"] == ["go", "nogo", "email"]



def test_dev_and_fix_stages_say_how_apps_call_law():
    from law.handlers.project import law_services

    note = law_services()
    assert "host.docker.internal" in note and "fast model `" in note and "timeout" in note and "507" in note


def test_adopt_brings_a_hand_made_project_to_the_board(tmp_path: Path) -> None:
    paths = LawPaths(home=tmp_path / "LAW", repo=tmp_path, user_home=tmp_path)
    folder = tmp_path / "Pantry-iOS"
    (folder / ".law").mkdir(parents=True)
    (folder / ".law" / "PLAN.md").write_text("# PLAN\n- [x] 1 scaffold\n")
    (folder / ".law" / "project.json").write_text(json.dumps({
        "id": "pantry-ios", "name": "Pantry-iOS", "dir": "/wrong", "summary": "s", "details": "d", "state": "planning",
        "chat": 0, "tickets": [{"id": "P-01", "title": "Setup", "phase": 1, "phase_name": "Foundation",
                                "description": "Make it", "acceptance_criteria": ["builds", "runs"]}]}))
    store = projects.Projects(paths)
    assert store.all() == []
    adopted = store.adopt(folder)
    assert (adopted.state, adopted.mode, adopted.dir, adopted.chat) == ("awaiting_go", "code", str(folder), None)
    assert [p.id for p in store.all()] == ["pantry-ios"]
    section = build_section(folder, 1)
    assert section and "- [ ] P-01 Setup" in section and "### M1 Foundation" in section
    assert "Acceptance: builds; runs" in section
    assert "P-01 Setup" in (folder / ".law" / "PROMPT.md").read_text()
    assert projects.decide(adopted, "go") == "develop"
    assert store.adopt(folder).id == "pantry-ios"  # twice is harmless


def test_repo_may_sit_in_one_group_folder_and_keeps_a_flat_id(tmp_path: Path) -> None:
    from law.projects import Projects, TemplateError, parse_template, project_id
    fields = parse_template("name: Digital Bank\nsummary: A book.\nrepo: RnD/digital-bank\ndetails: all of it")
    assert fields["repo"] == "RnD/digital-bank" and project_id(fields["repo"]) == "digital-bank"
    paths = LawPaths(repo=tmp_path, home=tmp_path / "LAW", user_home=tmp_path)
    project = Projects(paths).create(fields, chat=None)
    assert project.id == "digital-bank" and project.dir == str(tmp_path / "SourceCode" / "RnD" / "digital-bank")
    for bad in ("R&D/x", "Digital Bank", "a/b/c", "../x"):
        with pytest.raises(TemplateError):
            parse_template(f"name: x\nsummary: s\nrepo: {bad}\ndetails: d")


def test_a_document_project_is_built_by_the_writer_with_book_rules():
    from law.handlers.project import DOC_RULES
    from law.projects import TemplateError, parse_template

    fields = parse_template("name: Digital Bank\nkind: document\nsummary: a book\ndetails: chapters")
    assert fields["kind"] == "document"
    with pytest.raises(TemplateError, match="kind"):
        parse_template("name: X\nkind: poem\nsummary: s\ndetails: d")
    args = {"name": "Digital Bank", "version": 1, "out": "docs", "key": "DB", "kind": "document"}
    dev = specs.resolve({"spec_ref": "project.dev", "spec_args": args}) or ""
    assert DOC_RULES.strip()[:40] in dev and "host.docker.internal" not in dev
    review = specs.resolve({"rubric_ref": "project.review", "spec_args": args}, "rubric") or ""
    assert "chapter of a book" in review
    soft = specs.resolve({"spec_ref": "project.dev", "spec_args": {**args, "kind": "software"}}) or ""
    assert "host.docker.internal" in soft


def test_rnd_documents_live_in_the_rnd_folder(tmp_path):
    from law.projects import TEMPLATES, Projects, parse_template

    paths = LawPaths(repo=REPO, home=tmp_path / "LAW", user_home=tmp_path)
    fields = parse_template(TEMPLATES["rnd"].replace("name:", "name: Digital Bank").replace(
        "summary:", "summary: a book").replace("details:", "details: chapters"))
    doc = Projects(paths).create({**fields, "kind": "document"}, chat=None, mode="code")
    assert doc.dir == str(tmp_path / "RnD" / "digital-bank") and doc.kind == "document"
    app = Projects(paths).create({**fields, "repo": "bank-app"}, chat=None, mode="code")
    assert app.dir == str(tmp_path / "SourceCode" / "bank-app") and app.kind == "software"


def test_the_owner_names_who_a_project_is_for(tmp_path: Path) -> None:
    """Readers for an /rnd document, users for software: the planner designs for exactly these."""
    from law.projects import TEMPLATES, parse_template

    rnd = parse_template(TEMPLATES["rnd"].replace("name:", "name: Field Guide").replace(
        "readers:", "readers: park rangers, hikers new to the area").replace("summary:", "summary: a guide")
        .replace("details:", "details: trails and safety"))
    assert rnd["readers"] == "park rangers, hikers new to the area"
    code = parse_template(TEMPLATES["code"].replace("name:", "name: Pantry").replace("users:", "users: a family")
                          .replace("summary:", "summary: an app").replace("details:", "details: scan items"))
    assert code["users"] == "a family"
    assert "readers:" in TEMPLATES["rnd"] and "users:" in TEMPLATES["project"] and "users:" in TEMPLATES["code"]


def test_a_document_with_code_gets_its_own_code_repo(tmp_path):
    from law import book_kit
    from law.projects import TEMPLATES, Projects, parse_template

    paths = LawPaths(repo=REPO, home=tmp_path / "LAW", user_home=tmp_path)
    fields = parse_template(TEMPLATES["rnd"].replace("name:", "name: Ledger Book").replace(
        "code:", "code: Go ledger service and a Java client").replace("summary:", "summary: a book").replace(
        "details:", "details: chapters"))
    assert "code:" in TEMPLATES["rnd"] and fields["code"] == "Go ledger service and a Java client"
    doc = Projects(paths).create({**fields, "kind": "document"}, chat=None, mode="code")
    assert doc.dir == str(tmp_path / "RnD" / "ledger-book")
    assert doc.code_dir == str(tmp_path / "SourceCode" / "ledger-book")
    assert "Working code: Go ledger service" in doc.request() and "SourceCode/ledger-book" in doc.request()
    plain = Projects(paths).create({**fields, "repo": "plain-book", "code": "", "kind": "document"}, chat=None,
                                   mode="code")
    assert plain.code_dir == "" and "Working code" not in plain.request()
    taken = tmp_path / "SourceCode" / "taken-book"
    taken.mkdir(parents=True)
    (taken / "x.txt").write_text("not a repo")
    with pytest.raises(projects.TemplateError, match="not a git repo"):
        Projects(paths).create({**fields, "repo": "taken-book", "kind": "document"}, chat=None, mode="code")
    book = tmp_path / "RnD" / "ledger-book"
    book.mkdir(parents=True)
    (book / "book.md").write_text('---\ntitle: "T"\nlang: en\n---\n')
    assert book_kit.set_code_repo(book, "~/SourceCode/ledger-book")
    assert (book / "book.md").read_text() == '---\ntitle: "T"\nlang: en\ncode-repo: ~/SourceCode/ledger-book\n---\n'
    assert not book_kit.set_code_repo(book, "~/SourceCode/ledger-book")  # already there


def test_new_document_with_code_creates_the_repo_and_names_it_in_the_book(tmp_path: Path):
    rt = _rt(tmp_path)
    rt.paths.rnd.mkdir(parents=True, exist_ok=True)
    fields = projects.parse_template(projects.TEMPLATES["rnd"].replace("name:", "name: Ledger Book").replace(
        "code:", "code: a Go service").replace("summary:", "summary: a book").replace("details:", "details: ch"))
    with contextlib.suppress(Exception):  # the plan's model call is not wired here; the repo work comes first
        _run(rt, "project_new", {"fields": {**fields, "kind": "document"}, "chat": 7, "mode": "code"})
    repo = rt.paths.projects / "ledger-book"
    assert (repo / ".git").is_dir() and (repo / "README.md").is_file()
    line = next(ln for ln in (rt.paths.rnd / "ledger-book" / "book.md").read_text().splitlines()
                if ln.startswith("code-repo:"))
    assert line.endswith("SourceCode/ledger-book")


def test_nogo_stop_parks_the_project_instead_of_revising_it():
    """2026-12-04: `/nogo carfueltracker stop` started a plan v2 with "stop" as the requested change."""
    p = _project(state="awaiting_go")
    assert projects.decide(p, "nogo", " Stop ") == "" and p.state == "parked" and p.version == 1
    p.state = "awaiting_go"
    assert projects.decide(p, "nogo", "stop using SQLite") == "proposal" and p.feedback == "stop using SQLite"


def test_a_bugfix_loops_until_tickets_close_then_updates_and_resends_the_handover(tmp_path: Path):
    """Owner 2026-12-06/07: the fixed screens must reach the hand-over PDF, resent; and a bugfix run must not stop
    with open tickets, nor leave the project done while they are open."""
    from law import bugs

    rt = _rt(tmp_path)
    store = projects.Projects(rt.paths)
    p = store.create(projects.parse_template(FILLED), chat=7)
    p.state = "done"
    store.save(p)
    folder = Path(p.dir)
    (folder / ".law").mkdir(parents=True, exist_ok=True)
    b1 = bugs.add(folder, "Day picker looks poor")
    (folder / "docs" / "handover").mkdir(parents=True)
    (folder / "docs" / "handover" / "handover.md").write_text("# Overview\n")
    stages = _run(rt, "project_bugfix", {"project": p.id}).specs
    assert [s["kind"] for s in stages] == ["task_fix", "task_review", "project_bug_report"]
    assert store.get(p.id).state == "developing"  # not done while a ticket is open

    still = _run(rt, "project_bug_report", {"project": p.id, "bugs": b1.id, "round": 1})
    assert [s["kind"] for s in still.result["_more"]] == ["task_fix", "task_review", "project_bug_report"]
    assert still.result["_more"][-1]["payload"]["round"] == 2

    text = (folder / ".law" / "BUGS.md").read_text().replace(f"## {b1.id} · open", f"## {b1.id} · verified")
    (folder / ".law" / "BUGS.md").write_text(text)
    closed = _run(rt, "project_bug_report", {"project": p.id, "bugs": b1.id, "round": 2})
    assert [s["kind"] for s in closed.result["_more"]] == ["task_work", "proposal_render", "proposal_mail"]
    update = specs.resolve(closed.result["_more"][0]["payload"])
    assert "BUG-1" in update and "new real screenshot" in update
    assert closed.result["gate"]["actions"] == ["allgood", "changes"]
    assert store.get(p.id).state == "awaiting_verification"


def test_the_round_limit_reports_open_tickets_and_allgood_is_refused(tmp_path: Path):
    from law import bugs

    rt = _rt(tmp_path)
    store = projects.Projects(rt.paths)
    p = store.create(projects.parse_template(FILLED), chat=7)
    store.save(p)
    folder = Path(p.dir)
    (folder / ".law").mkdir(parents=True, exist_ok=True)
    bugs.add(folder, "Chip contrast")
    out = _run(rt, "project_bug_report", {"project": p.id, "bugs": "BUG-1",
                                          "round": project_handlers.BUGFIX_ROUNDS})
    assert "still not closed" in out.result["answer"] and "_more" not in out.result
    project = store.get(p.id)
    import pytest

    with pytest.raises(ValueError, match="1 open ticket"):
        projects.decide(project, "allgood")


def test_handover_command_refreshes_an_existing_handover_only(tmp_path: Path):
    rt = _rt(tmp_path)
    store = projects.Projects(rt.paths)
    p = store.create(projects.parse_template(FILLED), chat=7)
    store.save(p)
    assert "no hand-over document yet" in _run(rt, "project_handover", {"project": p.id}).result["answer"]
    (Path(p.dir) / "docs" / "handover").mkdir(parents=True)
    (Path(p.dir) / "docs" / "handover" / "handover.md").write_text("# Overview\n")
    kinds = [s["kind"] for s in _run(rt, "project_handover", {"project": p.id}).specs]
    assert kinds == ["task_work", "proposal_render", "proposal_mail"]


def test_a_project_started_from_a_board_gets_its_design_files(tmp_path: Path) -> None:
    from law.queue.worker import Fatal

    rt = _rt(tmp_path)
    staged = rt.paths.tmp / "draw-design-1"
    staged.mkdir(parents=True)
    for name in ("board.png", "board.svg", "board.tldr"):
        (staged / name).write_text(name)
    _run(rt, "project_new", {"fields": projects.parse_template(CODE_FILLED), "chat": 7, "mode": "code",
                             "design": str(staged)})
    design = next(rt.paths.projects.iterdir()) / "docs" / "design"
    assert sorted(p.name for p in design.iterdir()) == ["board.png", "board.svg", "board.tldr"]
    assert not staged.exists()  # the staging folder is LAW's and is removed
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    with pytest.raises(Fatal, match="design files"):  # only LAW's own tmp folder is read
        _run(rt, "project_new", {"fields": {**projects.parse_template(CODE_FILLED), "repo": "other"},
                                 "chat": 7, "mode": "code", "design": str(elsewhere)})
