"""The `law` command: install/doctor/status, service control, and AI tasks (local or over the LAN).

AI commands submit a job to the LAW API and stream progress. With LAW_SERVER set they run against
another Mac, so every device gets the same `law` commands.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer
from rich.console import Console
from rich.table import Table

from law import __version__
from law.paths import LawPaths

app = typer.Typer(no_args_is_help=True, add_completion=False, help="LAW v6 — local AI workstation")
svc = typer.Typer(no_args_is_help=True, help="start/stop/restart/logs for services")
models_cli = typer.Typer(no_args_is_help=True, help="list/pull/verify models")
app.add_typer(svc, name="services")
board_cli = typer.Typer(no_args_is_help=True, help="project boards (the Console's Projects tab)")
app.add_typer(models_cli, name="models")
app.add_typer(board_cli, name="board")
draw_cli = typer.Typer(no_args_is_help=True, help="drawing boards (the Console's Draw tab): read and draw on them, "
                                                   "e.g. from Claude Code")
app.add_typer(draw_cli, name="draw")
diagram_cli = typer.Typer(no_args_is_help=True, help="architecture diagrams in LAW's house style (ADR-0038): "
                                                     "render, check, judge")
app.add_typer(diagram_cli, name="diagram")
con = Console()
err = Console(stderr=True)


def _paths() -> LawPaths:
    return LawPaths.from_env()


def _server() -> str:
    env = os.environ.get("LAW_SERVER")
    if env:
        return env.rstrip("/")
    from law import registry
    reg = registry.load(_paths().registry_file)
    return f"http://127.0.0.1:{reg.ports.law_api}"


# ---- AI jobs --------------------------------------------------------------------------------
def _submit_and_wait(kind: str, payload: dict[str, Any], *, quiet: bool) -> dict[str, Any]:
    from law import client

    base = _server()
    try:
        job = client.submit(base, kind, payload, source="agent" if os.environ.get("LAW_AGENT") else "cli")
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if not quiet:
        err.print(f"[dim]job {job['id']} ({kind})[/]")

    def show(event: dict[str, Any]) -> None:
        name, data = event.get("event"), event.get("data", {})
        if quiet:
            return
        if name == "progress" and data.get("message"):
            err.print(f"[dim]  … {data['message']}[/]")
        elif name in {"failed", "dead"}:
            err.print(f"[red]  {name}: {data.get('error', '')}[/]")

    return client.wait(base, job["id"], show)


def _run_job(kind: str, payload: dict[str, Any], *, quiet: bool, field: str | None = None) -> None:
    job = _submit_and_wait(kind, payload, quiet=quiet)
    status = job.get("status")
    result = job.get("result") or {}
    if status != "done":
        err.print(f"[red]{status}: {job.get('error', 'no result')}[/]")
        raise typer.Exit(1)
    if field and field in result:
        con.print(result[field])
    elif "answer" in result:
        con.print(result["answer"])
    else:
        con.print_json(data=result)


@app.command()
def ask(prompt: Annotated[list[str], typer.Argument()], role: str = "assistant",
        quick: Annotated[bool, typer.Option("--quick", help="skip the review/revise loop")] = False,
        quiet: bool = False) -> None:
    """Ask a question (quality loop by default: draft, independent review, revise)."""
    _run_job("ask", {"prompt": " ".join(prompt), "role": role, "quality": not quick}, quiet=quiet)


@app.command()
def send(files: Annotated[list[Path] | None, typer.Argument(help="files to send (PDF, images, ...)")] = None,
         telegram: Annotated[bool, typer.Option("--telegram/--no-telegram", help="send to Tony's chat")] = True,
         email: Annotated[bool, typer.Option("--email", help="also email them (Mail.app)")] = False,
         to: Annotated[str | None, typer.Option("--to", help="email address (default: the report email)")] = None,
         subject: Annotated[str, typer.Option("--subject")] = "From LAW",
         message: Annotated[str, typer.Option("--message", "-m", help="caption / email text")] = "") -> None:
    """Send finished files to the owner: Telegram (default) and/or email. Prints what was sent; exit 1 if not."""
    from law import deliver

    paths = _paths()
    items = [f.expanduser().resolve() for f in files or []]
    if not items and not message:
        raise typer.BadParameter("give files to send, or a --message")
    if email and not items:
        raise typer.BadParameter("--email needs at least one file")
    try:
        if telegram:
            chats = deliver.to_telegram(paths.env_file, items, message)
            con.print(f"sent to Telegram ({chats} chat{'s' if chats != 1 else ''}): "
                      f"{', '.join(p.name for p in items) or 'message'}")
        if email:
            address = deliver.by_email(paths.env_file, paths.tmp, items, subject, message, to)
            con.print(f"emailed to {address}: {', '.join(p.name for p in items)}")
    except deliver.DeliveryError as exc:
        err.print(f"[red]not sent: {exc}[/]")
        raise typer.Exit(1) from exc


@app.command()
def tunnel(port: Annotated[str | None, typer.Argument(help="port number, or 'default' for the Console (8100)")] = None,
           off: Annotated[bool, typer.Option("--off", help="close this port (its address is kept for next time)")]
           = False) -> None:
    """Port forwarding without VS Code (LAW's private dev tunnel). No port: list the ports and their addresses."""
    from law import tunnel as tun

    t = tun.Tunnel(_paths())
    try:
        if port is None:
            con.print(tun.describe(t.status()))
            return
        number = tun.parse_port(port)
        if off:
            entry = t.load()["ports"].get(str(number))
            if not entry:
                raise tun.TunnelError(f"port {number} is not set up")
            hours = entry.get("hours")
            t.set_port(number, on=False, public=bool(entry.get("public")),
                       hours=float(hours) if hours is not None else None)
            t.apply()
            con.print(f"port {number} closed")
            return
        fwd = t.forward(number)
    except tun.TunnelError as exc:
        err.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc
    con.print(f"port {fwd.port} {'was already forwarded' if fwd.already else 'forwarded'}: {fwd.url}")


@app.command()
def agent(role: str, task: Annotated[list[str], typer.Argument()],
          directory: Annotated[str | None, typer.Option("--dir")] = None, quiet: bool = False) -> None:
    """Run a role as a coding/operating agent (OpenCode) in a directory."""
    payload: dict[str, Any] = {"prompt": " ".join(task), "role": role}
    if directory:
        payload["dir"] = directory
    _run_job("task", payload, quiet=quiet)


@app.command()
def qa(project: str, quiet: bool = False) -> None:
    """QA tests a project's running product now (black box, ADR-0018) and lists the open bugs."""
    _run_job("project_qa", {"project": project}, quiet=quiet)


@app.command()
def adopt(folder: Path) -> None:
    """Add a project an agent scaffolded by hand (.law/project.json) to the Console, waiting for the owner's go."""
    from law import projects

    project = projects.Projects(LawPaths.from_env()).adopt(folder.expanduser().resolve())
    con.print(f"{project.name} is on the board ({project.state}): {project.dir}")


@app.command()
def bugfix(project: str, bug: Annotated[list[str] | None, typer.Argument()] = None, quiet: bool = False) -> None:
    """Report a bug (or, with no text, take every open one): the coder fixes it and QA retests the product."""
    from law import bugs, projects

    found = projects.Projects(LawPaths.from_env()).get(project)
    if bug:
        logged = bugs.add(Path(found.dir), " ".join(bug), reporter="owner")
        err.print(f"[dim]{logged.id} logged in {found.dir}/.law/BUGS.md[/]")
    _run_job("project_bugfix", {"project": found.id}, quiet=quiet)


@app.command()
def code(task: Annotated[list[str], typer.Argument()],
         directory: Annotated[str | None, typer.Option("--dir")] = None, quiet: bool = False) -> None:
    """Shortcut for `law agent coder`."""
    payload: dict[str, Any] = {"prompt": " ".join(task), "role": "coder"}
    if directory:
        payload["dir"] = directory
    _run_job("task", payload, quiet=quiet)


@app.command()
def image(prompt: Annotated[list[str], typer.Argument()], quiet: bool = False) -> None:
    """Generate an image."""
    _run_job("image", {"prompt": " ".join(prompt)}, quiet=quiet, field="image")


@app.command()
def edit(image_path: str, prompt: Annotated[list[str], typer.Argument()], quiet: bool = False) -> None:
    """Edit an image from an instruction."""
    _run_job("edit", {"image": image_path, "prompt": " ".join(prompt)}, quiet=quiet, field="image")


@app.command()
def tts(text: Annotated[list[str], typer.Argument()], voice: str | None = None, quiet: bool = False) -> None:
    """Speak text to a wav file."""
    payload: dict[str, Any] = {"text": " ".join(text)}
    if voice:
        payload["voice"] = voice
    _run_job("tts", payload, quiet=quiet, field="audio")


@app.command()
def stt(audio: str, quiet: bool = False) -> None:
    """Transcribe an audio file."""
    _run_job("stt", {"audio": audio}, quiet=quiet, field="text")


@app.command()
def song(prompt: Annotated[list[str], typer.Argument()], duration: int = 60, quiet: bool = False) -> None:
    """Make a song from a theme, genre/vibe and duration; lyrics are written unless given after 'lyrics:'."""
    _run_job("song", {"prompt": " ".join(prompt), "duration": duration}, quiet=quiet, field="audio")


@app.command()
def film(prompt: Annotated[list[str], typer.Argument()], duration: int = 20, quiet: bool = False) -> None:
    """Make a short film: shots planned from the request (or a 'script:' section), rendered, scored and cut."""
    _run_job("film", {"prompt": " ".join(prompt), "duration": duration}, quiet=quiet, field="video")


@app.command()
def proposal(prompt: Annotated[list[str], typer.Argument()],
             project: Annotated[str | None, typer.Option(help="Prototype project folder")] = None,
             quiet: bool = False) -> None:
    """Research and write a consultant-grade proposal, review it independently, and email the PDF to you."""
    payload: dict[str, Any] = {"prompt": " ".join(prompt)}
    if project:
        payload["dir"] = str(Path(project).expanduser())
    _run_job("proposal", payload, quiet=quiet, field="pdf")


@app.command()
def music(prompt: Annotated[list[str], typer.Argument()], duration: int = 30, quiet: bool = False) -> None:
    """Render music exactly as described (no lyric writing); see `law song` for full songs."""
    _run_job("music", {"caption": " ".join(prompt), "duration": duration}, quiet=quiet, field="audio")


@app.command()
def video(prompt: Annotated[list[str], typer.Argument()],
          image_path: Annotated[str | None, typer.Option("--image")] = None,
          seconds: Annotated[int, typer.Option("--seconds", help="clip length at 16 fps")] = 5,
          quiet: bool = False) -> None:
    """Generate a video from text, or animate an image with --image."""
    payload: dict[str, Any] = {"prompt": " ".join(prompt), "frames": max(17, seconds * 16 + 1)}
    kind = "video"
    if image_path:
        payload["image"] = image_path
        kind = "animate"
    _run_job(kind, payload, quiet=quiet, field="video")


@app.command()
def search(query: Annotated[list[str], typer.Argument()], quiet: bool = False) -> None:
    """Web search via SearXNG."""
    words = " ".join(query).strip()
    if not words:
        raise typer.BadParameter("give the words to search for, e.g. law search postgres isolation levels")
    _run_job("search", {"query": words}, quiet=quiet)


@app.command()
def browse(url: str, find: Annotated[str, typer.Option(help="words to look for; prints the passages around them")] = ""
           ) -> None:
    """Read a page as text; a refused, failing or script-built page is opened in a headless browser."""
    import asyncio

    from law import web

    out = asyncio.run(web.fetch(url, find))
    con.print(out, markup=False, highlight=False)
    if out.startswith("error:"):
        raise typer.Exit(1)


@app.command()
def crawl(url: str, find: Annotated[str, typer.Option(help="words the page you need contains")],
          pages: Annotated[int, typer.Option(help="most pages to read")] = 12) -> None:
    """Follow a site's own links from URL in a headless browser and print the passages that mention FIND."""
    import asyncio

    from law import browser

    out = asyncio.run(browser.crawl(url, find, pages))
    con.print(out, markup=False, highlight=False)
    if out.startswith("error:"):
        raise typer.Exit(1)


@app.command()
def jobs(limit: int = 20) -> None:
    """Recent jobs."""
    data = httpx.get(f"{_server()}/jobs", params={"limit": limit}, timeout=10).json()
    table = Table("id", "kind", "status", "source", "created")
    for j in data:
        import datetime as dt
        when = dt.datetime.fromtimestamp(j["created"]).strftime("%H:%M:%S")
        table.add_row(j["id"], j["kind"], j["status"], j["source"], when)
    con.print(table)


@app.command()
def cancel(job_id: str) -> None:
    """Cancel a job."""
    r = httpx.post(f"{_server()}/jobs/{job_id}/cancel", timeout=10)
    if r.status_code != 200:  # an unknown or finished job: say so and fail, so a script notices
        con.print(f"[red]{r.json().get('detail', r.text)}[/red]")
        raise typer.Exit(1)
    con.print(r.json())


@app.command()
def retry(job_id: str) -> None:
    """Run a failed or stuck pipeline again from the stage that failed (earlier results are kept)."""
    r = httpx.post(f"{_server()}/jobs/{job_id}/retry", timeout=10)
    if r.status_code != 200:
        con.print(f"[red]{r.json().get('detail', r.text)}[/red]")
        raise typer.Exit(1)
    con.print(f"retrying {job_id} from stage {int(r.json()['stage']) + 1}: {r.json()['kind']}")


@board_cli.command("show")
def board_show(project: str) -> None:
    """A project's tickets by column."""
    r = httpx.get(f"{_server()}/board/{project}", timeout=30)
    if r.status_code != 200:
        err.print(f"[red]{r.json().get('detail', r.text)}[/red]")
        raise typer.Exit(1)
    data = r.json()
    for col in data["columns"]:
        rows = [t for t in data["tickets"] if t["column"] == col["id"]]
        con.print(f"[bold]{col['label']}[/bold] ({len(rows)})")
        for t in rows:
            con.print(f"  {t['id']:<22} {t['title'][:80]}" + (f"  [dim]{t['state']}[/dim]" if t["state"] else ""))


@board_cli.command("note")
def board_note(project: str, text: Annotated[list[str], typer.Argument()],
               ticket: Annotated[str | None, typer.Option(help="e.g. P-17 (default: the ticket in progress)")] = None,
               author: Annotated[str, typer.Option(help="who wrote it")] = "owner",
               at: Annotated[str | None, typer.Option(help="when it was written, 'YYYY-MM-DD HH:MM' (default: now)")]
               = None,
               to_agent: Annotated[bool, typer.Option("--to-agent", help="also tell the agent working on it")]
               = False) -> None:
    """Add a note to a ticket on a project's board."""
    import datetime as dt

    when = dt.datetime.strptime(at, "%Y-%m-%d %H:%M").timestamp() if at else None
    body = {"text": " ".join(text), "ticket": ticket, "author": author, "at": when, "to_agent": to_agent}
    r = httpx.post(f"{_server()}/board/{project}/notes", json=body, timeout=30)
    if r.status_code != 200:
        err.print(f"[red]{r.json().get('detail', r.text)}[/red]")
        raise typer.Exit(1)
    con.print(f"noted on {project} {ticket or '(the ticket in progress)'}: {r.json()['id']}")


# ---- drawing boards (`law draw`: lets Claude Code, or a script, draw with the owner; ADR-0037) ----------------------
def _draw(method: str, path: str, body: Any = None) -> Any:
    try:
        r = httpx.request(method, f"{_server()}/draw{path}", json=body, timeout=60)
    except httpx.HTTPError as exc:
        err.print(f"[red]the LAW API is not reachable: {exc}[/red]")
        raise typer.Exit(1) from exc
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        err.print(f"[red]{detail}[/red]")
        raise typer.Exit(1)
    return r.json()


def _draw_board(name: str) -> dict[str, Any]:
    """A board by id or by name (case ignored)."""
    boards: list[dict[str, Any]] = _draw("GET", "/boards")["boards"]
    for b in boards:
        if name in (b["id"], b["name"]) or name.casefold() == b["name"].casefold():
            return b
    err.print(f"[red]no board {name!r}; boards: {', '.join(b['name'] for b in boards) or 'none'}[/red]")
    raise typer.Exit(1)


@diagram_cli.command("guide")
def diagram_guide() -> None:
    """How to write an architecture diagram spec (for agents and people)."""
    from law.diagram import GUIDE

    print(GUIDE)


@diagram_cli.command("render")
def diagram_render(specs: Annotated[list[Path], typer.Argument(help="diagrams/<name>.arch.yaml (or .json)")],
                   out: Annotated[Path | None, typer.Option("--out", help="folder for the .svg and .png "
                                                                           "(default: beside the spec)")] = None,
                   no_png: Annotated[bool, typer.Option("--no-png", help="SVG only (no browser)")] = False) -> None:
    """Draw each spec as <name>.svg and <name>.png and check it. Exit 1 when any check fails; fix the spec
    (shorter names, fewer parts, other groups or direction) and run it again."""
    from law import diagram

    failed = False
    for spec in specs:
        try:
            files, problems = diagram.render_file(spec, out, png=not no_png)
        except (ValueError, RuntimeError, OSError) as exc:
            err.print(f"[red]{spec}: {exc}[/red]")
            failed = True
            continue
        con.print(f"{spec} -> {', '.join(str(f) for f in files)}")
        for p in problems:
            err.print(f"[yellow]  {p}[/yellow]")
        failed = failed or bool(problems)
    if failed:
        raise typer.Exit(1)


@diagram_cli.command("judge")
def diagram_judge(spec: Annotated[Path, typer.Argument(help="the .arch.yaml it was drawn from")],
                  png: Annotated[Path | None, typer.Option("--png", help="the rendered picture "
                                                                          "(default: <name>.png beside the spec)")]
                  = None) -> None:
    """The independent verdict (diagram_reviewer role) on a rendered diagram; exit 1 below the bar."""
    from law.diagram import judge, load

    picture = png or spec.with_name(spec.name.removesuffix(".yaml").removesuffix(".json")
                                    .removesuffix(".arch") + ".png")
    if not picture.exists():
        err.print(f"[red]no picture at {picture}: run `law diagram render {spec}` first[/red]")
        raise typer.Exit(1)
    verdict = judge.judge(_server(), picture, load(spec))
    con.print(" ".join(f"{c} {verdict.scores[c]}" for c in judge.CRITERIA) + f"  — {verdict.summary}")
    for p in verdict.problems:
        con.print(f"  - {p}")
    if not verdict.passed:
        raise typer.Exit(1)


@diagram_cli.command("eval")
def diagram_eval(folder: Annotated[Path, typer.Argument(help="a folder of .arch.yaml cases")] = Path("evals/diagrams"),
                 out: Annotated[Path | None, typer.Option("--out")] = None) -> None:
    """Render, check and judge every case; writes results.json and report.md (default ~/LAW/outputs/evals/)."""
    import datetime

    from law.diagram import judge
    from law.paths import LawPaths

    cases = judge.cases_in(folder)
    if not cases:
        err.print(f"[red]no .arch.yaml cases in {folder}[/red]")
        raise typer.Exit(1)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    target = out or LawPaths.from_env().outputs / "evals" / f"diagrams-{stamp}"
    results = judge.run(_server(), cases, target)
    con.print(judge.report(results))
    con.print(f"[dim]{target}[/dim]")
    if not all(r.passed for r in results):
        raise typer.Exit(1)


@draw_cli.command("list")
def draw_list() -> None:
    """The boards, with their links (open them on the Mac or the iPad to watch the drawing live)."""
    for b in _draw("GET", "/boards")["boards"]:
        links = _draw("GET", f"/boards/{b['id']}/links")
        con.print(f"{b['name']}  [dim]{b['id']}  {links['http']}[/dim]")


@draw_cli.command("new")
def draw_new(name: Annotated[list[str], typer.Argument()]) -> None:
    """Make a new board and print its link."""
    b = _draw("POST", "/boards", {"name": " ".join(name)})
    con.print(f"{b['name']}  [dim]{b['id']}  {_draw('GET', f'/boards/{b['id']}/links')['http']}[/dim]")


@draw_cli.command("show")
def draw_show(board: str,
              as_json: Annotated[bool, typer.Option("--json", help="full shapes with versions, for `law draw apply`")]
              = False) -> None:
    """What is on a board now: every shape with its id, kind, page position, size and text."""
    import json

    b = _draw_board(board)
    shapes: list[dict[str, Any]] = _draw("GET", f"/boards/{b['id']}/shapes")["shapes"]
    if as_json:
        con.print_json(json.dumps({"board": b["id"], "shapes": shapes}))
        return
    con.print(f"[bold]{b['name']}[/bold] ({len(shapes)} shapes; x grows right, y grows down)")
    for s in shapes:
        size = f" {s['w']:.0f}x{s['h']:.0f}" if "w" in s and "h" in s else ""
        link = f" {s.get('from', '?')} -> {s.get('to', '?')}" if s["kind"] == "arrow" else ""
        text = " ".join(str(s.get("text", "")).split())[:80]
        con.print(f"  {s['id']}  {s['kind']} at {s['x']:.0f},{s['y']:.0f}{size}{link}"
                  + (f"  \"{text}\"" if text else "") + ("  [dim](ai)[/dim]" if s.get("by") == "ai" else ""))


@draw_cli.command("apply")
def draw_apply(board: str,
               file: Annotated[str, typer.Argument(help="JSON file with {\"actions\": [...]} (- reads stdin)")] = "-",
               ) -> None:
    """Draw one turn of board-AI actions (create, connect, update, move, label, delete) on a live board.

    Actions are checked like the board AI's (at most 60 a turn); x/y are page coordinates; `create` takes
    "in": "<frame id or ref>" to put a shape inside a frame. Pass "seen" from `law draw show --json` to leave
    alone any shape the owner changed since. Everyone with the board open sees the turn at once.
    """
    import json
    import sys

    raw = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"not JSON: {exc}") from exc
    body = data if isinstance(data, dict) else {"actions": data}
    b = _draw_board(board)
    out = _draw("POST", f"/boards/{b['id']}/actions", body)
    con.print(f"drew {out['applied']} change(s) on {b['name']}" + (f" (turn {out['turn']})" if out.get("turn") else ""))
    for s in out.get("skipped", []):
        err.print(f"[yellow]  skipped {s['action'].get('op')}: {s['reason']}[/yellow]")
    for r in out.get("rejected", []):
        err.print(f"[yellow]  rejected {r['action'].get('op', '?')}: {r['reason']}[/yellow]")


