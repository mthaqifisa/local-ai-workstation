"""Projects driven end to end from Telegram, with the owner deciding at each gate.

`/code init` sends a template; the filled template starts a project. Its life:

    proposing ──(proposal emailed)──▶ awaiting_go ──go──▶ developing ──(green + reviewed)──▶ awaiting_verification
        ▲                                │ no go + what to change                                │      │
        └────────────────────────────────┘ (revised proposal, next version)                    │      all good ──▶ done
        ▲                                                                                       │
        └──────────────────────────── needs changes + what to change (enhanced proposal) ──────┘

`no go` without a note parks the project; `resume <note>` revives it. The record lives in the project folder
(`<project>/.law/project.json`, committed with the code); `~/LAW/state/projects.json` maps names to folders.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import BaseModel, Field

from law.paths import LawPaths, display

State = Literal["proposing", "awaiting_go", "developing", "awaiting_verification", "parked", "done"]
Action = Literal["go", "nogo", "changes", "allgood", "resume", "push"]
EFFORTS = {"low": "low", "medium": "medium", "high": "xhigh"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
# An optional group folder above the project (e.g. Clients/acme-portal): shell-safe characters only, case kept.
GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
URL_RE = re.compile(r"^(https://[^\s@/:]+(?::\d+)?/[^\s@]+|git@[^\s:]+:[^\s]+)$")

Mode = Literal["project", "code"]
_FIELDS_HELP = ("Required: **name**, **summary**, **details**. Optional: **repo** (folder under ~/SourceCode; from "
                "the name if empty), **repo_url** (an existing git repo to clone, or the remote for a new one), "
                "**stack** (empty: LAW recommends one), **users** (who will use it, e.g. \"family members on "
                "phones\" or \"bank operations staff\"), **thinking** (low, medium or high; default medium: how hard "
                "the coder thinks per step)")
INTROS: dict[str, str] = {
    "project": ("**Full project** (research, proposal PDF, your go, build, tests, handover document, your "
                "verification). Copy the next message, fill it in and send it back. " + _FIELDS_HELP
                + ", **proposal** (brief: 9 sections; full: 17). For software it is also the build spec: product "
                "and technical requirements, app flow, design brief, backend schema and implementation plan."),
    "code": ("**Code only** (a short plan here in the chat, your go, then build and test; no documents). Copy the "
             "next message, fill it in and send it back. " + _FIELDS_HELP + "."),
    "rnd": ("**R&D document** (a book, report or research paper in ~/RnD: an outline with sources here in the chat, "
            "your go, then one chapter per ticket on the board, each reviewed, built into PDF and HTML). Copy the "
            "next message, fill it in and send it back. Required: **name**, **summary**, **details** (everything "
            "the document must cover and its format). Optional: **readers** (who the document is for, e.g. bank "
            "executives, regulators, engineers and students), **repo** (folder under ~/RnD), **thinking** (low, "
            "medium or high)."),
}
TEMPLATES: dict[str, str] = {
    "project": "/project new\nname:\nrepo:\nrepo_url:\nstack:\nkind: software\nthinking: medium\n"
               "proposal: brief\nusers:\nsummary:\ndetails:\n",
    "code": "/code new\nname:\nrepo:\nrepo_url:\nstack:\nkind: software\nthinking: medium\nusers:\nsummary:\n"
            "details:\n",
    "rnd": "/rnd new\nname:\nrepo:\nthinking: medium\nreaders:\ncode:\nsummary:\ndetails:\n",
}
TEMPLATE_INTRO, TEMPLATE = INTROS["project"], TEMPLATES["project"]  # the full project is the default
FIELDS = ("name", "repo", "repo_url", "stack", "kind", "thinking", "proposal", "readers", "users", "code", "summary",
          "details")
KINDS = ("software", "document")  # document: a book, report or guide, built by the writer agent
DEPTHS = ("brief", "full")


class TemplateError(ValueError):
    pass


class Event(BaseModel):
    at: str
    event: str
    note: str = ""


class Project(BaseModel):
    id: str
    name: str
    dir: str
    repo_url: str = ""
    stack: str = ""
    thinking: str = "medium"
    mode: Mode = "project"  # project: proposal, handover and email; code: a short plan in the chat, no documents
    kind: Literal["software", "document"] = "software"  # document: built by the writer agent (books, reports)
    proposal: str = "brief"  # proposal depth: brief or full
    audience: str = ""  # who it is for: a document's readers (`readers:`) or a product's users (`users:`)
    code: str = ""  # a document's working code (`code:`, e.g. "Go and Java services"), kept in code_dir (ADR-0032)
    code_dir: str = ""  # ~/SourceCode/<id>: the document's code repo, when it has code
    summary: str
    details: str
    state: State = "proposing"
    version: int = 1
    feedback: str = ""  # what the owner asked to change for the current version
    chat: int | None = None  # Telegram chat that receives the gates
    history: list[Event] = Field(default_factory=list)

    @property
    def effort(self) -> str:
        return EFFORTS.get(self.thinking, "medium")

    def log(self, event: str, note: str = "") -> None:
        self.history.append(Event(at=time.strftime("%Y-%m-%dT%H:%M:%S"), event=event, note=note))

    def request(self) -> str:
        """The requirements as one text, for the translator and the writers."""
        parts = [f"Project: {self.name}", f"Summary: {self.summary}",
                 f"Stack: {self.stack or 'recommend the best fit and justify it'}"]
        if self.audience:
            who = "Readers" if self.kind == "document" else "Users"
            parts.append(f"{who} (the owner's own words; design for exactly these): {self.audience}")
        if self.code_dir:
            parts.append(f"Working code: {self.code}. It lives in its own repo, {display(Path(self.code_dir))} "
                         "(services/<name>, compose.yaml, `just check`); the document quotes it from there.")
        parts.append(f"Details:\n{self.details}")
        if self.feedback:
            parts.append(f"Owner feedback for version {self.version}:\n{self.feedback}")
        return "\n".join(parts)


def parse_template(text: str) -> dict[str, str]:
    """Read `key: value` lines; `details:` takes everything after it. Raises TemplateError with what is wrong."""
    lines = text.strip().splitlines()
    if lines and lines[0].strip().lower().startswith(("/code", "/project", "/rnd")):
        lines = lines[1:]
    fields: dict[str, str] = {}
    for i, line in enumerate(lines):
        key, sep, value = line.partition(":")
        key = key.strip().lower().replace(" ", "_")
        if not sep or key not in FIELDS:
            continue
        if key == "details":
            fields[key] = "\n".join([value.strip(), *lines[i + 1:]]).strip()
            break
        fields[key] = value.strip()
    missing = [k for k in ("name", "summary", "details") if not fields.get(k)]
    if missing:
        raise TemplateError(f"please fill in: {', '.join(missing)}")
    thinking = (fields.get("thinking") or "medium").lower()
    if thinking not in EFFORTS:
        raise TemplateError("thinking must be low, medium or high")
    fields["thinking"] = thinking
    depth = (fields.get("proposal") or "brief").lower()
    if depth not in DEPTHS:
        raise TemplateError("proposal must be brief or full")
    fields["proposal"] = depth
    kind = (fields.get("kind") or "software").lower()
    if kind not in KINDS:
        raise TemplateError("kind must be software or document")
    fields["kind"] = kind
    group, _, name = (fields.get("repo") or slugify(fields["name"])).strip("/").rpartition("/")
    repo = f"{group}/{name.lower()}" if group else name.lower()
    if not NAME_RE.match(name.lower()) or (group and not GROUP_RE.match(group)):
        raise TemplateError("repo must be a folder name: letters, numbers, - . _ (e.g. office-chat), optionally "
                            "inside one group folder (e.g. Clients/acme-portal); no spaces or &")
    fields["repo"] = repo
    url = fields.get("repo_url", "")
    if url and not URL_RE.match(url):
        raise TemplateError("repo_url must be https://host/owner/repo or git@host:owner/repo, without a password "
                            "or token in it")
    return fields


def project_id(repo: str) -> str:
    """The id Telegram, the board and the Console use: the folder name without its group (RnD/x -> x)."""
    return repo.rsplit("/", 1)[-1]


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40].strip("-") or "project"


class Projects:
    """Project records: `<project>/.law/project.json`, indexed by id in ~/LAW/state/projects.json."""

    def __init__(self, paths: LawPaths) -> None:
        self.paths = paths
        self.index_file = paths.state / "projects.json"

    def _index(self) -> dict[str, str]:
        try:
            data = json.loads(self.index_file.read_text())
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def get(self, ref: str) -> Project:
        """By id, or by a unique prefix / folder name, as typed in Telegram."""
        index = self._index()
        ref = ref.strip().lower()
        matches = [k for k in index if k == ref] or [k for k in index if k.startswith(ref)]
        if len(matches) != 1:
            known = ", ".join(sorted(index)) or "none yet"
            raise KeyError(f"no single project matches {ref!r} (projects: {known})")
        record = Path(index[matches[0]]) / ".law" / "project.json"
        return Project.model_validate_json(record.read_text())

    def all(self) -> list[Project]:
        out = []
        for pid in sorted(self._index()):
            try:
                out.append(self.get(pid))
            except (KeyError, OSError, ValueError):
                continue
        return out

    def save(self, project: Project) -> None:
        folder = Path(project.dir) / ".law"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "project.json").write_text(project.model_dump_json(indent=2) + "\n")
        index = self._index()
        index[project.id] = project.dir
        self.index_file.parent.mkdir(parents=True, exist_ok=True)
        self.index_file.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n")

    def forget(self, pid: str) -> None:
        """Drop a project from the index (its folder is left alone)."""
        index = self._index()
        if index.pop(pid, None) is None:
            raise KeyError(pid)
        self.index_file.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n")

    def adopt(self, folder: Path) -> Project:
        """Bring in a project an agent scaffolded by hand: the owner's Console shows only indexed, valid records (seen
        2026-10-30: Pantry-iOS had state "planning" and was never indexed, so it never appeared). Its planned tickets
        become a build section, which the board and the build sessions read; it then waits for the owner's go."""
        from law.project_memory import ProjectMemory

        record = folder / ".law" / "project.json"
        data = json.loads(record.read_text())
        if data.get("id") in self._index():
            return self.get(str(data["id"]))
        planned = data.pop("tickets", None) or []
        data["dir"] = str(folder)
        data["chat"] = data.get("chat") or None
        if data.get("state") not in get_args(State):
            data["state"] = "awaiting_go"
        if not (folder / "docs" / "proposal").is_dir():
            data["mode"] = "code"  # no proposal to build from: the plan below is the agreed brief
        project = Project.model_validate(data)
        project.log("adopted", f"{len(planned)} planned tickets")
        memory = ProjectMemory(folder)
        section = build_tickets(planned, project.version)
        brief = f"{project.request()}\n\n{section}" if planned else None
        memory.prepare(f"adopt-{project.id}", project.request(), brief)
        if planned:
            memory.add_build_section(section)
        self.save(project)
        return project

    def create(self, fields: dict[str, str], chat: int | None, mode: Mode = "project") -> Project:
        root = self.paths.rnd if fields.get("kind") == "document" else self.paths.projects
        folder = root / fields["repo"]
        pid = project_id(fields["repo"])
        if pid in self._index():
            raise TemplateError(f"a project named {pid} already exists; pick another repo name")
        code_dir = ""
        if fields.get("kind") == "document" and fields.get("code"):
            repo = self.paths.projects / pid
            if repo.exists() and any(repo.iterdir()) and not (repo / ".git").is_dir():
                raise TemplateError(f"{display(repo)} exists and is not a git repo; pick another repo name")
            code_dir = str(repo)
        project = Project(id=pid, name=fields["name"], dir=str(folder), code=fields.get("code", ""),
                          code_dir=code_dir,
                          repo_url=fields.get("repo_url", ""), stack=fields.get("stack", ""),
                          kind=fields.get("kind", "software"),  # type: ignore[arg-type]
                          thinking=fields["thinking"], mode=mode, proposal=fields.get("proposal", "brief"),
                          audience=fields.get("readers") or fields.get("users", ""),
                          summary=fields["summary"], details=fields["details"], chat=chat)
        project.log("created")
        return project


