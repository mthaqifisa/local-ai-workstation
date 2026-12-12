"""Development one ticket per fresh agent session, checked by LAW's own run of `.law/check.sh` (ADR-0019)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from law.handlers.tasks import next_ticket
from law.paths import LawPaths
from law.queue.worker import Fatal

REPO = Path(__file__).resolve().parents[2]
PLAN = ("# Plan\n\n## Build version 1\n### M1 API\n- [x] P-1 skeleton\n- [ ] P-2 products\n  - [ ] detail\n"
        "- [ ] P-3 batches\n### M2 UI\n- [ ] P-4 scan screen\n")


def _git_repo(project: Path) -> None:
    for args in (["init", "-q"], ["config", "user.email", "law@example.com"], ["config", "user.name", "LAW"],
                 ["add", "-A"], ["commit", "-q", "-m", "start"]):
        subprocess.run(["git", *args], cwd=project, check=True, capture_output=True)


def _ctx(payload: dict[str, Any]) -> Any:
    async def progress(_: str) -> None:
        return None

    return SimpleNamespace(job=SimpleNamespace(payload=payload, id="j1", parent="root"), progress=progress,
                           cancel_event=asyncio.Event())


def _rt(tmp_path: Path) -> Any:
    paths = LawPaths(repo=REPO, home=tmp_path / "LAW", user_home=tmp_path)
    rt = SimpleNamespace(paths=paths, reg=SimpleNamespace(ports=SimpleNamespace(searxng=8888, llm_internal=1)))
    rt.roles = SimpleNamespace(get=lambda name: SimpleNamespace(model_role="coder"))
    rt.model_id = lambda role: "m"
    return rt


def _payload(project: Path) -> dict[str, Any]:
    return {"prompt": "build pantry", "dir": str(project), "role": "coder", "milestone": True, "version": 1,
            "project": "pantry", "spec_ref": "project.dev",
            "spec_args": {"name": "Pantry", "out": "docs/proposal", "version": 1, "key": "P"}}


def _tick(plan: Path, ticket: str) -> None:
    plan.write_text(plan.read_text().replace(f"- [ ] {ticket} ", f"- [x] {ticket} "))


def test_next_ticket_is_the_first_top_level_unticked_one(tmp_path: Path) -> None:
    (tmp_path / ".law").mkdir()
    (tmp_path / ".law" / "PLAN.md").write_text(PLAN)
    assert next_ticket(tmp_path, 1) == ("M1 API", "P-2 products")
    assert next_ticket(tmp_path, 2) is None


async def test_each_ticket_gets_a_fresh_session_and_the_stage_ends_with_its_milestone(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN)
    (project / ".law" / "check.sh").write_text("exit 0\n")
    prompts: list[list[str]] = []
    checks = 0

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        nonlocal checks
        if cmd[0] == "opencode":
            prompts.append(cmd)
            ticket = cmd[-1].rsplit("This session: ticket ", 1)[1].split(" ", 1)[0]
            _tick(plan, ticket)
            return '{"type": "text", "sessionID": "ses_' + ticket + '", "part": {"type": "text", "text": "done"}}'
        if cmd == ["bash", ".law/check.sh"]:
            checks += 1
            return "BUILD SUCCESS"
        return ""  # git status: everything committed

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    done = await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert done.result["dir"] == str(project)
    assert [p[-1].split("This session: ticket ", 1)[1].split(" (", 1)[0] for p in prompts] == [
        "P-2 products", "P-3 batches"]
    assert all("--session" not in p for p in prompts)  # fresh each time: the finished session is not resumed
    assert checks == 2 and "- [ ] P-4" in plan.read_text()  # M2 is the next stage's
    assert not (project / ".law" / "session.json").exists()


async def test_a_failing_gate_goes_to_the_next_session_first(tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("mvn verify\n")
    _git_repo(project)  # LAW commits a ticket the agent left unticked
    prompts: list[str] = []
    gate = iter([Fatal("bash exited 1: [ERROR] ProductControllerTest.rejectsBlank FAILED"), "BUILD SUCCESS"])

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] == "opencode":
            prompts.append(cmd[-1])
            _tick(plan, "P-2")
            return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})
        if cmd[0] == "bash":
            result = next(gate)
            if isinstance(result, Exception):
                raise result
            return result
        return ""

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert len(prompts) == 2  # the ticket, then the fix of what LAW's gate found
    assert "LAW checked the last ticket" in prompts[1] and "rejectsBlank FAILED" in prompts[1]
    assert "This session: ticket P-4 scan screen" in prompts[1]  # the fix comes first, then the next ticket


@pytest.mark.parametrize("script,status,expected", [
    (False, "", ".law/check.sh does not exist"),
    (True, " M api/src/Main.java\n M .law/PROMPT.md\n?? ui/src/Dialog.tsx\n", "api/src/Main.java, ui/src/Dialog.tsx"),
    (True, " M .law/PROGRESS.md\n", ""),
])
async def test_the_gate_wants_the_script_and_nothing_left_uncommitted(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: bool, status: str, expected: str) -> None:
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text("## Build version 1\n### M1 API\n- [ ] P-1 skeleton\n")
    if script:
        (project / ".law" / "check.sh").write_text("exit 0\n")
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] == "opencode":
            prompts.append(cmd[-1])
            _tick(plan, "P-1")
            return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})
        return status if cmd[0] == "git" else "ok"

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    if expected:
        assert len(prompts) >= 2 and expected in prompts[1] and "Every ticket is ticked" in prompts[1]
    else:
        assert len(prompts) == 1


async def test_sessions_that_change_nothing_end_the_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    (project / ".law" / "PLAN.md").write_text(PLAN)
    (project / ".law" / "check.sh").write_text("exit 0\n")
    sessions = 0

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        nonlocal sessions
        sessions += cmd[0] == "opencode"
        return json.dumps({"type": "text", "part": {"type": "text", "text": "nothing"}}) if cmd[0] == "opencode" else ""

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    done = await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert sessions == tasks.IDLE_SESSIONS
    assert "_again" not in done.result  # a stuck stage does not ask for more stages


async def test_a_new_build_writes_the_plan_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    (project / ".law" / "check.sh").write_text("exit 0\n")
    plan = project / ".law" / "PLAN.md"
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] == "opencode":
            prompts.append(cmd[-1])
            if len(prompts) == 1:
                plan.write_text("## Build version 1\n### M1 API\n- [x] P-1 skeleton\n- [ ] P-2 products\n")
            else:
                _tick(plan, "P-2")
            return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})
        return ""

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert "has no build section" in prompts[0] and "ticket P-2 products (milestone M1 API)" in prompts[1]
    assert len(prompts) == 2


def test_the_board_reads_split_ticket_ids() -> None:
    from law import board

    items = board.plan_tickets("### M5 UI\n- [x] P-22.1 select batches\n- [ ] P-22.2 delete selected\n")
    assert [(t["id"], t["done"]) for t in items] == [("P-22.1", True), ("P-22.2", False)]


def test_missing_gate_tooling_becomes_its_own_ticket() -> None:
    """Seen 2026-10-26: a frontend ticket's session spent a 7.6K-token reply weighing whether to add Spotless,
    Checkstyle and JaCoCo (missing from the project) inside that ticket."""
    from law.handlers.project import DEV_SPEC

    assert "do not add it inside the current ticket" in DEV_SPEC and "Add the missing gate tooling" in DEV_SPEC


async def test_a_stage_keeps_within_one_job_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-10-26: a milestone stage ran past the worker's 6 h job limit and used up a retry."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks
    from law.queue.worker import JOB_TIMEOUT_S

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    (project / ".law" / "PLAN.md").write_text(PLAN)
    (project / ".law" / "check.sh").write_text("exit 0\n")
    timeouts: list[float] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] == "opencode":
            timeouts.append(kw["timeout_s"])
            raise TimeoutError  # the session runs out of the stage's time
        return ""

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    done = await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert done.result["dir"] == str(project)  # the stage ends cleanly; the next one continues the ticket
    assert done.result["_again"] is True  # tickets are open: the worker adds a stage if the pipeline has none left
    assert len(timeouts) == 1 and timeouts[0] <= JOB_TIMEOUT_S - tasks.CHECK_TIMEOUT_S
    assert not (project / ".law" / "session.json").exists()

    monkeypatch.setattr(tasks, "STAGE_BUDGET_S", 0)  # budget used: no new ticket starts
    timeouts.clear()
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert timeouts == []


async def test_law_ends_a_session_once_its_ticket_is_ticked(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-10-27: OpenCode continued P-22.4's session into P-22.5, so LAW never checked P-22.4. Seen again
    2026-11-26: DBTC-12's writer ticked its own line and, its work not yet committed, carried on into DBTC-13; LAW
    commits a ticket, so the tick alone ends the session."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks
    from law.handlers.base import Steered

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    dirty = ["ui/src/a.ts"]
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: list(dirty))
    actions: list[str | None] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] != "opencode":
            return ""
        steer = kw["steer"]
        actions.append(steer("✏️ writing ui/src/a.ts"))  # not ticked yet: keep going
        _tick(plan, "P-2")
        message = steer("✏️ editing .law/PLAN.md")  # ticked, work still uncommitted: LAW ends it and commits
        actions.append(message)
        raise Steered('{"type": "text", "part": {"type": "text", "text": "P-2 done"}}', message or "")

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    done = await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert actions == [None, tasks.TICKET_DONE] and dirty == ["ui/src/a.ts"]
    assert done.result["answer"] == "P-2 done"


async def test_a_nudged_session_keeps_one_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-10-27: each resume after a nudge got the full session time again, so a stage overran its budget."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks
    from law.handlers.base import Stalled

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    clock = [1000.0]
    monkeypatch.setattr(tasks.time, "monotonic", lambda: clock[0])
    timeouts: list[float] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] != "opencode":
            return ""
        timeouts.append(kw["timeout_s"])
        clock[0] += 1800  # each run takes 30 min
        if len(timeouts) == 1:
            raise Stalled('{"type": "text", "sessionID": "ses_1", "part": {"type": "text", "text": "x"}}', 1500)
        _tick(plan, "P-2")
        return '{"type": "text", "part": {"type": "text", "text": "done"}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert len(timeouts) == 2 and timeouts[1] == timeouts[0] - 1800  # the resume gets what is left, not a fresh cap


def test_the_rules_ask_for_simple_code_and_small_files() -> None:
    """Owner, 2026-10-27: optimized, simple code, no simple task written in a complex way. Pantry's inventory screen
    had grown to a 624-line component and a 1,008-line test file that every ticket had to re-read."""
    from law.handlers.project import DEV_SPEC
    from law.handlers.tasks import CODE_RUBRIC
    from law.roles import load

    coder = load(REPO / "settings" / "roles.yaml").get("coder").prompt
    assert "simplest code" in coder and "400 lines" in coder
    assert "Split <file>" in DEV_SPEC and "over-engineering" in CODE_RUBRIC and "400 lines" in CODE_RUBRIC


def _git_init(project: Path) -> None:
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "add", "-A"], cwd=project, check=True)


async def test_a_ticket_session_gets_the_project_map_and_works_targeted(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Owner, 2026-10-27: work like one Jira story; scan for what exists, read only what the ticket touches."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    (project / "ui").mkdir()
    (project / "ui" / "App.tsx").write_text("a\nb\nc\n")
    (project / "ui" / "package-lock.json").write_text("{}\n")
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    _git_init(project)
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] == "opencode":
            prompts.append(cmd[-1])
            _tick(plan, "P-2")
            return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})
        return ""

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert "Scan, don't read" in prompts[0] and "    3 ui/App.tsx" in prompts[0]
    assert "package-lock.json" not in prompts[0] and ".law/PLAN.md" not in prompts[0].split("Project map")[1].split("LAW's copy")[0]


def test_a_slightly_indented_milestone_is_still_read(tmp_path: Path) -> None:
    """Seen 2026-10-27: an agent indented a new milestone and its tickets by one space; LAW skipped them all."""
    from law import board

    (tmp_path / ".law").mkdir()
    plan = ("## Build version 1\n### M6 E2E\n- [x] P-25 perf\n\n ### M7 UX\n - [ ] P-27 layout fix\n"
            "      Acceptance: no overflow.\n   - [ ] detail of P-27\n - [ ] P-28 no barcode\n")
    (tmp_path / ".law" / "PLAN.md").write_text(plan)
    assert next_ticket(tmp_path, 1) == ("M7 UX", "P-27 layout fix")
    items = board.plan_tickets(plan.split("## Build version 1", 1)[1])
    assert [(t["id"], t["milestone"]) for t in items] == [("P-25", "M6 E2E"), ("P-27", "M7 UX"), ("P-28", "M7 UX")]


def test_a_file_changed_by_a_shell_command_counts_as_work(tmp_path: Path) -> None:
    """Seen 2026-10-28: 25 min of real edits through python scripts were struck as a stall."""
    import os
    import time

    from law.handlers.tasks import changed_since

    (tmp_path / "spec.md").write_text("a\n")
    _git_init(tmp_path)
    (tmp_path / "spec.md").write_text("b\n")  # modified, as a script would
    now = time.time()
    os.utime(tmp_path / "spec.md", (now, now))
    assert changed_since(tmp_path, now - 60)
    assert not changed_since(tmp_path, now + 60)


async def test_reading_the_same_file_again_and_again_is_nudged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-10-28: P-33 opened the same five files three times in an hour without writing anything."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks
    from law.handlers.base import Steered

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: [])
    seen: list[str | None] = []
    calls = 0

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        nonlocal calls
        if cmd[0] != "opencode":
            return ""
        calls += 1
        steer = kw["steer"]
        if calls == 1:
            reads = ["📖 reading ~/pantry/.law/PLAN.md"] * 4 + [  # the plan is reread by design
                     "📖 reading ~/pantry/api/Batch.java", "📖 reading ~/pantry/api/Batch.java",
                     "✏️ editing ~/pantry/api/Batch.java",  # an edit resets that file's count
                     "📖 reading ~/pantry/api/Batch.java", "📖 reading ~/pantry/api/Batch.java",
                     "📖 reading ~/pantry/api/Batch.java"]
            for r in reads:
                message = steer(r)
                seen.append(message)
                if message:
                    raise Steered('{"type": "text", "sessionID": "ses_9", "part": {"type": "text", "text": "x"}}',
                                  message)
        _tick(plan, "P-2")
        return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert seen[:9] == [None] * 9
    assert seen[9] is not None and "Batch.java 3 times" in seen[9]


async def test_a_ticket_stalled_twice_is_told_to_split(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-10-28: P-22 and P-33 planned the whole ticket for hours; splitting P-22 by hand unblocked it."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks
    from law.handlers.base import Stalled

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: [])
    monkeypatch.setattr(tasks, "changed_since", lambda folder, since, **kw: False)
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] != "opencode":
            return ""
        prompts.append(cmd[-1])
        if len(prompts) <= 2:
            raise Stalled('{"type": "text", "sessionID": "ses_s", "part": {"type": "text", "text": "x"}}', 1500)
        _tick(plan, "P-2")
        return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert "build or tests" in prompts[1] and "too big to start" in prompts[2]


def test_split_tickets_count_at_any_indent(tmp_path: Path) -> None:
    """Seen 2026-10-28: the agent split P-37 and indented P-37.2 to P-37.5 by two spaces; they read as details."""
    (tmp_path / ".law").mkdir()
    plan = tmp_path / ".law" / "PLAN.md"
    plan.write_text("## Build version 1\n### M7 Lookup\n - [x] P-37.1 interface\n  - [ ] P-37.2 sister databases\n"
                    "    - [ ] wire the chain\n- [ ] P-34 usage UI\n")
    assert next_ticket(tmp_path, 1) == ("M7 Lookup", "P-37.2 sister databases")
    _tick(plan, "P-37.2")
    assert next_ticket(tmp_path, 1) == ("M7 Lookup", "P-34 usage UI")


async def test_editing_the_plan_does_not_reset_a_ticket_sessions_stall_count(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-10-28: after a stall nudge a P-37.1 session rewrote its to-do list in PLAN.md and read on, an hour
    without code; the plan edit counted as progress, so the split nudge never came."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks
    from law.handlers.base import Stalled

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: [])
    monkeypatch.setattr(tasks, "changed_since", lambda folder, since, **kw: False)
    plan_edit = json.dumps({"type": "tool_use", "sessionID": "ses_s", "part": {
        "type": "tool", "tool": "edit", "state": {"status": "completed", "input": {"filePath": str(plan)}}}})
    prompts: list[str] = []
    seen: list[Any] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] != "opencode":
            return ""
        prompts.append(cmd[-1])
        seen.append(kw["is_work"])
        if len(prompts) <= 2:
            raise Stalled(plan_edit, 1500)
        _tick(plan, "P-2")
        return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert "too big to start" in prompts[2]
    assert not seen[0](plan_edit)  # nor does it hold off the stall guard
    code_edit = plan_edit.replace(str(plan), str(project / "api" / "Lookup.java"))
    assert seen[0](code_edit)


def test_changed_since_can_skip_law_files(tmp_path: Path) -> None:
    import subprocess
    import time

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".law").mkdir()
    before = time.time() - 1
    (tmp_path / ".law" / "PLAN.md").write_text("plan\n")
    assert tasks_changed_since(tmp_path, before) and not tasks_changed_since(tmp_path, before, code_only=True)
    (tmp_path / "Lookup.java").write_text("class Lookup {}\n")
    assert tasks_changed_since(tmp_path, before, code_only=True)


def tasks_changed_since(project: Path, since: float, **kw: Any) -> bool:
    from law.handlers.tasks import changed_since

    return changed_since(project, since, **kw)


def test_a_split_ticket_gives_way_to_its_sub_tickets(tmp_path: Path) -> None:
    """Seen 2026-10-28: P-34 was split into P-34.1 to P-34.6 below its own unticked line."""
    (tmp_path / ".law").mkdir()
    plan = tmp_path / ".law" / "PLAN.md"
    plan.write_text("## Build version 1\n### M7 Usage\n - [ ] P-34 usage UI\n   details\n  - [ ] P-34.1 stock rows\n"
                    "  - [ ] P-34.2 history\n- [ ] P-35 next\n")
    assert next_ticket(tmp_path, 1) == ("M7 Usage", "P-34.1 stock rows")
    _tick(plan, "P-34.1")
    _tick(plan, "P-34.2")
    assert next_ticket(tmp_path, 1) == ("M7 Usage", "P-34 usage UI")  # ticked once its parts are


def test_probe_files_are_recognised() -> None:
    from law.handlers.tasks import PROBE_FILE

    for seen in ["~/p/ui/src/views/scratch-dump.test.tsx", "~/p/ui/src/views/probe-p345.test.tsx",
                 "~/p/ui/src/scratch.probe.test.tsx", "~/p/api/src/test/java/x/ScratchDebugTests.java",
                 "~/p/api/src/test/java/x/ScratchLowerByteaProbe.java", "~/p/e2e/debug.spec.ts"]:
        assert PROBE_FILE.search(seen), seen
    for real in ["~/p/ui/src/views/UseSome.test.tsx", "~/p/ui/src/lib/debugLog.ts", "~/p/api/src/x/DumpService.java",
                 "~/p/ui/src/views/InventoryView.tsx"]:
        assert not PROBE_FILE.search(real), real


async def test_a_second_probe_file_gets_a_time_box_without_a_strike(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-10-26 to -28: the stuck episodes all wrote probe files (five in P-22, two in P-34.5)."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks
    from law.handlers.base import Steered

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: [])
    seen: list[str | None] = []
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] != "opencode":
            return ""
        prompts.append(cmd[-1])
        if len(prompts) == 1:
            for line in ["✏️ writing ~/pantry/ui/src/probe-a.test.tsx", "✏️ writing ~/pantry/ui/src/probe-a.test.tsx"]:
                message = kw["steer"](line)
                seen.append(message)
                if message:
                    raise Steered('{"type": "text", "sessionID": "ses_p", "part": {"type": "text", "text": "x"}}',
                                  message)
        _tick(plan, "P-2")
        return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert seen[0] is None and seen[1] == tasks.PROBE_NUDGE
    assert prompts[1] == tasks.PROBE_NUDGE  # sent into the same session


async def test_a_writer_getting_around_websites_is_sent_back_to_its_sources_without_a_strike(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-24: DBCT-4 decrypted a site's API and crawled web archives for 70 min; sources/ had the Act."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks
    from law.handlers.base import Steered

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: [])
    seen: list[str | None] = []
    prompts: list[str] = []
    digging = ['▶ running node -e \' ; const crypto = require("crypto");',
               '▶ running curl -sS "https://example.org/plain-page"',
               '▶ running curl -sS "https://web.archive.org/cdx/search/cdx?url=pidm.com.my*"',
               '▶ running grep -o "<loc>[^<]*</loc>" bnm-sitemap.xml']

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] != "opencode":
            return ""
        prompts.append(cmd[-1])
        if len(prompts) == 1:
            for line in digging:
                message = kw["steer"](line)
                seen.append(message)
                if message:
                    raise Steered('{"type": "text", "sessionID": "ses_w", "part": {"type": "text", "text": "x"}}',
                                  message)
        _tick(plan, "P-2")
        return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx({**_payload(project), "role": "writer"}))
    assert seen == [None, None, None, tasks.WEB_DIG_NUDGE]  # a plain fetch does not count
    assert prompts[1] == tasks.WEB_DIG_NUDGE  # sent into the same session


@pytest.mark.parametrize(("title", "nudged"), [("products", True), ("Research products", False)])
async def test_a_writer_paging_through_sources_is_told_to_write_from_its_notes(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str, nudged: bool) -> None:
    """Seen 2026-11-24: DBCT-9 re-read the framework for 25 min; its facts were in RESEARCH.md. Research may read."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks
    from law.handlers.base import Steered

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", "").replace("P-2 products", f"P-2 {title}"))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: [])
    seen: list[str | None] = []
    prompts: list[str] = []
    reading = ([f"▶ running sed -n '{n}00,{n + 1}00p' sources/framework.txt" for n in range(10)]  # paging on
               + ["✏️ writing chapters/01.md"]
               + ["📖 reading ~/x/sources/faq.txt"] * tasks.SOURCE_READ_LIMIT)

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] != "opencode":
            return ""
        prompts.append(cmd[-1])
        if len(prompts) == 1:
            for line in reading:
                message = kw["steer"](line)
                seen.append(message)
                if message:
                    raise Steered('{"type": "text", "sessionID": "ses_s", "part": {"type": "text", "text": "x"}}',
                                  message)
        plan.write_text(plan.read_text().replace("- [ ] P-2 ", "- [x] P-2 "))
        return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx({**_payload(project), "role": "writer"}))
    fired = [m for m in seen if m]
    if nudged:  # the save reset the count: it fires on the 15th read after it
        assert len(seen) == len(reading) and fired == [tasks.SOURCE_READ_NUDGE.format(reads=15)]
        assert prompts[1] == fired[0]
    else:
        assert fired == [] and len(prompts) == 1