@draw_cli.command("undo")
def draw_undo(board: str) -> None:
    """Take back the last turn drawn with `law draw apply` (shapes the owner changed since are kept)."""
    b = _draw_board(board)
    out = _draw("POST", f"/boards/{b['id']}/undo")
    con.print(f"undid turn {out['turn']} on {b['name']}: {out['undone']} change(s) taken back"
              + (f", {out['kept']} kept because the owner changed them" if out["kept"] else ""))


@app.command("api")
def api_cmd(name: Annotated[str, typer.Argument(help="Java: StompSession · Go: http.Client · TypeScript: "
                                                      "@angular/core:signal or HttpClient · Swift: NavigationStack · "
                                                      "Monkey C: WatchUi.View")],
            member: Annotated[str | None, typer.Argument(help="only members mentioning this, e.g. subscribe")] = None,
            directory: Annotated[Path, typer.Option("--dir", help="project directory")] = Path(),
            lang: Annotated[str | None, typer.Option(
                "--lang", help="java, go, ts, swift or monkeyc (default: detected)")] = None) -> None:
    """Real public API of a library symbol for this project's exact dependency versions (signatures, or the
    closest real names when it does not exist). Use it instead of guessing an API or digging in packages."""
    from law import apilookup

    try:
        print(apilookup.lookup(name, member, start=directory, lang=lang, java_home=os.environ.get("JAVA_HOME")))
    except apilookup.ApiLookupError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc


