"""Black-box QA (ADR-0018): the bug list, the QA round inside a project review, `/bugfix` and the board's bug tickets."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from law import bugs
from law.paths import LawPaths

REPO = Path(__file__).resolve().parents[2]


def _ctx(payload: dict[str, Any]) -> Any:
    async def progress(_: str) -> None:
        return None

    return SimpleNamespace(job=SimpleNamespace(payload=payload, id="j1", parent="root"), progress=progress,
                           cancel_event=asyncio.Event())


def test_bug_list_numbers_parses_and_tracks_status(tmp_path: Path) -> None:
    first = bugs.add(tmp_path, "Duplicate alert missing", "Steps: scan twice\nExpected: alert\nActual: none")
    second = bugs.add(tmp_path, "Banner shows yesterday", reporter="QA")
    assert (first.id, second.id) == ("BUG-1", "BUG-2")
    text = bugs.path(tmp_path).read_text().replace("## BUG-1 · open", "## BUG-1 · verified")
    bugs.path(tmp_path).write_text(text)
    loaded = bugs.load(tmp_path)
    assert [(b.id, b.status, b.reporter) for b in loaded] == [("BUG-1", "verified", "owner"), ("BUG-2", "open", "QA")]
    assert loaded[0].body.startswith("Severity: major\nSteps: scan twice")
    assert [b.id for b in bugs.unresolved(tmp_path)] == ["BUG-2"]
    assert bugs.add(tmp_path, "third").id == "BUG-3"  # ids are never reused
    with pytest.raises(ValueError):
        bugs.add(tmp_path, "  ")


@pytest.mark.parametrize("summary,blocked", [
    ("📖 reading ~/SourceCode/pantry/api/src/main/java/org/pantry/api/ProductController.java", True),
    ("🔎 finding api/src/**/*.java", True),
    ("▶ running rg -n lookup api/src/main", True),
    ("📖 reading ~/SourceCode/pantry/README.md", False),
    ("📖 reading ~/SourceCode/pantry/.law/PROMPT.md", False),
    ("▶ running curl -sk https://127.0.0.1/api/health", False),
    ("▶ running node ~/LAW/cache/tmp/qa/scan.spec.js", False),
    ("▶ running cat ~/LAW/cache/tmp/qa/run.log", False),
    ("📖 reading ~/SourceCode/pantry/qa/scan.spec.ts", False),  # its own regression pack
    ("▶ running npx playwright test qa/", False),
])
def test_qa_may_not_read_the_product_source(summary: str, blocked: bool) -> None:
    from law.handlers.tasks import reads_product_code

    assert reads_product_code(summary, Path.home() / "SourceCode" / "pantry") is blocked


def _review_rt(tmp_path: Path) -> Any:
    paths = LawPaths(repo=REPO, home=tmp_path / "LAW", user_home=tmp_path)
    rt = SimpleNamespace(paths=paths, reg=SimpleNamespace(ports=SimpleNamespace(searxng=8888)))
    rt.roles = SimpleNamespace(get=lambda name: SimpleNamespace(model_role="judge"))
    rt.model_id = lambda role: "m"
    rt.reg.ports.llm_internal = 1
    return rt


async def test_a_qa_bug_fails_the_round_even_when_the_code_review_passes(tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "shop"
    (project / "qa").mkdir(parents=True)
    (project / "qa" / "checkout.sh").write_text("true\n")
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        prompts.append(cmd[-1])
        if "--agent" in cmd and cmd[cmd.index("--agent") + 1] == "qa":  # QA finds a bug in the running product
            bugs.add(project, "Checkout button does nothing", "Steps: ... Expected: order ... Actual: nothing", reporter="QA")
            reply = '{"tested": ["checkout: fail"], "summary": "checkout broken"}'
        else:
            reply = '{"score": 5, "issues": [], "summary": "clean code"}'
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(reply) + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "build a shop", "dir": str(project), "role": "coder", "project": "shop",
               "rubric_ref": "project.review", "version": 1,
               "spec_args": {"name": "Shop", "out": "docs/proposal", "version": 1},
               "_carry": {"answer": "done"}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    review = done.result["review"]
    assert review["score"] < 4 and review["issues"][0].startswith("BUG-1 (open, major, found by QA)")
    assert review["qa"]["tested"] == ["checkout: fail"] and "QA: checkout broken" in review["summary"]
    qa_prompt = next(p for p in prompts if "independent user" in p)
    assert "regression pack" in qa_prompt and "Retest:" in qa_prompt and ".law/BUGS.md" in qa_prompt


async def test_fix_works_from_a_bug_list_and_follows_the_bugs_protocol(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import tasks

    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        prompts.append(cmd[-1])
        return '{"type": "text", "part": {"type": "text", "text": "fixed"}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "x", "dir": str(tmp_path), "role": "coder", "issues": ["BUG-4 (open, found by owner): y"],
               "_carry": {}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_fix"](_ctx(payload))
    assert done.result["fixed"] is True
    assert "BUG-4" in prompts[0] and "status word in the heading to fixed" in prompts[0] and "QA retests" in prompts[0]


def test_bug_tickets_come_from_the_bug_list(tmp_path: Path) -> None:
    from law.board import Ticket, _bug_tickets

    bugs.add(tmp_path, "Banner wrong")
    project = SimpleNamespace(dir=str(tmp_path))
    tickets: dict[str, Ticket] = {}
    _bug_tickets(project, tickets)  # type: ignore[arg-type]
    t = tickets["BUG-1"]
    assert (t.kind, t.column, t.state, t.epic) == ("bug", "todo", "major · open", "Bugs") and "owner" in t.details


def test_severity_defaults_to_major_and_only_blocker_and_major_block(tmp_path: Path) -> None:
    bugs.add(tmp_path, "Owner: totals wrong")  # owner reports are major unless they say otherwise
    bugs.add(tmp_path, "Typo on the banner", "Severity: minor", reporter="QA")
    bugs.add(tmp_path, "App does not start", "Severity: blocker\nEvidence: ~/LAW/cache/tmp/none.png", reporter="QA")
    loaded = bugs.load(tmp_path)
    assert [b.severity for b in loaded] == ["major", "minor", "blocker"]
    assert [b.id for b in bugs.blocking(tmp_path)] == ["BUG-1", "BUG-3"]
    assert loaded[2].screenshots == []  # named but missing on disk: not attached


async def test_qa_only_run_skips_the_code_review_and_alerts_a_new_blocker(tmp_path: Path,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    from law import deliver
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "shop"
    project.mkdir()
    shot = tmp_path / "home.png"
    shot.write_bytes(b"png")
    agents: list[str] = []
    sent: list[tuple[list[Path], str]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        agents.append(cmd[cmd.index("--agent") + 1])
        bugs.add(project, "Home page is blank", f"Severity: blocker\nEvidence: {shot}", reporter="QA")
        bugs.add(project, "Button text cut off", "Severity: minor", reporter="QA")
        return '{"type": "text", "part": {"type": "text", "text": "{\\"tested\\": [\\"home: fail\\"], \\"summary\\": \\"blank home\\"}"}}'

    def fake_send(env_file: Path, files: list[Path], message: str, transport: Any = None) -> int:
        sent.append((files, message))
        return 1

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(deliver, "to_telegram", fake_send)
    payload = {"prompt": "x", "dir": str(project), "role": "coder", "project": "shop", "qa_only": True,
               "rubric_ref": "project.review", "version": 1, "spec_args": {"name": "Shop", "version": 1},
               "_carry": {}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    review = done.result["review"]
    assert agents == ["qa"]  # no code review in a QA-only run
    assert review["score"] < 4 and review["qa"]["open"][1].startswith("BUG-1 (open, blocker")
    assert any("BUG-2" in i for i in review["issues"]) and any("BUG-2" in i for i in review["qa"]["open"])
    assert len(sent) == 1 and sent[0][0] == [shot] and "blocker" in sent[0][1] and "Home page is blank" in sent[0][1]


async def test_a_minor_bug_alone_keeps_the_round_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Owner 2026-12-07: a project with open tickets is not done, minor ones included."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "shop"
    (project / "qa").mkdir(parents=True)
    (project / "qa" / "labels.sh").write_text("true\n")

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[cmd.index("--agent") + 1] == "qa":
            bugs.add(project, "Label slightly off", "Severity: minor", reporter="QA")
            reply = '{"tested": ["labels: pass"], "summary": "fine"}'
        else:
            reply = '{"score": 5, "issues": [], "summary": "clean"}'
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(reply) + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "x", "dir": str(project), "role": "coder", "project": "shop", "version": 1,
               "rubric_ref": "project.review", "spec_args": {"name": "Shop", "out": "docs/proposal", "version": 1},
               "_carry": {}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    review = done.result["review"]
    assert review["score"] < 5 and any("Label slightly off" in i for i in review["issues"])


async def test_qa_without_evidence_cannot_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-10-29: a QA session stopped mid-sentence, no bugs were on file, and Pantry got 5/5 without any test."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "shop"
    project.mkdir()
    agents: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        agents.append(cmd[cmd.index("--agent") + 1])
        reply = "I am continuing with M1 now." if agents[-1] == "qa" else '{"score": 5, "issues": [], "summary": "ok"}'
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(reply) + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "x", "dir": str(project), "role": "coder", "project": "shop", "version": 1,
               "rubric_ref": "project.review", "spec_args": {"name": "Shop", "out": "docs/proposal", "version": 1},
               "_carry": {}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    review = done.result["review"]
    assert agents.count("qa") == 2  # once more before giving up
    assert review["score"] < 4 and "QA evidence missing: no test results" in review["issues"][0]


async def test_a_design_is_checked_by_a_model_that_can_see(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "shop"
    (project / "qa").mkdir(parents=True)
    (project / "qa" / "a.sh").write_text("true\n")
    (project / "docs" / "design" / "reference").mkdir(parents=True)
    (project / "docs" / "design" / "ui-spec.md").write_text("# UI\n")
    (project / "docs" / "design" / "reference" / "look.webp").write_bytes(b"x")
    prompts: dict[str, str] = {}

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        agent = cmd[cmd.index("--agent") + 1]
        prompts[agent] = cmd[-1]
        if agent == "designer":
            bugs.add(project, "No bottom nav", "Severity: major", reporter="QA")
            reply = '{"screens": ["Home: fail"], "summary": "Home is missing"}'
        elif agent == "qa":
            reply = '{"tested": ["add: pass"], "summary": "works"}'
        else:
            reply = '{"score": 5, "issues": [], "summary": "ok"}'
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(reply) + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "x", "dir": str(project), "role": "coder", "project": "shop", "version": 1,
               "rubric_ref": "project.review", "spec_args": {"name": "Shop", "out": "docs/proposal", "version": 1},
               "_carry": {}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    assert "docs/design/reference/look.webp" in prompts["designer"] and "390 x 844" in prompts["designer"]
    assert done.result["review"]["score"] < 4 and "No bottom nav" in done.result["review"]["issues"][0]


async def test_a_document_gets_the_editor_and_a_page_check_instead_of_qa(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    book = tmp_path / "RnD" / "bank"
    (book / ".law").mkdir(parents=True)
    agents: list[str] = []
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        prompts.append(cmd[-1])
        agent = cmd[cmd.index("--agent") + 1] if "--agent" in cmd else ""
        agents.append(agent)
        if agent == "editor":
            bugs.add(book, "Ch. 2 says PIDM covers RM 200k; the source says RM 250k", "Severity: blocker",
                     reporter="editor")
            reply = '{"tested": ["ch2: fail"], "summary": "one wrong figure"}'
        elif agent == "designer":
            reply = '{"screens": ["page 14: fail"], "summary": "ledger diagram cut"}'
        else:
            reply = '{"score": 5, "issues": [], "summary": "fine"}'
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(reply) + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "write a book", "dir": str(book), "role": "writer", "project": "bank",
               "rubric_ref": "project.review", "version": 1,
               "spec_args": {"name": "Bank", "out": "docs/proposal", "version": 1, "kind": "document",
                             "spec_file": ".law/PROMPT.md (the agreed plan)"},
               "_carry": {"answer": "done"}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    review = done.result["review"]
    assert "qa" not in agents and agents[:2] == ["editor", "designer"]
    assert review["score"] < 4 and review["issues"][0].startswith("BUG-1 (open, blocker, found by editor)")
    assert any("open the cited source" in p for p in prompts) and any("pdftoppm" in p for p in prompts)


CHAPTER = """# Chapter one