def test_shell_file_writes_are_recognised() -> None:
    """Seen 2026-10-29: two sessions appended to .law notes with `cat >> file <<'EOF'`."""
    from law.handlers.tasks import SHELL_WRITE

    for seen in ["▶ running cat >> ~/SourceCode/pantry/.law/PROGRESS.md <<'EOF'", "▶ running cat >> .law/RESEARCH.md <<'EOF'",
                 "▶ running cat > ui/src/x.ts <<EOF", "▶ running sed -i '' 's/a/b/' api/pom.xml",
                 "▶ running tee -a notes.md <<'EOF'", "▶ running perl -0pi -e 's/a/b/' .law/PLAN.md"]:
        assert SHELL_WRITE.search(seen), seen
    for fine in ["▶ running git commit -F- <<'EOF'", "▶ running cat .law/check.sh", "▶ running mvn -q verify > /dev/null",
                 "▶ running npm test 2>&1 | tail -5", "▶ running sed -n '30p' ui/src/views/UseSome.test.tsx"]:
        assert not SHELL_WRITE.search(fine), fine


async def test_a_stalled_session_with_passing_uncommitted_work_is_told_to_commit(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-10-29: P-34.6's test and gate passed, then 35 min of rereading the plan without a commit."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks
    from law.handlers.base import Stalled

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    left = ["e2e/useSome.spec.ts"]
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: list(left))
    monkeypatch.setattr(tasks, "changed_since", lambda folder, since, **kw: False)
    prompts: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] == "git":
            return "".join(f"?? {f}\n" for f in left)
        if cmd[0] != "opencode":
            return ""  # the gate passes
        prompts.append(cmd[-1])
        if len(prompts) == 1:
            raise Stalled('{"type": "text", "sessionID": "ses_c", "part": {"type": "text", "text": "x"}}', 1500)
        left.clear()
        _tick(plan, "P-2")
        return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert "check.sh: it passes" in prompts[1] and "e2e/useSome.spec.ts" in prompts[1]


