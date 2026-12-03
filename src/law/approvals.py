"""Everything waiting for the owner's answer, for the Console's approval pop-ups, and answering it there.

Two kinds wait for the owner: a project at a gate (Go / No go on a proposal or plan, All good / Needs changes on a
build) and a lead developer's drafted note for a stuck agent (Approve, Edit or Drop; ADR-0026). Telegram asks about
both; the Console shows the same items as pop-ups that stay until answered (or hidden in that browser). An answer
from either place runs the same decision: the Console's goes through the same job as Telegram's buttons, so its
result is reported in the chat too, and a later tap on the old Telegram buttons finds it already decided.

An item's id carries the project's version and state, so a hidden pop-up comes back for the next gate.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, Literal

from pydantic import BaseModel

from law import board
from law.lead import Leads
from law.lead import what as lead_what
from law.paths import LawPaths
from law.projects import Project, Projects
from law.queue.jobs import Job
from law.queue.store import JobStore


@dataclass(frozen=True)
class Gate:
    approve: str  # the project action for yes
    reject: str  # ... and for no
    approve_label: str
    reject_label: str
    note: Literal["optional", "required"]  # the reject's note: optional (empty parks) or required


GATES = {
    "awaiting_go": Gate("go", "nogo", "Go", "No go", "optional"),
    "awaiting_verification": Gate("allgood", "changes", "All good", "Needs changes", "required"),
}


@dataclass
class Item:
    id: str
    kind: Literal["gate", "lead"]
    project: str
    title: str
    text: str
    approve: str
    reject: str
    reject_note: Literal["optional", "required"]
    note_hint: str  # what a note means here
    edit: str = ""  # lead notes: the draft, which the owner may reword before approving
    since: float = 0.0


class Answer(BaseModel):
    decision: Literal["approve", "reject"]
    note: str = ""


def _since(project: Project) -> float:
    if not project.history:
        return 0.0
    try:
        return time.mktime(time.strptime(project.history[-1].at, "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0.0


def _gate_text(project: Project) -> tuple[str, str]:
    v = project.version
    if project.state == "awaiting_verification":
        return (f"Build v{v} of {project.name} is ready",
                "Try it, then answer: All good finishes the project; Needs changes starts a new version with "
                "your notes.")
    if project.mode == "code":
        return f"Plan v{v} for {project.name} is ready", "The plan is in Telegram. Shall the agents start?"
    return (f"Proposal v{v} for {project.name} is ready",
            "It is in your email and in Telegram. Shall the agents start development?")


def pending(paths: LawPaths) -> list[dict[str, Any]]:
    """Every open approval, oldest first."""
    items: list[Item] = []
    for project in Projects(paths).all():
        gate = GATES.get(project.state)
        if gate is None:
            continue
        title, text = _gate_text(project)
        hint = ("What should change? Leave it empty to park the project." if gate.note == "optional"
                else "What should change or be added?")
        items.append(Item(f"gate-{project.id}-v{project.version}-{project.state}", "gate", project.id, title,
                          text, gate.approve_label, gate.reject_label, gate.note, hint, since=_since(project)))
    for draft in Leads(paths).all():
        if draft.status != "pending":
            continue
        items.append(Item(f"lead-{draft.id}", "lead", draft.project,
                          f"Lead note for {draft.project}, {lead_what(draft.ticket)} {draft.ticket[:80]}",
                          f"Diagnosis: {draft.diagnosis}", "Approve", "Drop", "optional",
                          "Reword the note before approving, if you like.", edit=draft.note, since=draft.created))
    return [asdict(i) for i in sorted(items, key=lambda i: i.since)]


async def answer(paths: LawPaths, store: JobStore, resolve: Callable[[Job], Job], item_id: str,
                 ans: Answer) -> str:
    """Run the owner's answer and say what happened. KeyError: no such open item (already answered elsewhere);
    ValueError: the answer does not fit (a required note missing, a job still running)."""
    import asyncio

    item = next((i for i in pending(paths) if i["id"] == item_id), None)
    if item is None:
        raise KeyError("already answered, or no longer waiting")
    note = ans.note.strip()
    if item["kind"] == "lead":
        draft_id = item_id.removeprefix("lead-")
        leads = Leads(paths)
        if ans.decision == "reject":
            decision, text = "dropped", ""
        elif note and note != item["edit"].strip():
            decision, text = "edited", note
        else:
            decision, text = "approved", ""
        done = await asyncio.to_thread(leads.decide, draft_id, decision, text)
        if done is None:
            raise KeyError("already answered, or no longer waiting")
        return {"approved": "Sent to the agent", "edited": "Your wording was sent to the agent",
                "dropped": "Dropped; the agent carries on",
                "outdated": "That ticket is already done, so the note was not sent"}[done.status]
    gate = GATES[Projects(paths).get(item["project"]).state]
    if ans.decision == "reject" and gate.note == "required" and not note:
        raise ValueError("say what should change")
    action = gate.approve if ans.decision == "approve" else gate.reject
    await board.decide(paths, store, resolve, item["project"], action, "" if ans.decision == "approve" else note)
    if action == "nogo" and not note:
        return "Parked; resume it with your notes when you are ready"
    return {"go": "Approved; the agents are starting", "allgood": "Marked done",
            "nogo": "A revised version is on its way", "changes": "A new version is on its way"}[action]