Opening words.

## Licensing

BNM issues the licence.[^lic] It caps assets.[^cap]

### A sub-part

More words about licensing.

## Short

Tiny.

## Capital

Capital is RM100 million.[^ch2-cap]

[^lic]: BNM, Licensing Framework, para 5.1, https://www.bnm.gov.my/x
[^cap]: BNM FAQ, Q4, https://www.bnm.gov.my/y
"""


def test_a_document_is_split_into_sections_with_their_footnotes(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import tasks

    monkeypatch.setattr(tasks, "SECTION_WORDS_MIN", 5)
    (tmp_path / "chapters").mkdir()
    (tmp_path / "chapters" / "01-one.md").write_text(CHAPTER)
    (tmp_path / "chapters" / "02-two.md").write_text("# Two\n\n## Money\n\nIt cites one.[^cap] And more words here.\n")
    secs = tasks.doc_sections(tmp_path)
    assert [s["heading"] for s in secs] == ["Licensing", "Short + Capital", "Money"]
    first, capital, money = secs
    assert first["text"].startswith("# Chapter one") and "### A sub-part" in first["text"]  # the opening goes along
    assert "[^lic]: BNM, Licensing" in first["notes"] and "[^cap]: BNM FAQ" in first["notes"]
    assert "## Short" in capital["text"] and "[^lic]:" not in capital["text"]  # short one merged; no definitions
    assert "[^ch2-cap]: (not defined anywhere)" in capital["notes"]
    assert "[^cap]: BNM FAQ" in money["notes"]  # a definition from another chapter
    assert "02-two.md: ## Money" in tasks.doc_headings(tmp_path)


async def test_a_document_with_chapters_is_fact_checked_one_section_at_a_time(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-24: the whole-document check overflowed the editor's context and looped for 70 minutes."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    monkeypatch.setattr(tasks, "SECTION_WORDS_MIN", 5)
    book = tmp_path / "RnD" / "bank"
    (book / ".law").mkdir(parents=True)
    (book / "chapters").mkdir()
    (book / "chapters" / "01-one.md").write_text(CHAPTER)
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        agent = cmd[cmd.index("--agent") + 1] if "--agent" in cmd else ""
        if agent == "editor":
            prompts.append(cmd[-1])
            silent = "section 2 of 2" in cmd[-1]  # this unit never reports, even when asked again
            reply = "" if silent else '{"tested": ["unit: pass"], "summary": "ok"}'
        elif agent == "designer":
            reply = '{"screens": ["page 1: pass"], "summary": "fine"}'
        else:
            reply = '{"score": 5, "issues": [], "summary": "fine"}'
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(reply) + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "write a book", "dir": str(book), "role": "writer", "project": "bank",
               "rubric_ref": "project.review", "version": 1,
               "spec_args": {"name": "Bank", "out": "docs/proposal", "version": 1, "kind": "document",
                             "spec_file": ".law/PROMPT.md (the agreed plan)"},
               "_carry": {"answer": "done"}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    assert "Other sessions" in prompts[0] and "01-one.md: ## Capital" in prompts[0]  # the whole-document unit first
    assert "section 1 of 2" in prompts[1] and "It caps assets" in prompts[1] and "[^cap]: BNM FAQ" in prompts[1]
    assert "Capital is RM100 million" not in prompts[1]
    assert len(prompts) == 4  # whole, section 1, section 2 and its one retry
    review = done.result["review"]
    assert review["score"] < 4 and any("section not fact-checked: Short + Capital" in i for i in review["issues"])


async def test_a_review_that_runs_again_goes_on_from_the_next_unit(tmp_path: Path,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-25: a review round hit the 6-hour job limit in section 4 of 6 and started over from scratch.
    Each unit also runs with the chapter, RESEARCH.md and sources unreadable whole (they are searched), which keeps
    the judge model's sessions under the size where oMLX stopped reusing its prompt cache."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    monkeypatch.setattr(tasks, "SECTION_WORDS_MIN", 5)
    book = tmp_path / "RnD" / "bank"
    (book / ".law").mkdir(parents=True)
    (book / "chapters").mkdir()
    (book / "chapters" / "01-one.md").write_text(CHAPTER)
    rt = _review_rt(tmp_path)
    first = tasks.doc_sections(book)[0]
    progress = tasks.review_progress_file(rt.paths.cache, "j1", 1)
    tasks.save_review_progress(progress, {"whole": {"tested": ["retest: pass"], "summary": "earlier run"},
                                          tasks.section_key(first): {"tested": ["s1: pass"], "summary": "s1 ok"}})
    prompts: list[str] = []
    limits: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        agent = cmd[cmd.index("--agent") + 1] if "--agent" in cmd else ""
        if agent == "editor":
            prompts.append(cmd[-1])
            limits.append(kw["env"].get("OPENCODE_CONFIG_CONTENT", ""))
            reply = '{"tested": ["unit: pass"], "summary": "ok"}'
        elif agent == "designer":
            reply = '{"screens": ["page 1: pass"], "summary": "fine"}'
        else:
            reply = '{"score": 5, "issues": [], "summary": "fine"}'
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(reply) + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "write a book", "dir": str(book), "role": "writer", "project": "bank",
               "rubric_ref": "project.review", "version": 1,
               "spec_args": {"name": "Bank", "out": "docs/proposal", "version": 1, "kind": "document",
                             "spec_file": ".law/PROMPT.md (the agreed plan)"},
               "_carry": {"answer": "done"}}
    await tasks.make_handlers(rt)["task_review"](_ctx(payload))
    assert len(prompts) == 1 and "section 2 of 2" in prompts[0]  # only the unit not done before
    assert not re.search(r"<YYYY-MM-DD HH:MM>", prompts[0]) and re.search(r"editor · \d{4}-\d\d-\d\d \d\d:\d\d",
                                                                          prompts[0])
    deny = json.loads(limits[0])["agent"]["editor"]["permission"]["read"]
    assert deny["*chapters/*"] == deny["*.law/RESEARCH.md"] == deny["*sources/*"] == "deny" and deny["*"] == "allow"
    shell = json.loads(limits[0])["agent"]["editor"]["permission"]["bash"]
    assert shell["cat *chapters/*"] == shell["* cat *sources/*"] == "deny" and shell["*"] == "allow"
    assert not progress.exists()  # the round is over: the next round checks everything again


def test_an_edited_section_is_checked_again() -> None:
    from law.handlers import tasks

    sec = {"file": "chapters/01.md", "heading": "Capital", "text": "RM100 million"}
    assert tasks.section_key(sec) != tasks.section_key({**sec, "text": "RM300 million"})
    assert tasks.read_limits("editor", ()) == {}


async def test_qa_cannot_verify_a_bug_the_fix_stage_never_fixed(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """The same rule as the editor's (seen 2026-11-25), for every reviewer: QA, editor and designer."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "shop"
    (project / "qa").mkdir(parents=True)
    (project / "qa" / "checkout.sh").write_text("true\n")
    bugs.add(project, "Checkout button does nothing", "Steps: ...", reporter="QA")
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        prompts.append(cmd[-1])
        if "--agent" in cmd and cmd[cmd.index("--agent") + 1] == "qa":
            f = bugs.path(project)
            f.write_text(f.read_text().replace("· open ·", "· verified ·"))
            reply = '{"tested": ["checkout: pass"], "summary": "works"}'
        else:
            reply = '{"score": 5, "issues": [], "summary": "clean code"}'
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(reply) + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "build a shop", "dir": str(project), "role": "coder", "project": "shop",
               "rubric_ref": "project.review", "version": 1,
               "spec_args": {"name": "Shop", "out": "docs/proposal", "version": 1},
               "_carry": {"answer": "done"}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    assert [b.status for b in bugs.load(project)] == ["open"]
    assert done.result["review"]["issues"][0].startswith("BUG-1 (open")
    qa_prompt = next(p for p in prompts if "independent user" in p)
    assert "{now}" not in qa_prompt and not re.search(r"<YYYY", qa_prompt)