def test_a_parent_is_ticked_once_all_its_sub_tickets_are(tmp_path: Path) -> None:
    """Seen 2026-10-29: P-34's own line stayed open after P-34.1-.6 were committed and cost a session."""
    from law.handlers.tasks import tick_split_parents

    (tmp_path / ".law").mkdir()
    plan = tmp_path / ".law" / "PLAN.md"
    plan.write_text("## Build version 1\n### M7\n - [ ] P-34 usage UI\n   details\n  - [x] P-34.1 rows\n"
                    "  - [x] P-34.2 history\n - [ ] P-37 lookup\n  - [x] P-37.1 chain\n  - [ ] P-37.2 more\n"
                    "- [ ] P-27 layout\n")
    assert tick_split_parents(tmp_path) == ["P-34"]
    text = plan.read_text()
    assert " - [x] P-34 usage UI\n   details\n" in text and " - [ ] P-37 lookup" in text and "- [ ] P-27 layout" in text
    assert next_ticket(tmp_path, 1) == ("M7", "P-37.2 more")
    assert tick_split_parents(tmp_path) == []


async def test_a_locked_opencode_database_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-10-29: stage 13 started one second after stage 12's agent exited; OpenCode quit with "database is
    locked" and the whole pipeline failed on a transient error."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: [])
    monkeypatch.setattr(tasks, "DB_LOCKED_WAITS_S", (0, 0, 0))
    runs = 0

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        nonlocal runs
        if cmd[0] != "opencode":
            return ""
        runs += 1
        if runs == 1:
            raise Fatal("opencode exited 1: Error: Unexpected error\n\ndatabase is locked")
        _tick(plan, "P-2")
        return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert runs == 2