# ---- platform -------------------------------------------------------------------------------
@app.command()
def version() -> None:
    """Show the version."""
    con.print(f"law {__version__}")


@app.command()
def serve() -> None:
    """Run the job API (used by the com.law6.api service)."""
    from law.api import serve as serve_api
    serve_api(_paths())


@app.command()
def public() -> None:
    """Run the read-only Console for port forwarding (used by the com.law6.public service)."""
    from law.public_console import serve_public
    serve_public(_paths())


@app.command()
def worker() -> None:
    """Run the job worker (used by the com.law6.worker service)."""
    from law.worker_main import main
    main(_paths())


@app.command()
def telegram() -> None:
    """Run the Telegram bot (used by the com.law6.telegram service)."""
    from law.telegram_bot import main
    main(_paths())


@app.command("eval")
def eval_cmd(only: Annotated[str | None, typer.Option("--only", help="case ids or domains, comma-separated")] = None
             ) -> None:
    """Run the golden evaluation set through the real product and print a scored report."""
    from law.evals import markdown, run_suite
    paths = _paths()
    golden = paths.trained / "evals" / "golden.yaml"
    if not golden.is_file():  # evaluation sets are kept on the maintainer's Mac, not in the public repo
        err.print(f"[red]no golden set at {golden}: put your evaluation cases there to run `law eval`[/red]")
        raise typer.Exit(1)
    results = run_suite(golden, _server(),
                        paths.outputs / "test-artifacts" / "evals", set(only.split(",")) if only else None)
    con.print(markdown(results))
    raise typer.Exit(0 if all(r.passed for r in results) else 1)