async def test_a_later_round_checks_only_the_sections_that_changed(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """Owner 2026-11-25: round 2 re-checked every section for a handful of edits. The retests still run every round."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    monkeypatch.setattr(tasks, "SECTION_WORDS_MIN", 5)
    book = tmp_path / "RnD" / "bank"
    (book / ".law").mkdir(parents=True)
    (book / "chapters").mkdir()
    chapter = book / "chapters" / "01-one.md"
    chapter.write_text(CHAPTER)
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        agent = cmd[cmd.index("--agent") + 1] if "--agent" in cmd else ""
        if agent == "editor":
            prompts.append(cmd[-1])
            reply = '{"tested": ["unit: pass"], "summary": "ok"}'
        elif agent == "designer":
            reply = '{"screens": ["page 1: pass"], "summary": "fine"}'
        else:
            reply = '{"score": 5, "issues": [], "summary": "fine"}'
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(reply) + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    rt = _review_rt(tmp_path)
    payload = {"prompt": "write a book", "dir": str(book), "role": "writer", "project": "bank",
               "rubric_ref": "project.review", "version": 1,
               "spec_args": {"name": "Bank", "out": "docs/proposal", "version": 1, "kind": "document",
                             "spec_file": ".law/PROMPT.md (the agreed plan)"},
               "_carry": {"answer": "done"}}
    await tasks.make_handlers(rt)["task_review"](_ctx(payload))
    assert len(prompts) == 3  # whole + 2 sections
    prompts.clear()
    chapter.write_text(CHAPTER.replace("RM100 million", "RM300 million"))  # the fix stage edits one section
    await tasks.make_handlers(rt)["task_review"](_ctx({**payload, "version": 2}))
    assert len(prompts) == 2 and "Other sessions" in prompts[0] and "RM300 million" in prompts[1]


async def test_an_editor_that_stops_before_its_report_finishes_it_in_the_same_session(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-25: the editor confirmed three wrong figures, called it "initial evidence gathering" and stopped;
    a fresh session started the section over and lost them."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    monkeypatch.setattr(tasks, "SECTION_WORDS_MIN", 5)
    book = tmp_path / "RnD" / "bank"
    (book / ".law").mkdir(parents=True)
    (book / "chapters").mkdir()
    (book / "chapters" / "01-one.md").write_text(CHAPTER)
    cmds: list[list[str]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        agent = cmd[cmd.index("--agent") + 1] if "--agent" in cmd else ""
        if agent == "editor":
            cmds.append(cmd)
            early = "section 1 of 2" in cmd[-1]  # stops after gathering evidence
            reply = "Initial evidence gathering done." if early else '{"tested": ["unit: pass"], "summary": "ok"}'
            return ('{"type": "text", "sessionID": "ses_e1", "part": {"type": "text", "text": '
                    + json.dumps(reply) + '}}')
        reply = ('{"screens": ["page 1: pass"], "summary": "fine"}' if agent == "designer"
                 else '{"score": 5, "issues": [], "summary": "fine"}')
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(reply) + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "write a book", "dir": str(book), "role": "writer", "project": "bank",
               "rubric_ref": "project.review", "version": 1,
               "spec_args": {"name": "Bank", "out": "docs/proposal", "version": 1, "kind": "document",
                             "spec_file": ".law/PROMPT.md (the agreed plan)"},
               "_carry": {"answer": "done"}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    follow = cmds[2]  # whole, section 1, then section 1 continued
    assert follow[follow.index("--session") + 1] == "ses_e1" and follow[-1] == tasks.REPORT_DUE
    assert len(cmds) == 4  # no fresh restart of section 1
    assert not any("section not fact-checked" in i for i in done.result["review"]["issues"])


async def test_a_finding_without_a_fix_estimate_is_sent_back_for_one(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-27: the editor filed BUG-19..24 without the [est …] the format asks for (its context was compacted),
    so the board had no time for the fix round. The same session is asked to add them; its report stays the answer."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "shop"
    (project / "qa").mkdir(parents=True)
    (project / "qa" / "checkout.sh").write_text("true\n")
    bugs.add(project, "Old bug from an earlier round", "Steps: ...", reporter="QA")  # not this session's: left alone
    calls: list[list[str]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        calls.append(cmd)
        if "--agent" in cmd and cmd[cmd.index("--agent") + 1] == "qa":
            f = bugs.path(project)
            if "--session" in cmd:  # the follow-up: tag the new finding
                f.write_text(f.read_text().replace("Total shows 0", "Total shows 0 [est 20m]"))
                reply = "done"
            else:
                bugs.add(project, "Total shows 0", "Steps: ...", reporter="QA", severity="minor")
                reply = '{"tested": ["total: fail"], "summary": "total wrong"}'
        else:
            reply = '{"score": 5, "issues": [], "summary": "clean code"}'
        return ('{"type": "text", "sessionID": "ses_q1", "part": {"type": "text", "text": '
                + json.dumps(reply) + '}}')

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "build a shop", "dir": str(project), "role": "coder", "project": "shop",
               "rubric_ref": "project.review", "version": 1,
               "spec_args": {"name": "Shop", "out": "docs/proposal", "version": 1},
               "_carry": {"answer": "done"}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    follow = [c for c in calls if "--session" in c]
    assert len(follow) == 1 and "BUG-2" in follow[0][-1] and "BUG-1" not in follow[0][-1]
    assert [b.est for b in bugs.load(project)] == [None, 1200]
    assert "total wrong" in done.result["review"]["summary"]


def test_unestimated_lists_only_new_findings_without_a_tag(tmp_path: Path) -> None:
    bugs.add(tmp_path, "Old one", "x")
    before = bugs.path(tmp_path).read_text()
    bugs.add(tmp_path, "New tagged [est 15m]", "x")
    bugs.add(tmp_path, "New untagged", "x")
    assert bugs.unestimated(tmp_path, before) == ["BUG-3"]


async def test_a_fix_session_out_of_time_hands_the_rest_to_another_fix_stage(tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-28: 26 bugs took longer than one 4 h session; three timeouts used up the retries and the stage died
    with 12 fixed. With progress made, the stage ends cleanly and asks for one more, which gets only the bugs left."""
    from law.handlers import tasks

    for title in ("First", "Second"):
        bugs.add(tmp_path, title, "Steps: ...", reporter="QA")
    issues = bugs.as_issues(bugs.load(tmp_path))
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        prompts.append(cmd[-1])
        f = bugs.path(tmp_path)
        f.write_text(f.read_text().replace("BUG-1 · open", "BUG-1 · fixed", 1))
        raise TimeoutError

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "x", "dir": str(tmp_path), "role": "coder", "issues": issues, "_carry": {}}
    handlers = tasks.make_handlers(_review_rt(tmp_path))
    done = await handlers["task_fix"](_ctx(payload))
    assert done.result["_again"] is True and done.result["fixed"] is True

    prompts.clear()  # the repeated stage: BUG-1 is fixed, so only BUG-2 is asked for; this time no progress at all
    with pytest.raises(TimeoutError):  # no bug fixed in the session: a real failure, retried as before
        await handlers["task_fix"](_ctx({**payload, "_carry": {"review": done.result["review"]}}))
    assert "BUG-2" in prompts[0] and "BUG-1" not in prompts[0]