def build_tickets(tickets: list[dict[str, Any]], version: int = 1) -> str:
    """Planned tickets as a `.law/PLAN.md` build section, one milestone per phase."""
    lines = [f"## Build version {version}"]
    phase = None
    for t in tickets:
        name = t.get("phase_name") or f"Phase {t.get('phase', 1)}"
        if name != phase:
            phase = name
            lines += ["", f"### M{t.get('phase', len(lines))} {name}"]
        lines.append(f"- [ ] {t['id']} {t.get('title', '')}".rstrip())
        if t.get("description"):
            lines.append(f"  {t['description']}")
        if t.get("acceptance_criteria"):
            lines.append("  Acceptance: " + "; ".join(t["acceptance_criteria"]))
    return "\n".join(lines) + "\n"


ALLOWED: dict[str, set[str]] = {
    "awaiting_go": {"go", "nogo"},
    "awaiting_verification": {"allgood", "changes"},
    "parked": {"resume"},
    "done": {"push", "changes"},
}


def decide(project: Project, action: str, note: str = "") -> str:
    """Apply the owner's decision. Returns the next phase to run: 'proposal', 'develop', 'push' or '' (none).
    Raises ValueError when the action doesn't fit the project's state."""
    if action not in ALLOWED.get(project.state, set()):
        allowed = ", ".join(sorted(ALLOWED.get(project.state, set())))
        if not allowed:
            raise ValueError(f"{project.name} is {project.state.replace('_', ' ')} (version {project.version}); "
                             "Tony will ask for your decision when it is ready")
        raise ValueError(f"{project.name} is {project.state.replace('_', ' ')}; you can: {allowed}")
    if action == "push" and not project.repo_url:
        raise ValueError(f"{project.name} has no repo_url to push to")
    if action in {"changes", "resume"} and not note.strip():
        raise ValueError("say what should change")
    if action == "allgood":
        from law import bugs

        left = bugs.unresolved(Path(project.dir))
        if left:  # owner 2026-12-07: a project with open tickets is not done
            names = ", ".join(f"{b.id} ({b.status})" for b in left[:8]) + (" …" if len(left) > 8 else "")
            raise ValueError(f"{project.name} still has {len(left)} open ticket(s): {names}. Send /bugfix "
                             f"{project.id} to fix and verify them first")
    project.log(action, note)
    if action == "go":
        project.state = "developing"
        return "develop"
    if action == "allgood":
        project.state = "done"
        return ""
    if action == "push":
        return "push"
    if action in {"nogo", "changes", "resume"}:
        # a no go without notes parks the project; so does `/nogo <project> stop`, as Tony's help says (2026-12-04:
        # it started a plan v2 with "stop" as the requested change)
        if not note.strip() or (action == "nogo" and note.strip().lower() == "stop"):
            project.state = "parked"
            return ""
        # every revision is a new proposal version (v2, v3, …) with a "what changed" section
        project.version += 1
        project.feedback = note.strip()
        project.state = "proposing"
        return "proposal"
    raise ValueError(f"unknown action {action!r}")