@app.command("mcp-mac")
def mcp_mac() -> None:
    """Run the Mac app-control MCP server over stdio (started by OpenCode for the operator role)."""
    from law.mcp_mac import main
    main()


@app.command()
def install(dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
            secrets_file: Annotated[str | None, typer.Option("--secrets")] = None,
            profile: str = "full",
            only: Annotated[str | None, typer.Option("--only", help="comma-separated step names")] = None) -> None:
    """Install or update LAW to match the registry (safe to run repeatedly)."""
    from law import registry, secrets
    from law.install.engine import LockedError, run
    from law.install.steps import Ctx, default_steps
    paths = _paths()
    imported = secrets.read(Path(secrets_file)) if secrets_file else None
    ctx = Ctx(paths, registry.load(paths.registry_file), __import__("law.sysapi", fromlist=["SysAPI"]).SysAPI(),
              interactive=not dry_run, imported_secrets=imported, profile=profile)
    try:
        report = run(paths, default_steps(ctx), dry_run=dry_run, console=con,
                     only=set(only.split(",")) if only else None)
    except LockedError as exc:
        err.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc
    con.print(f"\n[bold]{'would change' if dry_run else 'changed'} {report.changes} item(s); "
              f"{'ok' if report.ok else 'problems remain'}[/]")
    raise typer.Exit(0 if report.ok else 1)