async def test_a_session_too_big_for_memory_starts_afresh_twice_then_fails(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-24: oMLX's prefill guard refused a 35K-token editor session and the whole project failed."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: [])
    cmds: list[list[str]] = []
    refusals = 1

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] != "opencode":
            return ""
        cmds.append(cmd)
        if len(cmds) <= refusals:
            raise Fatal('opencode exited 1: {"error":{"code":"prefill_memory_exceeded"}}')
        _tick(plan, "P-2")
        return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert len(cmds) == 2 and "--session" not in cmds[1] and cmds[1][-1] == cmds[0][-1]  # the task, afresh

    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    cmds.clear()
    refusals = 3
    with pytest.raises(Fatal, match="prefill_memory_exceeded"):
        await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert len(cmds) == 3


async def test_other_agent_failures_still_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    (project / ".law" / "PLAN.md").write_text(PLAN)
    (project / ".law" / "check.sh").write_text("exit 0\n")

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] == "opencode":
            raise Fatal("opencode exited 1: Error: model not found")
        return ""

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    with pytest.raises(Fatal, match="model not found"):
        await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))


async def test_splitting_the_ticket_keeps_the_session_for_its_first_part(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-10-29: the agent split P-29 in its plan; LAW took the changed next ticket for "done" and ended a
    session that had just read 25 minutes for that work."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: [])
    checks: list[bool] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] != "opencode":
            return ""
        if not checks:
            done = kw["steer"]
            plan.write_text(plan.read_text().replace("- [ ] P-2 products\n", "- [ ] P-2.1 entity\n- [ ] P-2.2 api\n"))
            checks.append(done("📖 reading ~/pantry/api/A.java") is None)  # split: the session goes on
            _tick(plan, "P-2.1")
            checks.append(done("✏️ editing ~/pantry/api/A.java") == tasks.TICKET_DONE)  # first part done: it ends
        else:
            _tick(plan, "P-2.2")
        return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert checks == [True, True]


