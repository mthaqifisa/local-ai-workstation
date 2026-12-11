"""/proposal pipeline: stage plan, diagram extraction, rendering and mailing (external tools faked)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from law import mailer, secrets, specs
from law.handlers import proposal
from law.paths import LawPaths
from law.queue.worker import Done, Stages

REPO = Path(__file__).resolve().parents[2]
DOC = """---
title: LAN Chat
---

# Executive summary

Build it. **Recommendation:** proceed.

# Architecture

```{.mermaid caption="Context diagram"}
flowchart LR
  A --> B
```

```mermaid
sequenceDiagram
  A->>B: hi
```

# Risks

None.
"""


def _rt(tmp_path: Path, email: str | None = "me@example.com") -> Any:
    paths = LawPaths(repo=REPO, home=tmp_path / "LAW", user_home=tmp_path)
    if email:
        secrets.write(paths.env_file, {"LAW_REPORT_EMAIL": email})
    return SimpleNamespace(paths=paths, reg=SimpleNamespace(ports=SimpleNamespace(searxng=8888)))


def _ctx(payload: dict[str, Any]) -> Any:
    async def progress(_: str) -> None:
        return None

    return SimpleNamespace(job=SimpleNamespace(payload=payload, id="j1", parent="root"), progress=progress,
                           cancel_event=asyncio.Event())


def test_diagrams_become_images_with_captions():
    text, diagrams = proposal.extract_diagrams(DOC)
    assert [d.caption for d in diagrams] == ["Context diagram", "Diagram 2"]
    assert [d.kind for d in diagrams] == ["mermaid", "mermaid"]
    assert "flowchart LR" in diagrams[0][1] and "```" not in text
    assert "![Context diagram](assets/diagram-1.png){width=100%}" in text


def test_an_architecture_block_is_a_diagram_of_its_own_kind():
    doc = 'Intro\n\n```{.architecture caption="Container view"}\ntitle: Shop\nnodes: [{id: a, label: A}]\n```\n'
    text, diagrams = proposal.extract_diagrams(doc)
    assert diagrams == [proposal.Diagram("Container view", "title: Shop\nnodes: [{id: a, label: A}]\n", "architecture")]
    assert "![Container view](assets/diagram-1.png){width=100%}" in text


def _png(path: Path, width: int, height: int) -> Path:
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + width.to_bytes(4, "big") + height.to_bytes(4, "big"))
    return path


def test_a_tall_diagram_is_capped_to_the_page_height(tmp_path: Path):
    # owner 2026-11-30: a top-down flowchart three times taller than wide ran off page 69 at full width
    assert proposal.fit_to_page(_png(tmp_path / "tall.png", 1080, 3282)) == "{height=20cm}"
    assert proposal.fit_to_page(_png(tmp_path / "wide.png", 2352, 1008)) == "{width=100%}"
    assert proposal.fit_to_page(_png(tmp_path / "squarish.png", 2133, 2529)) == "{width=100%}"  # 19.8 cm: fits
    (tmp_path / "bad.png").write_text("not a png")
    assert proposal.fit_to_page(tmp_path / "bad.png") == "{width=100%}"


def test_executive_summary_is_the_first_section():
    assert proposal.executive_summary(DOC) == "Build it. **Recommendation:** proceed."
    assert proposal.slug("Propose a LAN chat product for offices!") == "propose-a-lan-chat-product-for-offices"


def test_pipeline_for_a_prototype_project(tmp_path: Path):
    rt = _rt(tmp_path)
    project = tmp_path / "lan-chat"
    project.mkdir()
    out = asyncio.run(proposal.make_handlers(rt)["proposal"](_ctx({"prompt": "Propose it", "dir": str(project)})))
    assert isinstance(out, Stages)
    kinds = [(s["kind"], s["payload"].get("role")) for s in out.specs]
    sections = [s for s in out.specs if s["payload"].get("spec_ref") == "proposal.section"]
    assert kinds == [("task_translate", "writer"), ("task_work", "researcher")] + [("task_work", "writer")] * 16 + [
        ("proposal_check", None), ("task_review", "writer"), ("task_fix", "writer"), ("proposal_render", None),
        ("proposal_mail", None)]
    assert len(sections) == 16  # /proposal is always the full document: one writer session per section
    research = out.specs[1]["payload"]
    assert "http://127.0.0.1:8888/search" in specs.resolve(research) and "docs/proposal/research.md" in specs.resolve(research)
    first, second = specs.resolve(sections[0]["payload"]), specs.resolve(sections[1]["payload"])
    assert "section 1 of 16" in first and "YAML header" in first and '"Executive summary"' in first
    assert "Append the section" in second and "Situation, complication, resolution" in second
    review = out.specs[-4]["payload"]
    assert "partner" in specs.resolve(review, "rubric") and "Fix only what the issues name" in specs.resolve(review)
    assert (project / "docs" / "proposal" / "assets").is_dir()


def test_pipeline_without_a_project_writes_to_outputs(tmp_path: Path):
    rt = _rt(tmp_path)
    out = asyncio.run(proposal.make_handlers(rt)["proposal"](_ctx({"prompt": "A budgeting app for students"})))
    workdir = Path(out.specs[0]["payload"]["dir"])
    assert workdir.parent == rt.paths.outputs / "docs" and workdir.name.endswith("a-budgeting-app-for-students")


def test_missing_report_email_fails_before_any_work(tmp_path: Path):
    rt = _rt(tmp_path, email=None)
    with pytest.raises(mailer.MailError, match="no report email"):
        asyncio.run(proposal.make_handlers(rt)["proposal"](_ctx({"prompt": "x"})))


def test_render_draws_diagrams_and_builds_the_pdf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rt = _rt(tmp_path)
    docs = tmp_path / "p" / "docs" / "proposal"
    (docs / "assets").mkdir(parents=True)
    (docs / "proposal.md").write_text(DOC)
    calls: list[list[str]] = []

    tool = tmp_path / "bin" / "mmdc"  # fake mermaid-cli: draws diagram 1, cannot draw diagram 2
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\ncase \"$*\" in *diagram-2*) echo 'Error: Parse error on line 2:'; exit 1;; esac\n"
                    "for a; do [ \"$prev\" = -o ] && : > \"$a\"; prev=$a; done\nexit 0\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:{os.environ['PATH']}")

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        calls.append(cmd)
        target = Path(cmd[cmd.index("-o") + 1])
        target.write_bytes(b"x" * (20_000 if target.suffix == ".pdf" else 10))  # noqa: ASYNC240
        if cmd[0] == "pandoc":
            calls.append(["rendered", Path(cmd[1]).read_text()])  # noqa: ASYNC240
        return ""

    monkeypatch.setattr(proposal, "run_cmd", fake_run_cmd)
    payload = {"dir": str(tmp_path / "p"), "out": "docs/proposal", "prompt": "x"}
    done = asyncio.run(proposal.make_handlers(rt)["proposal_render"](_ctx(payload)))
    assert isinstance(done, Done) and done.result["pdf"] == str(docs / "proposal.pdf")
    assert done.result["diagrams_failed"] == ["Diagram 2"]
    rendered = next(c[1] for c in calls if c[0] == "rendered")
    assert "assets/diagram-1.png" in rendered and "sequenceDiagram" in rendered
    pandoc = next(c for c in calls if c[0] == "pandoc")
    assert "--pdf-engine=typst" in pandoc and any(a.endswith("templates/docs/proposal.typst") for a in pandoc)
    assert pandoc[pandoc.index("-f") + 1] == "markdown-citations"  # "@scope/package" stays text
    assert not (docs / ".proposal.render.md").exists()


def test_mail_sends_the_pdf_with_the_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rt = _rt(tmp_path)
    docs = tmp_path / "p"
    docs.mkdir()
    (docs / "proposal.md").write_text(DOC)
    pdf = docs / "proposal.pdf"
    pdf.write_bytes(b"%PDF")
    sent: dict[str, Any] = {}
    monkeypatch.setattr(mailer, "send", lambda to, subject, body, files, work: sent.update(
        to=to, subject=subject, body=body, files=files))
    carry = {"pdf": str(pdf), "review": {"score": 5, "summary": "board-ready"}, "fixed": False}
    done = asyncio.run(proposal.make_handlers(rt)["proposal_mail"](
        _ctx({"dir": str(docs), "out": ".", "prompt": "Propose it", "_carry": carry})))
    assert isinstance(done, Done) and done.result["emailed"] == "me@example.com"
    assert sent["subject"] == "Proposal: LAN Chat" and sent["files"] == [pdf]
    body = dict(sent["body"])
    assert sent["body"][0] == ("title", "LAN Chat") and "Recommendation: proceed." in body["p"]
    assert any("5/5" in text for _, text in sent["body"]) and "**" not in str(sent["body"])


def test_mail_failure_does_not_stop_the_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rt = _rt(tmp_path)
    (tmp_path / "proposal.md").write_text(DOC)
    pdf = tmp_path / "proposal.pdf"
    pdf.write_bytes(b"%PDF")

    def boom(*a: Any) -> None:
        raise mailer.MailError("Mail did not respond")

    monkeypatch.setattr(mailer, "send", boom)
    done = asyncio.run(proposal.make_handlers(rt)["proposal_mail"](
        _ctx({"dir": str(tmp_path), "out": ".", "prompt": "x", "_carry": {"pdf": str(pdf)}})))
    assert isinstance(done, Done) and done.result["emailed"] is None and done.result["pdf"] == str(pdf)
    assert "Email not sent: Mail did not respond" in done.result["answer"]


def test_translator_sees_the_fixed_proposal_structure(tmp_path: Path):
    rt = _rt(tmp_path)
    out = asyncio.run(proposal.make_handlers(rt)["proposal"](_ctx({"prompt": "Propose it"})))
    translate = out.specs[0]["payload"]
    assert out.specs[0]["kind"] == "task_translate" and "proposal.md" in specs.resolve(translate)


async def test_translator_prompt_includes_fixed_instructions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from law.handlers import tasks

    seen: list[str] = []

    async def fake_answer(rt_: Any, role: str, messages: list[dict[str, Any]], ctx: Any = None) -> str:
        seen.append(messages[-1]["content"])
        return "## Goal\nx"

    monkeypatch.setattr(tasks, "answer", fake_answer)
    rt = _rt(tmp_path)
    rt.roles = SimpleNamespace(get=lambda name: None)
    handler = tasks.make_handlers(rt)["task_translate"]
    await handler(_ctx({"prompt": "Propose it", "role": "writer", "dir": str(tmp_path), "spec": "WRITE proposal.md"}))
    assert "must not\ncontradict them" in seen[0] and "WRITE proposal.md" in seen[0]


def test_steps_use_the_rules_current_when_they_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rt = _rt(tmp_path)
    out = asyncio.run(proposal.make_handlers(rt)["proposal"](_ctx({"prompt": "Propose it"})))
    writer = next(s["payload"] for s in out.specs if s["payload"].get("role") == "writer"
                  and s["kind"] == "task_work")
    assert "spec" not in writer and writer["spec_ref"] == "proposal.section"  # no frozen text in the pipeline
    monkeypatch.setattr(proposal, "SECTION_SPEC", "NEW RULES for {heading}")  # rules change after creation
    assert specs.resolve(writer) == "NEW RULES for Executive summary"
    assert specs.resolve({"spec": "old text"}) == "old text"  # pipelines created before keep working


def test_brief_proposals_have_fewer_sections():
    full = proposal.write_spec({"out": "docs/proposal", "version": 1})
    brief = proposal.write_spec({"out": "docs/proposal", "version": 1, "depth": "brief"})
    assert "15. Next steps" in full and "15." not in brief and "concise proposal brief" in brief
    assert "eight searches" in proposal.research_spec({"out": ".", "searx": "x", "depth": "brief"})


async def test_a_section_already_written_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from law.handlers import tasks

    rt = _rt(tmp_path)
    project = tmp_path / "p"
    (project / "docs" / "proposal").mkdir(parents=True)
    (project / "docs" / "proposal" / "proposal.md").write_text("---\ntitle: X\n---\n\n# 1. Executive summary\nDone.\n")
    out = await proposal.make_handlers(rt)["proposal"](_ctx({"prompt": "Propose it", "dir": str(project)}))
    sections = [s["payload"] for s in out.specs if s["payload"].get("spec_ref") == "proposal.section"]
    ran: list[str] = []

    async def fake_agent_run(ctx, cmd, **kw):  # type: ignore[no-untyped-def]
        ran.append(cmd[-1])
        return ""

    monkeypatch.setattr(tasks, "run_cmd", fake_agent_run)
    rt.roles = SimpleNamespace(get=lambda name: SimpleNamespace(model_role="writer"))
    rt.model_id = lambda role: "m"
    rt.reg.ports.llm_internal = 1
    handlers = tasks.make_handlers(rt)
    await handlers["task_work"](_ctx({**sections[0], "_carry": {}}))
    assert ran == []  # the executive summary is already in the file
    await handlers["task_work"](_ctx({**sections[1], "_carry": {}}))
    assert len(ran) == 1 and "Situation, complication, resolution" in ran[0]


def test_revisions_revise_each_section_and_add_what_changed():
    stages = proposal.section_stages({"dir": "/p", "prompt": "x"}, {"out": "docs/proposal", "depth": "brief",
                                                                     "version": 2, "feedback": "make it mobile-first"}, 2)
    headings = [s["payload"]["spec_args"]["heading"] for s in stages]
    assert headings[:2] == ["Executive summary", "What changed in version 2"] and len(headings) == 8
    text = specs.resolve(stages[2]["payload"])
    assert "Revise this section in place" in text and "make it mobile-first" in text
    assert not stages[0]["payload"]["section"]["skip_if_written"]  # revisions always run


def test_mermaid_errors_name_the_line_and_the_problem():
    out = ("Generating single mermaid chart\n\nError: Parse error on line 3:\n...D1[\"Phone\"], D2[\"Tablet\"]\n"
           "-----------------------^\nExpecting 'SEMI', 'NEWLINE', got 'COMMA'\nParser.parseError (https://x)\n"
           "    at Parser.parse (https://y)\n" + "    at z\n" * 40)
    msg = proposal.mermaid_error(out)
    assert "Parse error on line 3" in msg and "got 'COMMA'" in msg and "Parser.parseError" not in msg
    assert proposal.mermaid_error("nothing useful") == "Mermaid could not draw it"


async def test_undrawable_diagrams_reach_the_review_as_issues(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rt = _rt(tmp_path)
    docs = tmp_path / "p" / "docs" / "proposal"
    (docs / "assets").mkdir(parents=True)
    (docs / "proposal.md").write_text(DOC)
    tool = tmp_path / "mmdc"  # a fake mermaid-cli that fails on the second diagram
    tool.write_text("#!/bin/sh\ncase \"$*\" in *diagram-2*) echo 'Error: Parse error on line 3:'; "
                    "echo \"Expecting 'SEMI', got 'COMMA'\"; exit 1;; esac\nexit 0\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    tries: list[int] = []

    async def no_fix(*a: Any, **k: Any) -> str:  # the model cannot repair it
        tries.append(1)
        return "```mermaid\nstill broken\n```"

    monkeypatch.setattr(proposal, "answer", no_fix)
    done = await proposal.make_handlers(rt)["proposal_check"](
        _ctx({"dir": str(tmp_path / "p"), "out": "docs/proposal", "prompt": "x"}))
    errors = done.result["diagram_errors"]
    assert len(errors) == 1 and "Diagram 2" in errors[0] and "Parse error on line 3" in errors[0]
    assert "got 'COMMA'" in errors[0] and len(tries) == proposal.REPAIR_TRIES


async def test_review_cannot_pass_with_undrawable_diagrams(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from law.handlers import tasks

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        return '{"type": "text", "part": {"type": "text", "text": "{\\"score\\": 5, \\"issues\\": [], \\"summary\\": \\"great\\"}"}}'

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    rt = _rt(tmp_path)
    rt.roles = SimpleNamespace(get=lambda name: SimpleNamespace(model_role="judge"))
    rt.model_id = lambda role: "m"
    rt.reg.ports.llm_internal = 1
    carry = {"answer": "done", "diagram_errors": ["Diagram \"Context\" does not draw: Parse error"]}
    done = await tasks.make_handlers(rt)["task_review"](
        _ctx({"prompt": "x", "dir": str(tmp_path), "role": "writer", "_carry": carry}))
    assert done.result["review"]["score"] == 3 and "does not draw" in done.result["review"]["issues"][0]


async def test_a_review_without_findings_runs_again_instead_of_being_restated(tmp_path: Path,
                                                                             monkeypatch: pytest.MonkeyPatch):
    from law.handlers import tasks

    replies = ["Done.", '{"score": 3, "issues": ["proposal.md: Grocy uses SQLite"], "summary": "needs fixes"}']
    runs: list[str] = []

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        runs.append(cmd[-1])
        text = json.dumps(replies[len(runs) - 1])
        return '{"type": "text", "part": {"type": "text", "text": ' + text + '}}'

    async def no_restate(*a: Any, **k: Any) -> str:  # a restated verdict would invent a score from "Done."
        raise AssertionError("restated")

    monkeypatch.setattr(tasks, "run_cmd", fake_run_cmd)
    monkeypatch.setattr(tasks, "answer", no_restate)
    rt = _rt(tmp_path)
    rt.roles = SimpleNamespace(get=lambda name: SimpleNamespace(model_role="judge"))
    rt.model_id = lambda role: "m"
    rt.reg.ports.llm_internal = 1
    done = await tasks.make_handlers(rt)["task_review"](
        _ctx({"prompt": "x", "dir": str(tmp_path), "role": "writer", "_carry": {"answer": "done"}}))
    assert len(runs) == 2 and "end with the JSON verdict" in runs[1]
    assert done.result["review"]["score"] == 3 and "SQLite" in done.result["review"]["issues"][0]


async def test_broken_diagrams_are_repaired_and_verified_before_the_review(tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch):
    rt = _rt(tmp_path)
    docs = tmp_path / "p" / "docs" / "proposal"
    (docs / "assets").mkdir(parents=True)
    broken = DOC.replace("  A --> B", "  A, B\n  A --> B")
    (docs / "proposal.md").write_text(broken)
    tool = tmp_path / "bin" / "mmdc"  # fake mermaid-cli: fails when a diagram has comma-separated nodes
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\nfor a; do [ \"$prev\" = -i ] && src=$a; prev=$a; done\n"
                    "if grep -q 'A, B' \"$src\"; then echo 'Error: Parse error on line 2:'; "
                    "echo \"Expecting 'SEMI', got 'COMMA'\"; exit 1; fi\nexit 0\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:{os.environ['PATH']}")
    asked: list[str] = []

    async def fake_answer(rt_: Any, role: str, messages: list[dict[str, Any]], ctx: Any = None) -> str:
        asked.append(messages[-1]["content"])
        return "Here:\n```mermaid\nflowchart LR\n  A\n  B\n  A --> B\n```"

    monkeypatch.setattr(proposal, "answer", fake_answer)
    done = await proposal.make_handlers(rt)["proposal_check"](
        _ctx({"dir": str(tmp_path / "p"), "out": "docs/proposal", "prompt": "x"}))
    assert done.result == {"diagram_errors": [], "diagrams_repaired": 1}
    assert "got 'COMMA'" in asked[0]  # the model got the exact error
    text = (docs / "proposal.md").read_text()
    assert "A, B" not in text and "  A\n  B\n  A --> B" in text


async def test_a_repair_that_works_on_a_later_try_is_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rt = _rt(tmp_path)
    docs = tmp_path / "p" / "docs" / "proposal"
    (docs / "assets").mkdir(parents=True)
    (docs / "proposal.md").write_text(DOC.replace("  A --> B", "  A, B\n  A --> B"))
    tool = tmp_path / "bin" / "mmdc"  # fails on comma-separated nodes and on quoted labels
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\nfor a; do [ \"$prev\" = -i ] && src=$a; prev=$a; done\n"
                    "if grep -q -e 'A, B' -e '\"' \"$src\"; then echo 'Error: Parse error on line 2:'; exit 1; fi\n"
                    "exit 0\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:{os.environ['PATH']}")
    replies = iter(['```mermaid\nflowchart LR\n  A["a"]\n  B\n  A --> B\n```',  # try 1: still fails
                    "```mermaid\nflowchart LR\n  A\n  B\n  A --> B\n```"])  # try 2: draws

    async def fake_answer(*a: Any, **k: Any) -> str:
        return next(replies)

    monkeypatch.setattr(proposal, "answer", fake_answer)
    done = await proposal.make_handlers(rt)["proposal_check"](
        _ctx({"dir": str(tmp_path / "p"), "out": "docs/proposal", "prompt": "x"}))
    assert done.result == {"diagram_errors": [], "diagrams_repaired": 1}
    text = (docs / "proposal.md").read_text()
    assert "A, B" not in text and '"a"' not in text and "  A\n  B\n  A --> B" in text


def test_a_software_project_proposal_is_also_its_build_spec():
    args = {"out": "docs/proposal", "version": 1, "spec": True}
    full = [h for h, _ in proposal.section_list(proposal.layout(args))]
    for heading in ("Product requirements", "Technical requirements", "App flow", "Design brief", "Backend schema",
                    "Implementation plan"):
        assert heading in full
    assert full[0] == "Executive summary" and full[-1] == "Appendix" and "Investment" in full
    assert full.index("Product requirements") < full.index("App flow") < full.index("Implementation plan")
    brief = [h for h, _ in proposal.section_list(proposal.layout({**args, "depth": "brief"}))]
    assert "Design brief" in brief and "Backend schema" in brief and len(brief) < len(full)
    assert "build spec" in proposal.write_spec(args) and "Given/When/Then" in proposal.write_spec(args)
    assert "buildable build sections" in proposal.doc_rubric(args)
    assert "buildable" not in proposal.doc_rubric({"out": "docs/proposal"})  # /proposal stays a proposal
    stages = proposal.section_stages({"dir": "/p", "prompt": "x"}, args, 1)
    assert [s["payload"]["spec_args"]["heading"] for s in stages] == full
    flow = next(s["payload"] for s in stages if s["payload"]["spec_args"]["heading"] == "App flow")
    summary = next(s["payload"] for s in stages if s["payload"]["spec_args"]["heading"] == "Executive summary")
    assert "about 2000 words" in specs.resolve(flow) and "about 900 words" in specs.resolve(summary)


def test_the_spec_check_finds_features_missing_from_the_app_flow_or_the_plan():
    doc = ("# 7. Product requirements\n## F-1 Sign in\n## F-2 Add expense\n## F-3 Export\n"
           "# 10. App flow\n## S-1 Login (F-1)\n## S-2 Expenses (F-2, F-3)\n"
           "# 13. Implementation plan\n## M1 Basics (F-1, F-2)\n# 14. Investment\nF-3 costs nothing.\n")
    errors = proposal.spec_link_errors(doc)
    assert errors == ["Implementation plan: features not linked: F-3. Name each feature's F-id where a milestone "
                      "delivers it."]
    assert proposal.spec_link_errors(doc.replace("(F-1, F-2)", "(F-1, F-2, F-3)")) == []
    assert "no feature ids" in proposal.spec_link_errors("# Product requirements\nSign in.\n")[0]
    assert "App flow: section missing" in proposal.spec_link_errors("# Product requirements\n## F-1 X\n")[0]


def test_phone_screenshots_are_set_to_a_phone_height(tmp_path: Path) -> None:
    """Seen 2026-12-06: HabitSpend's hand-over put each full-width screenshot on its own page (61 pages)."""
    from law.handlers import proposal

    (tmp_path / "assets").mkdir()
    _png(tmp_path / "assets" / "phone.png", 1206, 2622)
    _png(tmp_path / "assets" / "wide.png", 2352, 1008)
    md = ("![Dashboard](assets/phone.png)\n\n![Flow](assets/wide.png)\n\n![Sized](assets/phone.png){width=50%}\n"
          "![Gone](assets/missing.png)\n")
    out = proposal.size_screenshots(md, tmp_path)
    assert "![Dashboard](assets/phone.png){height=11cm}" in out
    assert "![Flow](assets/wide.png)\n" in out and "{width=50%}" in out and "{height=11cm}{" not in out
    assert "![Gone](assets/missing.png)\n" in out