@app.command()
def doctor() -> None:
    """Check that everything is healthy and print the LAN URLs."""
    from law.doctor import run_doctor
    raise typer.Exit(0 if run_doctor(_paths(), con) else 1)


@app.command()
def status() -> None:
    """Short status line."""
    try:
        h = httpx.get(f"{_server()}/healthz", timeout=5).json()
        con.print(f"api [green]up[/]  queued={h.get('queued')} running={h.get('running')}")
    except (httpx.HTTPError, OSError):
        con.print("api [red]down[/]")


def _svc_label(name: str) -> str:
    from law import registry
    reg = registry.load(_paths().registry_file)
    svc_def = reg.services.get(name)
    if not svc_def or not svc_def.label:
        raise typer.BadParameter(f"unknown service {name!r}")
    return svc_def.label


@svc.command("restart")
def svc_restart(name: str) -> None:
    """Restart a service."""
    from law.sysapi import SysAPI
    SysAPI().launchd_kickstart(_svc_label(name))
    con.print(f"restarted {name}")


@svc.command("logs")
def svc_logs(name: str, lines: int = 40) -> None:
    """Tail a service log."""
    log = _paths().logs / f"{name}.log"
    if not log.exists():
        err.print(f"no log at {log}")
        raise typer.Exit(1)
    con.print(log.read_text()[-8000:])