def test_is_split_of() -> None:
    from law.handlers.tasks import is_split_of

    assert is_split_of("P-29.1 keep the URL", "P-29 Product images")
    assert not is_split_of("P-30 cards", "P-29 Product images") and not is_split_of("P-290 x", "P-29 y")
    assert not is_split_of("tidy the README", "P-29 Product images")


def test_law_finishes_a_ticket_the_agent_left_open(tmp_path: Path) -> None:
    """2026-11-24: agents spent over half their turns on PLAN.md, PROGRESS.md and git; LAW does it now."""
    from law.handlers.tasks import finish_ticket, head

    project = tmp_path / "book"
    (project / ".law").mkdir(parents=True)
    (project / ".law" / "PLAN.md").write_text(
        "## Build version 1\n### M1\n- [ ] DB-1 Research licensing (acceptance: facts recorded) [est 40m]\n")
    (project / ".law" / "PROGRESS.md").write_text("# Progress\n\nNewest first.\n\n## 2026-11-23 env\n\nTools ok.\n")
    _git_repo(project)
    before = head(project)
    ticket = "DB-1 Research licensing (acceptance: facts recorded) [est 40m]"
    assert "changed nothing" in finish_ticket(project, ticket, "nothing", before)
    (project / "chapters").mkdir()
    (project / "chapters" / "01.md").write_text("# One\n")
    assert finish_ticket(project, ticket, "Recorded 12 facts from the framework.", before) == ""
    assert "- [x] DB-1" in (project / ".law" / "PLAN.md").read_text()
    progress = (project / ".law" / "PROGRESS.md").read_text()
    assert progress.index("DB-1 Research licensing") < progress.index("2026-11-23 env")
    assert "Recorded 12 facts" in progress and "[est" not in progress.split("\n## ")[1].splitlines()[0]
    log = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=project, capture_output=True, text=True).stdout
    assert log.strip() == "DB-1 Research licensing"
    assert subprocess.run(["git", "status", "--porcelain"], cwd=project, capture_output=True,
                          text=True).stdout == ""