async def test_a_repeated_fix_stage_with_nothing_left_ends_at_once(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import tasks

    bugs.add(tmp_path, "Only", "Steps: ...", reporter="QA")
    issues = bugs.as_issues(bugs.load(tmp_path))
    f = bugs.path(tmp_path)
    f.write_text(f.read_text().replace("· open ·", "· fixed ·"))

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        raise AssertionError("no session should start")

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_fix"](
        _ctx({"prompt": "x", "dir": str(tmp_path), "role": "coder", "issues": issues, "_carry": {}}))
    assert done.result["fixed"] is True and "_again" not in done.result


async def test_an_opencode_hiccup_continues_the_same_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-27: QA round 1 failed three times on 'Tool call not allowed while generating summary' and a refused
    tool call, and waited 3 h for a retry each time. The same session goes on instead."""
    from law.handlers import tasks
    from law.queue.worker import Fatal

    calls: list[list[str]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        calls.append(cmd)
        line = '{"type": "text", "sessionID": "ses_h1", "part": {"type": "text", "text": "working"}}'
        kw["describe"](line)
        if len(calls) == 1:
            raise Fatal("opencode exited 1: Tool call not allowed while generating summary: bash")
        return '{"type": "text", "sessionID": "ses_h1", "part": {"type": "text", "text": "fixed"}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "x", "dir": str(tmp_path), "role": "coder", "issues": ["make it faster"], "_carry": {}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_fix"](_ctx(payload))
    assert done.result["answer"] == "fixed"
    assert calls[1][calls[1].index("--session") + 1] == "ses_h1" and "did not run" in calls[1][-1]


async def test_a_documents_reviewer_searches_the_chapters_instead_of_reading_them_whole(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import tasks

    (tmp_path / "chapters").mkdir()
    (tmp_path / "chapters" / "01-intro.md").write_text("## 1.1 Start\n\nText.\n")
    seen: list[tuple[str, dict[str, str]]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        seen.append((cmd[-1], kw["env"]))
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(
            '{"score": 4, "issues": [], "summary": "fine"}') + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "write a chapter", "dir": str(tmp_path), "role": "writer", "_carry": {"answer": "done"}}
    await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    prompt, env = seen[0]
    assert "rg -n -C 3" in prompt
    rule = json.loads(env["OPENCODE_CONFIG_CONTENT"])["agent"]["reviewer"]["permission"]["read"]
    assert rule["*chapters/*"] == "deny"


async def test_a_document_too_big_for_the_reviewers_memory_is_searched(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-12-03: the proposal reviewer read a 154 KB proposal.md whole on a 28K-token model and compacted and
    re-read it for 3 h. A file over a third of the model's context is refused whole and mapped by heading."""
    from law.handlers import tasks

    out = tmp_path / "docs" / "proposal"
    out.mkdir(parents=True)
    (out / "proposal.md").write_text("# 1. Executive summary\n\n" + "word " * 9000 + "\n## 1.1 Scope\n\nText.\n")
    (out / "research.md").write_text("# Research\n\nShort.\n")
    seen: list[tuple[str, dict[str, str]]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        seen.append((cmd[-1], kw["env"]))
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(
            '{"score": 4, "issues": [], "summary": "fine"}') + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    rt = _review_rt(tmp_path)
    rt.reg.model = lambda mid: SimpleNamespace(context=28672)
    payload = {"prompt": "x", "dir": str(tmp_path), "role": "writer", "spec_args": {"out": "docs/proposal"},
               "_carry": {"answer": "done"}}
    await tasks.make_handlers(rt)["task_review"](_ctx(payload))
    prompt, env = seen[0]
    assert "will not open docs/proposal/proposal.md whole" in prompt and "  4: ## 1.1 Scope" in prompt
    assert "sed -n" in prompt and "research.md whole" not in prompt
    rule = json.loads(env["OPENCODE_CONFIG_CONTENT"])["agent"]["reviewer"]["permission"]
    assert rule["read"]["*docs/proposal/proposal.md"] == "deny" and "*docs/proposal/research.md" not in rule["read"]
    assert rule["bash"]["cat *docs/proposal/proposal.md"] == "deny"


async def test_a_code_reviewer_reads_files_freely(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import tasks

    envs: list[dict[str, str]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        envs.append(kw["env"])
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(
            '{"score": 4, "issues": [], "summary": "fine"}') + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "build it", "dir": str(tmp_path), "role": "coder", "_carry": {"answer": "done"}}
    await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    assert "OPENCODE_CONFIG_CONTENT" not in envs[0]


async def test_a_review_that_runs_again_after_the_page_check_goes_on_from_the_reviewer(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-29: the reviewer hit the job's 6 h limit; the retry redid the editor and the page check."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    monkeypatch.setattr(tasks, "SECTION_WORDS_MIN", 5)
    book = tmp_path / "RnD" / "bank"
    (book / ".law").mkdir(parents=True)
    (book / "chapters").mkdir()
    (book / "chapters" / "01-one.md").write_text(CHAPTER)
    rt = _review_rt(tmp_path)
    progress = tasks.review_progress_file(rt.paths.cache, "j1", 1)
    done = {"whole": {"tested": ["retest: pass"], "summary": "earlier run"},
            **{tasks.section_key(s): {"tested": ["s: pass"], "summary": "ok"} for s in tasks.doc_sections(book)},
            tasks.PAGES_UNIT: {"reply": '{"screens": ["page 1: pass"], "summary": "fine"}'}}
    tasks.save_review_progress(progress, done)
    agents: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        agents.append(cmd[cmd.index("--agent") + 1] if "--agent" in cmd else "")
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(
            '{"score": 5, "issues": [], "summary": "fine"}') + '}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "write a book", "dir": str(book), "role": "writer", "project": "bank",
               "rubric_ref": "project.review", "version": 1,
               "spec_args": {"name": "Bank", "out": "docs/proposal", "version": 1, "kind": "document",
                             "spec_file": ".law/PROMPT.md (the agreed plan)"},
               "_carry": {"answer": "done"}}
    done_review = await tasks.make_handlers(rt)["task_review"](_ctx(payload))
    assert agents == ["reviewer"]
    assert "no page check" not in json.dumps(done_review.result)
    assert not progress.exists()


async def test_a_fix_session_that_stops_to_ask_is_told_to_go_on(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-29: fix round 2 fixed 3 of 26 bugs, then ended on "needs your call"; QA round 3 retested the rest
    for 5 h. The same session goes on while it keeps fixing bugs."""
    from law.handlers import tasks

    for title in ("First", "Second", "Third"):
        bugs.add(tmp_path, title, "Steps: ...", reporter="QA")
    issues = bugs.as_issues(bugs.load(tmp_path))
    calls: list[list[str]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        calls.append(cmd)
        if len(calls) <= 2:  # the first session fixes BUG-1, the second BUG-2; the third fixes nothing
            f = bugs.path(tmp_path)
            f.write_text(f.read_text().replace(f"BUG-{len(calls)} · open", f"BUG-{len(calls)} · fixed", 1))
        return ('{"type": "text", "sessionID": "ses_1", "part": {"type": "text", "text": '
                '"Checkpoint: needs your call before I go further."}}')

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "x", "dir": str(tmp_path), "role": "coder", "issues": issues, "_carry": {}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_fix"](_ctx(payload))
    assert done.result["fixed"] is True and len(calls) == 3
    assert "no one answers during this stage" in calls[0][-1]
    assert "--session" in calls[1] and "ses_1" in calls[1]
    assert "Still not fixed: BUG-2, BUG-3." in calls[1][-1] and "Still not fixed: BUG-3." in calls[2][-1]


def test_a_loop_is_a_few_actions_repeated_with_no_edit_for_long_enough() -> None:
    from law.handlers.tasks import LOOP_HEAD, LOOP_MINUTES, LOOP_WINDOW, loop_in

    def window(actions: list[str], minutes: float) -> list[tuple[float, str]]:
        step = minutes * 60 / (len(actions) - 1)
        return [(i * step, a) for i, a in enumerate(actions)]

    seen = ["📖 reading ~/x/docs/proposal/proposal.md"] * 11 + ["📖 reading ~/x/docs/proposal/research.md"] * 5
    found = loop_in(window(seen, 20))  # the 2026-12-03 review: two files, read again and again
    assert found is not None and found.startswith(LOOP_HEAD) and "research.md" in found and "20 min" in found
    assert loop_in(window(seen[:-1], 20)) is None  # not a full window yet
    assert loop_in(window(seen, LOOP_MINUTES - 1)) is None  # quick checks, not a loop
    assert loop_in(window([*seen[:-1], "✏️ editing ~/x/docs/proposal/proposal.md"], 30)) is None  # it is writing
    varied = [f"▶ running rg -n term{i} docs" for i in range(LOOP_WINDOW)]
    assert loop_in(window(varied, 60)) is None  # many different searches: working


async def test_a_looping_reviewer_is_told_at_once_and_the_owner_gets_a_lead_note(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from law import lead
    from law.handlers import tasks
    from law.handlers.base import Steered

    (tmp_path / ".law").mkdir()
    clock = iter(range(0, 10**6, 120))  # two minutes between actions
    monkeypatch.setattr(tasks.time, "time", lambda: float(next(clock)))
    cmds: list[list[str]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        cmds.append(cmd)
        out = '{"type": "text", "sessionID": "ses_r1", "part": {"type": "text", "text": "reading"}}'
        if len(cmds) == 1:
            for _ in range(tasks.LOOP_WINDOW):
                if message := kw["steer"]("📖 reading ~/p/docs/proposal/proposal.md"):
                    raise Steered(out, message)
        return '{"type": "text", "part": {"type": "text", "text": ' + json.dumps(
            '{"score": 4, "issues": [], "summary": "fine"}') + '}}'

    async def lead_says_nothing(*a: Any, **kw: Any) -> str:
        return '{"stuck": false, "diagnosis": "", "note": ""}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    rt = _review_rt(tmp_path)
    rt.llm = SimpleNamespace(chat=lead_says_nothing)
    payload = {"prompt": "x", "dir": str(tmp_path), "project": "habit", "role": "writer",
               "spec_ref": "proposal.fixrules", "_carry": {"answer": "done"}}
    ctx = _ctx(payload)
    ctx.job.kind = "task_review"
    await tasks.make_handlers(rt)["task_review"](ctx)
    await asyncio.gather(*tasks._lead_tasks)
    assert cmds[1][cmds[1].index("--session") + 1] == "ses_r1" and cmds[1][-1].startswith(tasks.LOOP_HEAD)
    [draft] = lead.Leads(rt.paths).all()  # the lead had no better note: LAW's own goes to the owner
    assert draft.ticket == "review (proposal.fixrules)" and draft.note == tasks.LOOP_NOTE
    assert "going round in circles" in draft.diagnosis and "step review (proposal.fixrules)" in lead.message(draft)


async def test_qa_searches_a_spec_too_big_for_its_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-12-05: HabitSpend's QA read the 24,755-word proposal.md whole on the 28K-token QA model, compacted
    and re-read it every 4-5 minutes without testing. A code project's QA gets the same heading map and refusal."""
    from law.handlers import tasks

    out = tmp_path / "docs" / "proposal"
    out.mkdir(parents=True)
    (out / "proposal.md").write_text("# 1. Summary\n\n" + "word " * 9000 + "\n## 1.1 Acceptance\n\nText.\n")
    (tmp_path / "qa").mkdir()
    (tmp_path / "qa" / "README.md").write_text("bash qa/run_all.sh\n")
    (tmp_path / "qa" / "run_all.sh").write_text("true\n")
    seen: list[tuple[str, dict[str, str]]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] == "bash":  # LAW's own run of the regression pack
            return "ok"
        seen.append((cmd[-1], kw["env"]))
        return '{"type": "text", "part": {"type": "text", "text": "{\\"tested\\": [\\"home: pass\\"], \\"summary\\": \\"ok\\"}"}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    rt = _review_rt(tmp_path)
    rt.reg.model = lambda mid: SimpleNamespace(context=28672)
    payload = {"prompt": "x", "dir": str(tmp_path), "role": "coder", "project": "app", "qa_only": True,
               "rubric_ref": "project.review", "version": 1, "spec_args": {"name": "App", "version": 1},
               "_carry": {}}
    await tasks.make_handlers(rt)["task_review"](_ctx(payload))
    prompt, env = seen[0]
    assert "will not open docs/proposal/proposal.md whole" in prompt and "## 1.1 Acceptance" in prompt
    rule = json.loads(env["OPENCODE_CONFIG_CONTENT"])["agent"]["qa"]["permission"]
    assert rule["read"]["*docs/proposal/proposal.md"] == "deny"


def test_qa_runs_its_checks_into_a_log() -> None:
    """Seen 2026-12-05: QA ran the full test suite onto the screen, filled its 28K context and ran it again."""
    from law.handlers import tasks

    task = tasks.QA_TASK.format(name="App", version=1, folder="/x", spec_file="docs/proposal/proposal.md", now="t")
    assert "> $TMPDIR/qa.log 2>&1" in task and "never onto the screen" in task


async def test_law_runs_the_gate_once_and_a_cut_short_qa_still_counts(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-12-05: HabitSpend's QA reran the 10-minute suite 5-8 times a round, compacted and ended two rounds
    without a report. LAW now runs the gate once and hands QA the log; results QA wrote to qa/results.md count."""
    from law.handlers import tasks

    (tmp_path / ".law").mkdir()
    (tmp_path / ".law" / "check.sh").write_text("true\n")
    (tmp_path / "qa").mkdir()
    (tmp_path / "qa" / "run_all.sh").write_text("bash .law/check.sh\nxcodebuild test\n")  # the pack runs the gate
    prompts: list[str] = []
    gate_runs = 0

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        nonlocal gate_runs
        if cmd[0] == "bash" and cmd[1] in (".law/check.sh", "qa/run_all.sh"):
            gate_runs += 1
            return "Test Suite 'All tests' passed\nExecuted 84 tests, with 0 failures\n"
        prompts.append(cmd[-1])
        with (tmp_path / "qa" / "results.md").open("a") as f:
            f.write("- Add a habit and check in: pass - UI test log line 40\n")
        return '{"type": "text", "part": {"type": "text", "text": "still testing the expenses flow"}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "x", "dir": str(tmp_path), "role": "coder", "project": "app", "qa_only": True,
               "rubric_ref": "project.review", "version": 1, "spec_args": {"name": "App", "version": 1},
               "_carry": {}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    assert gate_runs == 1 and "LAW already ran qa/run_all.sh" in prompts[0]
    assert "it passed" in prompts[0] and "Executed 84 tests" in prompts[0] and "qa/results.md" in prompts[0]
    assert done.result["review"]["qa"]["tested"] == ["Add a habit and check in: pass"]  # taken at once, no rerun


def test_qa_results_and_gate_summary() -> None:
    from law.handlers import tasks

    out = "noise\nTest Case '-[A testB]' failed (1.0 seconds).\nExecuted 9 tests, with 1 failure\ndebugger version error:"
    assert tasks.gate_summary(out, 65).startswith("it FAILED (exit 65): Test Case")
    assert "debugger" not in tasks.gate_summary(out, 65)


@pytest.mark.parametrize(("summary", "rerun"), [
    ("▶ running bash .law/check.sh > $TMPDIR/qa.log 2>&1", True),
    ("▶ running bash qa/run_all.sh", True),
    ('▶ running xcodebuild test -project A.xcodeproj -scheme A -destination "$X"', True),
    ('▶ running xcodebuild test -scheme A -only-testing:ATests/BudgetTests > $TMPDIR/t.log', False),
    ("▶ running rg -n fail ~/LAW/cache/tmp/qa-gate-app.log", False),
])
def test_qa_rerunning_the_whole_run_is_caught(summary: str, rerun: bool) -> None:
    """Seen 2026-12-06: told LAW had run the gate, HabitSpend's QA still started it and the suite six times in 40 min."""
    from law.handlers.tasks import QA_RERUN

    assert bool(QA_RERUN.match(summary)) is rerun


async def test_qa_that_stops_on_its_plan_goes_on_in_the_same_session(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-12-06: HabitSpend's QA ended two sessions on "I will proceed now" with nothing tested."""
    from law.handlers import tasks

    (tmp_path / "qa").mkdir()
    (tmp_path / "qa" / "check_home.sh").write_text("true\n")
    calls: list[list[str]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        calls.append(cmd)
        if len(calls) == 1:
            text = "I will now run the tests for F-1. I will proceed now."
        else:
            text = '{"tested": ["F-1: pass"], "summary": "ok"}'
        return ('{"type": "text", "sessionID": "ses_qa1", "part": {"type": "text", "text": '
                + json.dumps(text) + "}}")

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "x", "dir": str(tmp_path), "role": "coder", "project": "app", "qa_only": True,
               "rubric_ref": "project.review", "version": 1, "spec_args": {"name": "App", "version": 1},
               "_carry": {}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    assert done.result["review"]["qa"]["tested"] == ["F-1: pass"]
    assert calls[1][calls[1].index("--session") + 1] == "ses_qa1" and calls[1][-1] == tasks.QA_CONTINUE


def test_qa_results_read_lines_and_table_rows(tmp_path: Path) -> None:
    """Seen 2026-12-06: QA wrote its results as a Markdown table, not `<requirement>: pass` lines."""
    from law.handlers import tasks

    (tmp_path / "qa").mkdir()
    (tmp_path / "qa" / "results.md").write_text(
        "# QA\n\nF-2 Streaks: pass - StreakTests\n\n| Req ID | Feature | Status | Evidence |\n|---|---|---|---|\n"
        "| F-1 | Create a habit | PASS | qa_f1.log |\n| F-4 | Expenses | FAIL | qa_f4.log |\n")
    assert tasks.qa_results(tmp_path) == ["F-2 Streaks: pass", "F-1 Create a habit: pass", "F-4 Expenses: fail"]


def test_a_qa_report_in_its_own_shape_takes_the_results_file(tmp_path: Path) -> None:
    """Seen 2026-12-06: QA tested all 13 requirements, wrote them to qa/results.md, and ended with
    {"status": "completed", "results": {...}} instead of a `tested` list; LAW threw the round away."""
    from law.handlers import tasks

    (tmp_path / "qa").mkdir()
    (tmp_path / "qa" / "results.md").write_text("| F-1 | Create a habit | PASS | log |\n")
    reply = 'All verified.\n```json\n{"status": "completed", "results": {"requirements_verified": 1}}\n```'
    report = tasks.qa_report(reply, tmp_path)
    assert report["tested"] == ["F-1 Create a habit: pass"] and report["status"] == "completed"


def test_a_design_in_the_spec_counts_for_the_design_review(tmp_path: Path) -> None:
    """Seen 2026-12-06: HabitSpend's design brief lived in its proposal, no docs/design/, so no design review ran."""
    from law.handlers import tasks

    (tmp_path / "docs" / "proposal").mkdir(parents=True)
    spec = tmp_path / "docs" / "proposal" / "proposal.md"
    spec.write_text("# Product requirements\n\n# Design brief\n\n## Colour\n")
    assert tasks.design_docs(tmp_path, "docs/proposal/proposal.md") == ["docs/proposal/proposal.md (its design section)"]
    spec.write_text("# Product requirements\n")
    assert tasks.design_docs(tmp_path, "docs/proposal/proposal.md") == []
    (tmp_path / "docs" / "design").mkdir()
    (tmp_path / "docs" / "design" / "home.png").write_bytes(b"png")
    assert tasks.design_docs(tmp_path, "docs/proposal/proposal.md") == ["docs/design/home.png"]


def test_the_design_review_judges_polish_on_every_platform() -> None:
    from law.handlers import tasks

    task = tasks.DESIGN_TASK.format(name="App", version=1, folder="/x", design="d", now="t")
    assert "xcrun simctl io booted screenshot" in task and "unpolished" in task and "weekday picker" in task


async def test_many_bugs_are_fixed_one_at_a_time_and_a_big_spec_is_searched(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-12-06: 14 design bugs at once; the coder read 20 files and the 25K-word proposal without saving,
    and LAW stopped it as researching without code."""
    from law import bugs as bug_list
    from law.handlers import tasks

    out = tmp_path / "docs" / "proposal"
    out.mkdir(parents=True)
    (out / "proposal.md").write_text("# Design brief\n\n" + "word " * 9000 + "\n## S-5 Habit detail\n")
    (tmp_path / ".law").mkdir()
    ids = [bug_list.add(tmp_path, f"design gap {n}").id for n in range(4)]
    seen: list[tuple[str, dict[str, str]]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        seen.append((cmd[-1], kw["env"]))
        for b in ids:
            text = (tmp_path / ".law" / "BUGS.md").read_text().replace(f"## {b} · open", f"## {b} · fixed")
            (tmp_path / ".law" / "BUGS.md").write_text(text)
        return '{"type": "text", "part": {"type": "text", "text": "fixed"}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    rt = _review_rt(tmp_path)
    rt.reg.model = lambda mid: SimpleNamespace(context=28672)
    issues = [f"{b} design gap" for b in ids]
    payload = {"prompt": "x", "dir": str(tmp_path), "role": "coder", "spec_args": {"out": "docs/proposal"},
               "issues": issues, "_carry": {}}
    await tasks.make_handlers(rt)["task_fix"](_ctx(payload))
    prompt, env = seen[0]
    assert "Work one bug at a time" in prompt and "will not open docs/proposal/proposal.md whole" in prompt
    rule = json.loads(env["OPENCODE_CONFIG_CONTENT"])["agent"]["coder"]["permission"]["read"]
    assert rule["*docs/proposal/proposal.md"] == "deny"


def test_qa_results_read_rows_without_outer_pipes_once_each(tmp_path: Path) -> None:
    """Seen 2026-12-06: QA wrote "F-1 | ... | PASSED | ..." rows (no outer pipes), three times over; LAW read none
    and kept telling it the report was missing."""
    from law.handlers import tasks

    (tmp_path / "qa").mkdir()
    (tmp_path / "qa" / "results.md").write_text(
        "# QA results\n\nF-1 | Habits: create | PASSED | HabitFormUITests\nF-2 | Streaks | FAILED | StreakTests\n"
        "F-1 | Habit creation | PASSED | again\n")
    assert tasks.qa_results(tmp_path) == ["F-1 Habit creation: pass", "F-2 Streaks: fail"]


def test_qa_gets_the_requirement_list_and_must_cover_it(tmp_path: Path) -> None:
    """Seen 2026-12-06: QA guessed requirement names and a round covering 2 of 13 counted as tested."""
    from law.handlers import tasks

    (tmp_path / "docs" / "proposal").mkdir(parents=True)
    (tmp_path / "docs" / "proposal" / "proposal.md").write_text(
        "# Product requirements\n\n## F-1 Create and manage a habit — Must\n\ntext\n\n## F-2 Streak calculation — "
        "Must\n\n## F-12 Accessibility — Must\n\n### F-1 mentioned again\n")
    reqs = tasks.requirements(tmp_path, "docs/proposal/proposal.md")
    assert reqs == [("F-1", "Create and manage a habit"), ("F-2", "Streak calculation"), ("F-12", "Accessibility")]
    assert tasks.untested(reqs, ["F-1 Create a habit: pass", "F-12 Accessibility: pass"]) == ["F-2"]
    assert tasks.untested(reqs, ["F-12 Accessibility: pass", "F-2 Streak rules: fail"]) == ["F-1"]  # F-12 is not F-1
    # a wrong title does not count (seen 2026-12-07: "F-1 Onboarding" for "F-1 Create and manage a habit")
    assert tasks.untested(reqs, ["F-1 Onboarding: pass", "F-2 Streak calculation: pass",
                                 "F-12 Accessibility: pass"]) == ["F-1"]


async def test_a_qa_round_missing_requirements_is_not_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import tasks

    (tmp_path / "docs" / "proposal").mkdir(parents=True)
    (tmp_path / "docs" / "proposal" / "proposal.md").write_text("## F-1 Habits — Must\n\n## F-2 Streaks — Must\n")
    (tmp_path / "qa").mkdir()
    (tmp_path / "qa" / "check.sh").write_text("true\n")
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        prompts.append(cmd[-1])
        return '{"type": "text", "part": {"type": "text", "text": "{\\"tested\\": [\\"F-1 Habits: pass\\"], \\"summary\\": \\"ok\\"}"}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "x", "dir": str(tmp_path), "role": "coder", "project": "app", "qa_only": True,
               "rubric_ref": "project.review", "version": 1, "spec_args": {"name": "App", "version": 1},
               "_carry": {}}
    done = await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    assert "- F-2: Streaks" in prompts[0] and "F-2: Streaks" in (tmp_path / "qa" / "requirements.md").read_text()
    assert any("no result for F-2" in i for i in done.result["review"]["issues"])


async def test_qa_is_asked_for_a_verdict_on_every_fixed_ticket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-12-07: QA tested every requirement but left 28 fixed tickets unverified, so none could close."""
    from law import bugs as bug_list
    from law.handlers import tasks

    (tmp_path / ".law").mkdir()
    (tmp_path / "qa").mkdir()
    (tmp_path / "qa" / "check.sh").write_text("true\n")
    b = bug_list.add(tmp_path, "Day picker looks poor")
    text = (tmp_path / ".law" / "BUGS.md").read_text().replace(f"## {b.id} · open", f"## {b.id} · fixed")
    (tmp_path / ".law" / "BUGS.md").write_text(text)
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        prompts.append(cmd[-1])
        if "still need your retest" in cmd[-1]:
            done = (tmp_path / ".law" / "BUGS.md").read_text().replace(f"## {b.id} · fixed", f"## {b.id} · verified")
            (tmp_path / ".law" / "BUGS.md").write_text(done)
        return ('{"type": "text", "sessionID": "ses_q", "part": {"type": "text", "text": '
                '"{\\"tested\\": [\\"F-1 Habits: pass\\"], \\"summary\\": \\"ok\\"}"}}')

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    payload = {"prompt": "x", "dir": str(tmp_path), "role": "coder", "project": "app", "qa_only": True,
               "rubric_ref": "project.review", "version": 1, "spec_args": {"name": "App", "version": 1},
               "_carry": {}}
    await tasks.make_handlers(_review_rt(tmp_path))["task_review"](_ctx(payload))
    assert any(f"still need your retest: {b.id}" in p for p in prompts)
    assert bug_list.load(tmp_path)[0].status == "verified"