@models_cli.command("list")
def models_list() -> None:
    """List registry models and whether they are downloaded."""
    from law import registry
    paths = _paths()
    reg = registry.load(paths.registry_file)
    table = Table("id", "lane", "disk", "present")
    for m in reg.llm_models:
        present = (paths.llm_models / m.id / ".law-complete").exists()
        table.add_row(m.id, m.lane, f"{m.disk_gb} GB", "[green]yes[/]" if present else "[red]no[/]")
    con.print(table)


secrets_cli = typer.Typer(no_args_is_help=True, help="set/export your Telegram and Hugging Face tokens")
app.add_typer(secrets_cli, name="secrets")


@app.command()
def save(commit: Annotated[bool, typer.Option("--commit/--no-commit")] = True) -> None:
    """Export Open WebUI presets, prompts, tools and knowledge definitions into the repo (secret-scanned)."""
    import subprocess

    from law import privacy, registry
    from law.state_sync import OpenWebUI, StateError
    from law.state_sync import save as do_save
    p = _paths()
    reg = registry.load(p.registry_file)
    target = p.repo / "settings" / "openwebui"
    try:
        files = do_save(OpenWebUI(f"http://127.0.0.1:{reg.ports.open_webui}"), target, p.tmp / "openwebui-export",
                        scrub=lambda text: privacy.scrub(text, p), config=privacy.gitleaks_config(p.repo))
    except StateError as exc:
        con.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    con.print(f"saved {len(files)} files to {target}")
    if commit:
        subprocess.run(["git", "-C", str(p.repo), "add", str(target)], check=True)
        if subprocess.run(["git", "-C", str(p.repo), "diff", "--cached", "--quiet", "--", str(target)]).returncode:
            subprocess.run(["git", "-C", str(p.repo), "commit", "-m", "state: save Open WebUI settings", "--",
                            str(target)], check=True)
            con.print("committed (not pushed)")
        else:
            con.print("no changes to commit")