def test_law_refuses_to_commit_a_dependency_dump(tmp_path: Path) -> None:
    from law.handlers import tasks

    project = tmp_path / "app"
    (project / ".law").mkdir(parents=True)
    (project / ".law" / "PLAN.md").write_text("## Build version 1\n### M1\n- [ ] A-1 Setup\n")
    _git_repo(project)
    before = tasks.head(project)
    (project / "node_modules").mkdir()
    for n in range(tasks.AUTO_COMMIT_MAX_FILES + 1):
        (project / "node_modules" / f"f{n}.js").write_text("x")
    problem = tasks.finish_ticket(project, "A-1 Setup", "done", before)
    assert "did not commit A-1" in problem and ".gitignore" in problem
    assert "- [ ] A-1" in (project / ".law" / "PLAN.md").read_text()


def test_a_failed_agent_reports_the_error_a_person_can_read() -> None:
    from law.handlers.base import readable_error

    out = ('{"type":"error","sessionID":"ses_1","error":{"name":"APIError","data":{"message":"oMLX prefill memory '
           'guard rejected this prompt: Prefill would require ~46.56 GB peak","statusCode":400,"responseBody":'
           '"{\\"error\\":{\\"message\\":\\"same again\\",\\"code\\":\\"prefill_memory_exceeded\\"}}"}}}')
    text = readable_error(out)
    assert text.startswith("oMLX prefill memory guard rejected this prompt") and len(text) < 200
    assert text.endswith("[prefill_memory_exceeded]")  # LAW still sees the code (tasks.TOO_BIG)
    assert readable_error("plain failure output") == "plain failure output"


async def test_an_agent_running_the_same_command_again_and_again_is_told_to_move_on(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-25: the editor ran one rg 94 times in 12 minutes."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks
    from law.handlers.base import Steered

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: [])
    seen: list[str | None] = []
    prompts: list[str] = []
    same = '▶ running rg -n "principal plus" chapters/01.md'
    actions = [same, same, "✏️ editing notes.md", *[same] * 6]

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] != "opencode":
            return ""
        prompts.append(cmd[-1])
        if len(prompts) == 1:
            for line in actions:
                message = kw["steer"](line)
                seen.append(message)
                if message:
                    raise Steered('{"type": "text", "sessionID": "ses_r", "part": {"type": "text", "text": "x"}}',
                                  message)
        _tick(plan, "P-2")
        return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx({**_payload(project), "role": "writer"}))
    assert seen[:8] == [None] * 8 and seen[8] and seen[8].startswith(tasks.REPEAT_HEAD)  # a save in between resets
    assert "principal plus" in prompts[1]  # the nudge goes into the same session


def test_law_still_finishes_a_ticket_the_agent_ticked_itself(tmp_path: Path) -> None:
    from law.handlers import tasks

    project = tmp_path / "book"
    (project / ".law").mkdir(parents=True)
    (project / ".law" / "PLAN.md").write_text("## Build version 1\n### M1\n- [ ] B-12 7.2 prose\n- [ ] B-13 next\n")
    _git_repo(project)
    assert tasks.ticket_open(project, "B-12")
    plan = project / ".law" / "PLAN.md"
    plan.write_text(plan.read_text().replace("- [ ] B-12", "- [x] B-12"))  # the agent ticks its own line
    assert tasks.ticket_open(project, "B-12")  # the last commit still has it open: LAW commits and records it
    subprocess.run(["git", "commit", "-qam", "B-12"], cwd=project, check=True)
    assert not tasks.ticket_open(project, "B-12") and tasks.ticket_open(project, "B-13")
    assert not tasks.ticket_open(project, "B-1")  # B-1 is not B-12


async def test_a_momentarily_full_model_server_is_waited_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-26: a Telegram request and the writer hit the 27B together, oMLX aborted both ("process memory
    limit exceeded") and the build stopped until the owner pressed Retry. LAW waits and goes on instead."""
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "pantry"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    (project / ".law" / "check.sh").write_text("exit 0\n")
    monkeypatch.setattr(tasks, "uncommitted", lambda folder: [])
    waits: list[float] = []

    async def no_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(tasks.asyncio, "sleep", no_sleep)
    cmds: list[list[str]] = []
    busy = 1
    busy_error = ('opencode exited 1: {"error":{"message":"Request aborted: process memory limit exceeded '
                  '(usage 46.7 GB, abort threshold (hard watermark) 46.6 GB)"}}')

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] != "opencode":
            return ""
        cmds.append(cmd)
        if len(cmds) <= busy:
            raise Fatal(busy_error)
        _tick(plan, "P-2")
        return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert len(cmds) == 2 and waits[:1] == [tasks.MEMORY_BUSY_WAITS_S[0]]

    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    cmds.clear()
    busy = 9  # full again and again while chat keeps arriving (2026-12-02): LAW keeps waiting and the stage finishes
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert len(cmds) == 10

    plan.write_text(PLAN.replace("- [ ] P-3 batches\n", ""))
    cmds.clear()
    busy = 99  # still full after about an hour of waits: the stage fails as before, for the owner's Retry
    with pytest.raises(Fatal, match="process memory limit exceeded"):
        await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert len(cmds) == len(tasks.MEMORY_BUSY_WAITS_S) + 1


def test_a_ticket_id_never_matches_its_split_parts(tmp_path: Path) -> None:
    """Seen 2026-11-26: DBTC-22 was split into DBTC-22.1 (code) and DBTC-22.2 (text); `\\b` let "DBTC-22" match
    DBTC-22.1, so LAW ticked the code part done with no code written."""
    from law import lead
    from law.handlers import tasks

    project = tmp_path / "book"
    (project / ".law").mkdir(parents=True)
    plan = project / ".law" / "PLAN.md"
    plan.write_text("- [ ] B-22.1 batch code\n- [ ] B-22.2 chapter text\n- [ ] B-220 other\n")
    _git_repo(project)
    assert not tasks.ticket_open(project, "B-22") and not tasks.tick(project, "B-22")
    assert plan.read_text().count("- [ ]") == 3
    assert tasks.tick(project, "B-22.1") and "- [x] B-22.1" in plan.read_text()
    assert not lead.ticket_done(project, "B-22 batch job") and lead.ticket_done(project, "B-22.1 batch code")


@pytest.mark.parametrize(("ticket", "want"), [
    ("DBTC-8 Go ledger service (acceptance: compilable Go service with its file structure, tests pass)", "coder"),
    ("DBTC-16 Java Spring Boot client (acceptance: compilable Spring Boot client with tests passing)", "coder"),
    ("DBTC-22.1 Java end-of-day batch job, the code (acceptance: test-first EodBatchTest, mvn test)", "coder"),
    ("DBTC-29 Add the missing gate tooling (acceptance: Spotless and Checkstyle on code/ledger-client)", "coder"),
    ("DBTC-22.2 7.3 The close in Java, chapter subsection (acceptance: walks code/eod-batch)", "writer"),
    ("DBTC-12 7.2 prose, balances holds idempotency (acceptance: claims footnoted)", "writer"),
    ("DBTC-11 7.2 research (acceptance: .law/RESEARCH.md records every fact)", "writer"),
    ("DBTC-14 hold-sequence diagram (acceptance: diagrams/hold-sequence.mmd)", "writer"),
    ("DBTC-26 Cross-check diagrams (acceptance: every figure fits A4)", "writer"),
])
def test_a_books_code_tickets_go_to_the_coder(ticket: str, want: str) -> None:
    """Seen 2026-11-26: as the writer, a book's code tickets took ~3 h each and one wrote no code in 2.5 h."""
    from law.handlers.tasks import ticket_role

    assert ticket_role("writer", ticket) == want
    assert ticket_role("coder", ticket) == "coder" and ticket_role("writer", None) == "writer"


def test_a_plan_can_name_any_tickets_role() -> None:
    from law.handlers.tasks import ticket_role

    known = frozenset({"coder", "writer", "designer", "analyst"})
    assert ticket_role("coder", "LC-9 User guide (acceptance: guide in docs/) [role writer] [est 1h]", known) == "writer"
    assert ticket_role("writer", "DB-3 Cover and figures [role designer]", known) == "designer"
    assert ticket_role("coder", "LC-2 Login page [role astronaut]", known) == "coder"  # unknown: the stage's role
    assert ticket_role("writer", "DB-8 Go ledger service (acceptance: compilable Go service)", known) == "coder"


async def test_an_empty_or_refused_search_fails_once_with_a_reason(tmp_path: Path,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen 2026-11-26: an agent's `law search` with no words failed three times (400) and Tony offered a Retry."""
    import httpx

    from law.handlers import tasks
    from law.queue.worker import Fatal

    handler = tasks.make_handlers(_rt(tmp_path))["search"]
    with pytest.raises(Fatal, match="nothing to search for"):
        await handler(_ctx({"query": "   "}))

    async def refused(rt: Any, query: str, limit: int) -> list[dict[str, Any]]:
        request = httpx.Request("GET", "http://127.0.0.1:8888/search")
        raise httpx.HTTPStatusError("400", request=request, response=httpx.Response(400, request=request))

    monkeypatch.setattr(tasks, "searx", refused)
    with pytest.raises(Fatal, match="refused this query"):
        await handler(_ctx({"query": "postgres"}))


def test_law_commands_inside_an_agent_session_are_the_agents_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from law import cli, client

    sent: list[str] = []

    def fake_submit(base: str, kind: str, payload: dict[str, Any], *, source: str = "cli", **kw: Any) -> dict[str, Any]:
        sent.append(source)
        raise ValueError("stop here")

    monkeypatch.setattr(client, "submit", fake_submit)
    monkeypatch.setenv("LAW_AGENT", "writer")
    CliRunner().invoke(cli.app, ["search", "postgres"])
    monkeypatch.delenv("LAW_AGENT")
    CliRunner().invoke(cli.app, ["search", "postgres"])
    empty = CliRunner().invoke(cli.app, ["search", " "])
    assert sent == ["agent", "cli"] and empty.exit_code != 0


def test_a_writing_session_gets_a_map_of_its_chapters(tmp_path: Path) -> None:
    """Seen 2026-11-26/27: writers paged through a 2,600-line chapter for 1-2 hours to find their place."""
    from law.handlers.tasks import chapter_map

    (tmp_path / "chapters").mkdir()
    (tmp_path / "chapters" / "07-ledger.md").write_text(
        "# 7. Ledger\n\nIntro.\n\n## 7.1 Design\n\nText.\n\n```\n# not a heading\n```\n\n### Worked example\n\nMore.\n")
    found = chapter_map(tmp_path).splitlines()
    assert found[0] == "chapters/07-ledger.md (15 lines)"
    assert found[1].strip() == "1: 7. Ledger (4)" and found[2].strip() == "5:   7.1 Design (8)"  # indented by level
    assert found[3].strip() == "13:     Worked example (3)" and len(found) == 4  # code is not a heading
    assert chapter_map(tmp_path / "missing") == ""


def test_a_code_ticket_is_committed_in_the_documents_code_repo(tmp_path: Path) -> None:
    from law.handlers import tasks

    book = tmp_path / "book"
    (book / ".law").mkdir(parents=True)
    (book / ".law" / "PLAN.md").write_text("## Build version 1\n### M1\n- [ ] LB-1 Ledger service (acceptance: "
                                           "tests pass) [est 1h] [role coder]\n")
    _git_repo(book)
    repo = tmp_path / "code"
    repo.mkdir()
    (repo / "README.md").write_text("# code\n")
    _git_repo(repo)
    before = tasks.head(book)
    ticket = "LB-1 Ledger service (acceptance: tests pass) [est 1h] [role coder]"
    assert tasks.commit_code_repo(repo, ticket) == (False, "")  # nothing changed there
    (repo / "services").mkdir()
    (repo / "services" / "main.go").write_text("package main\n")
    assert tasks.commit_code_repo(repo, ticket) == (True, "")
    log = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=repo, capture_output=True, text=True).stdout
    assert log.strip() == "LB-1 Ledger service"
    assert tasks.finish_ticket(book, ticket, "Service built.", before, elsewhere=True) == ""  # the book only ticks
    assert "- [x] LB-1" in (book / ".law" / "PLAN.md").read_text()
    note = tasks.CODE_REPO_NOTE.format(code_dir="~/x")
    assert "its own repo, ~/x" in note and "include=" in note and "just check" in note