@app.command("restore-state")
def restore_state() -> None:
    """Add the repo's saved Open WebUI presets, prompts, tools and knowledge bases that are missing here."""
    from law import registry
    from law.state_sync import OpenWebUI, load
    p = _paths()
    reg = registry.load(p.registry_file)
    added = OpenWebUI(f"http://127.0.0.1:{reg.ports.open_webui}").restore(load(p.repo / "settings" / "openwebui"))
    con.print(", ".join(f"{k}: {v} added" for k, v in added.items()))


@app.command()
def reclaim(dry_run: Annotated[bool, typer.Option("--dry-run")] = False) -> None:
    """Free disk space: unused model caches, old trash/logs/temp files, tool caches, and job history and agent
    conversations older than the retention settings (settings/registry.yaml, or Console -> Storage)."""
    import asyncio

    from law import registry
    from law.ops import reclaim as do_reclaim
    from law.sysapi import SysAPI
    paths = _paths()
    keep = registry.load(paths.registry_file).retention
    do_reclaim(paths, SysAPI(), con, dry_run=dry_run, trash_days=keep.trash_days, log_days=keep.logs_days)
    if dry_run:
        return
    from law.api import redis_url
    from law.queue.store import JobStore
    from law.worker_main import prune_once

    async def prune() -> tuple[int, int]:
        store = JobStore.connect(redis_url(registry.load(paths.registry_file)))
        try:
            return await prune_once(paths, store)
        finally:
            await store.close()

    jobs, sessions = asyncio.run(prune())
    con.print(f"history: removed {jobs} jobs older than {keep.jobs_days} days and {sessions} agent conversations "
              f"older than {keep.agent_sessions_days} days")