def test_a_ticket_session_codes_it_all_then_runs_the_whole_gate_into_a_log() -> None:
    """The owner's cycle (2026-12-03): whole ticket, test everything, fix all, test again. The gate's output goes to a
    log, not the agent's context (2026-12-04: one full run put 24K characters there and tipped it into compaction)."""
    from law.handlers.tasks import TICKET_SESSION

    text = TICKET_SESSION.format(ticket="H-12 edit expense", milestone="M2")
    assert "code all of the ticket" in text and "fix all of them" in text
    assert "check.sh > $TMPDIR/check.log 2>&1" in text and "tail -n 30" in text
    assert "do not write scratch" in text


def test_the_coders_standing_prompt_carries_the_work_cycle_through_compaction() -> None:
    """Seen 2026-12-04: H-11 and H-12 ran single tests only after a compaction, when the ticket prompt was summarised
    away and the standing prompt still said to run the checks after each step."""
    from law import roles

    prompt = roles.load(Path(__file__).parents[2] / "settings" / "roles.yaml").get("coder").prompt
    assert "test everything, fix all, test everything again" in prompt
    assert "check.sh > $TMPDIR/check.log" in prompt
    assert "run the checks after each step" not in prompt


async def test_a_books_finished_chapter_is_sent_and_its_contents_must_link(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_book_pdf import _book

    from law import book_kit
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "book"
    _book(project, link=("alpha",))  # the contents miss chapter 2 at first
    (project / "tools").mkdir()
    (project / book_kit.KIT_MARK).write_text("")
    plan = project / ".law" / "PLAN.md"
    plan.parent.mkdir()
    plan.write_text("# Plan\n\n## Build version 1\n### M1 Part one\n"
                    "- [ ] B-1 1 recipe (acceptance: done) [sends chapters/01-alpha.md]\n- [ ] B-2 2 prose\n")
    (project / ".law" / "check.sh").write_text("exit 0\n")
    prompts: list[str] = []
    sent: list[tuple[list[Path], str]] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] == "opencode":
            prompts.append(cmd[-1])
            if len(prompts) == 1:
                _tick(plan, "B-1")
            else:  # the session that fixes the contents
                (project / "chapters").rename(project / "chapters.old")
                (project / "book.pdf").unlink()
                (project / "book.html").unlink()
                _book(project)
                _tick(plan, "B-2")
            return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})
        return "BUILD SUCCESS" if cmd[0] == "bash" else ""

    async def keep(*args: Any, **kw: Any) -> str:
        return "KEEP"

    monkeypatch.setattr(tasks, "answer", keep)
    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(tasks.deliver, "to_telegram",
                        lambda env, files, message="": sent.append((files, message)) or 1)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert "contents must link every chapter" in prompts[1] and "chapters/02-beta.md" in prompts[1]
    assert len(sent) == 1 and sent[0][0][0].name == "01-alpha.pdf" and "1 Alpha is written" in sent[0][1]
    assert (project / ".law" / "sent-chapters.txt").read_text() == "chapters/01-alpha.md\n"


async def test_a_books_milestone_is_broken_into_section_tickets_first(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from law import book_kit
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    project = tmp_path / "book"
    (project / "tools").mkdir(parents=True)
    (project / book_kit.KIT_MARK).write_text("")
    plan = project / ".law" / "PLAN.md"
    plan.parent.mkdir()
    plan.write_text("# Plan\n\n## Build version 1\n### M1 Data\n- [ ] B-1 cover\n- [ ] B-2 ch 8 data "
                    "[sends chapters/08-data.md]\n### M2 Later\n- [ ] B-3 ch 9\n")
    (project / ".law" / "check.sh").write_text("exit 0\n")
    asked: list[str] = []
    sessions: list[str] = []

    async def fake_answer(rt: Any, role: str, messages: list[dict[str, Any]], ctx: Any = None, **kw: Any) -> str:
        asked.append(messages[0]["content"])
        return "KEEP" if "ticket, in milestone" in asked[-1] and "B-1 cover" in asked[-1].split("other")[0] else (
            "- [ ] B-2.1 research ch 8\n- [ ] B-2.2 8.1 protection [sends chapters/08-data.md]\n")

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        if cmd[0] == "opencode":
            ticket = cmd[-1].rsplit("This session: ticket ", 1)[1].split(" ", 1)[0]
            sessions.append(ticket)
            _tick(plan, ticket)
            return json.dumps({"type": "text", "part": {"type": "text", "text": "done"}})
        return "BUILD SUCCESS" if cmd[0] == "bash" else ""

    monkeypatch.setattr(tasks, "answer", fake_answer)
    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    await tasks.make_handlers(_rt(tmp_path))["task_work"](_ctx(_payload(project)))
    assert len(asked) == 2 and "B-3" not in asked[0].split("THE BRIEF")[0]  # only this milestone's tickets
    assert "- B-2 ch 8 data" in asked[0] and "- B-1 cover" in asked[1]  # each sees the other tickets
    assert sessions == ["B-1", "B-2.1", "B-2.2"]
    text = plan.read_text()
    assert "- [x] B-2 ch 8 data [sends chapters/08-data.md]\n  - [x] B-2.1 research ch 8\n  - [x] B-2.2 8.1 " \
        "protection\n" in text and "- [ ] B-3 ch 9" in text
    assert (project / ".law" / "broken-down.txt").read_text() == "B-1\nB-2\n"