@app.command()
def uninstall(system: Annotated[bool, typer.Option("--system", help="also remove the ~/.zprofile block")] = False,
              yes: Annotated[bool, typer.Option("--yes")] = False) -> None:
    """Stop and remove LAW services and containers (data in ~/LAW is kept)."""
    from law.ops import uninstall as do_uninstall
    from law.sysapi import SysAPI
    if not yes and not typer.confirm("Stop and remove all LAW services?"):
        raise typer.Exit(1)
    do_uninstall(_paths(), SysAPI(), con, system=system)


@secrets_cli.command("set")
def secrets_set_cmd(key: str, value: str) -> None:
    """Set LAW_TELEGRAM_TOKEN, LAW_TELEGRAM_USER_IDS or HF_TOKEN, then run `law install` to apply."""
    from law.ops import secrets_set
    try:
        secrets_set(_paths(), key, value)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    con.print(f"{key} saved to ~/LAW/state/.env; run `law install` to apply")


@secrets_cli.command("export")
def secrets_export_cmd(dest: Path) -> None:
    """Write your user-provided tokens to a file to keep in a password manager (for a fresh Mac)."""
    from law.ops import secrets_export
    secrets_export(_paths(), dest)
    con.print(f"wrote {dest} (mode 600). Keep it private; reinstall with ./install.sh --secrets {dest}")


if __name__ == "__main__":
    app()
