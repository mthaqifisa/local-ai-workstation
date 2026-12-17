"""HTTP routes of the Draw tab under /draw (the board server forwards the board page's /law/* here)."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import functools
import io
import json
import subprocess
import time
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
import segno
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from law import registry, secrets
from law.draw import actions, keyfetch, licence, providers, render, storage
from law.draw.autosave import Coalescer
from law.paths import LawPaths, display
from law.queue.jobs import Job


class NewBoard(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class BoardPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    dismiss_warning: bool = False
    ai: providers.ProviderId | None = None


class AiSetup(BaseModel):
    """A cloud provider's setup, entered only when the owner chooses that provider. Omitted fields stay."""

    key: str | None = Field(default=None, max_length=4096)
    model: str | None = Field(default=None, max_length=200)
    custom_url: str | None = Field(default=None, max_length=1024, pattern=r"^(https?://\S+)?$")


MAX_IMAGE_BYTES = 8 * 1024 * 1024


class TurnRequest(BaseModel):
    words: str = Field(default="", max_length=8000)
    shapes: list[dict[str, Any]] = Field(default_factory=list, max_length=5000)
    history: list[dict[str, str]] = Field(default_factory=list, max_length=40)
    image: str | None = Field(default=None, max_length=MAX_IMAGE_BYTES * 4 // 3 + 4)  # PNG, base64
    page: str = Field(default="", max_length=200)  # the page the owner is on (shapes are its shapes)
    pages: list[dict[str, Any]] = Field(default_factory=list, max_length=60)  # the other pages: {name, shapes}


class StartProject(BaseModel):
    """The brief the owner approved, and the board as pictures for the project's docs/design/."""

    brief: str = Field(min_length=1, max_length=40_000)
    mode: Literal["project", "code"] = "project"
    png: str = Field(default="", max_length=MAX_IMAGE_BYTES * 4 // 3 + 4)  # base64
    svg: str = Field(default="", max_length=MAX_IMAGE_BYTES)


MAX_VOICE_BYTES = 16 * 1024 * 1024  # 16 kHz mono 16-bit WAV: about 8 minutes


class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class KeyRequest(BaseModel):
    host: str = Field(min_length=1, max_length=253, pattern=r"^[A-Za-z0-9.-]+$")
    reason: Literal["missing", "trial-ending", "owner"] = "missing"


class LicenceKey(BaseModel):
    key: str | None = Field(default=None, max_length=4096)  # None or empty: remove the key


def licence_state(stored: str | None) -> dict[str, Any]:
    """What the Console shows about the tldraw keys: whether there is one, and the addresses they cover."""
    return {"tldraw_license_key": bool(licence.keys_of(stored)), "tldraw_license_hosts": licence.covered(stored)}


@functools.cache
def lan_host() -> str:
    """This Mac's Bonjour name (<name>.local), so a link works from the iPad; 'localhost' if macOS has none."""
    try:
        out = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=5,
                             check=False).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    return f"{out}.local" if out else "localhost"


def board_links(paths: LawPaths, board_id: str) -> dict[str, str]:
    """The board's address on the LAN: plain HTTP, and HTTPS (needed for the iPad mic, ADR-0037)."""
    ports = registry.load(paths.registry_file).ports
    host = lan_host()
    return {"http": f"http://{host}:{ports.board}/b/{board_id}", "https": f"https://{host}:{ports.board_tls}/b/{board_id}",
            "ca": f"http://{host}:{ports.board}/law/ca.crt"}


class DrawActions(BaseModel):
    """A turn drawn from outside the page (`law draw apply`, used by Claude Code): the board AI's actions."""

    say: str = Field(default="", max_length=4000)
    actions: list[dict[str, Any]] = Field(max_length=actions.MAX_ACTIONS * 2)
    seen: dict[str, str] | None = Field(default=None, description="shape id -> version from `law draw show`")


class FolderChoice(BaseModel):
    preset: storage.Preset
    path: str | None = Field(default=None, max_length=1024)
    create: bool = False
    move: bool = False


def mount(app: FastAPI, paths: LawPaths, boards: storage.Boards | None = None) -> storage.Boards:
    """Add the /draw routes. Returns the board store (tests reach into it)."""
    store = boards or storage.Boards(paths)

    async def write(board_id: str, doc: Any) -> None:
        await asyncio.to_thread(store.write, board_id, doc)

    saver = Coalescer(write)
    app.state.draw_saver = saver
    router = APIRouter(prefix="/draw")

    def _board(board_id: str) -> storage.Board:
        try:
            return store.get(board_id)
        except KeyError as exc:
            raise HTTPException(404, f"no board {board_id}") from exc

    @router.get("/config")
    def config() -> dict[str, Any]:
        """What the board page needs at load: the owner's tldraw licence keys, if they entered any (ADR-0037). The page
        uses the one that covers the address it is opened on."""
        keys = licence.keys_of(secrets.read(paths.env_file).get(licence.ENV_NAME))
        return {"licenseKeys": keys} if keys else {}

    @router.get("/boards")
    def list_boards() -> dict[str, Any]:
        folder = store.folder()
        return {"folder": display(folder, paths.user_home), "preset": storage.preset_of(paths, folder),
                "boards": [store.show(b) for b in store.list()]}

    @router.post("/boards", status_code=201)
    def create_board(body: NewBoard) -> dict[str, Any]:
        return store.show(store.create(body.name))

    @router.get("/boards/{board_id}")
    def get_board(board_id: str) -> dict[str, Any]:
        return store.show(_board(board_id))

    @router.patch("/boards/{board_id}")
    def patch_board(board_id: str, body: BoardPatch) -> dict[str, Any]:
        _board(board_id)
        if body.ai is not None and providers.SPECS[body.ai].cloud and not ai_ready(body.ai):
            raise HTTPException(409, f"set up {providers.SPECS[body.ai].label} first (key and model)")
        board = store.rename(board_id, body.name) if body.name else store.get(board_id)
        if body.dismiss_warning:
            board = store.update(board_id, outside_change=None)
        if body.ai is not None:
            board = store.update(board_id, ai=body.ai)
        return store.show(board)

    # ---- the board AI ------------------------------------------------------
    def ai_ready(provider: providers.ProviderId) -> bool:
        spec = providers.SPECS[provider]
        if not spec.cloud:
            return True
        settings = store.ai_settings()
        has_model = bool(settings.models.get(provider) or spec.suggested_model)
        has_url = provider != "custom" or bool(settings.custom_url)
        return bool(providers.key_for(paths, provider)) and has_model and has_url

    def ai_view() -> dict[str, Any]:
        settings = store.ai_settings()
        env = secrets.read(paths.env_file)
        rows = []
        for pid, spec in providers.SPECS.items():
            key = env.get(spec.key_name) if spec.key_name else None
            row: dict[str, Any] = {"id": pid, "label": spec.label, "cloud": spec.cloud, "ready": ai_ready(pid),
                                   "key": providers.mask(key) if key else None,
                                   "model": settings.models.get(pid) or spec.suggested_model,
                                   "key_page": spec.key_page}
            if not row["ready"]:
                row["setup"] = providers.setup_steps(pid)
            if pid == "custom":
                row["custom_url"] = settings.custom_url
            rows.append(row)
        return {"providers": rows}

    @router.get("/ai")
    def get_ai() -> dict[str, Any]:
        """The AI choices. Local needs nothing; a cloud provider is set up only when the owner picks it."""
        return ai_view()

    @router.put("/ai/{provider}")
    async def setup_ai(provider: providers.ProviderId, body: AiSetup) -> dict[str, Any]:
        spec = providers.SPECS[provider]
        if not spec.cloud:
            raise HTTPException(400, "the local AI needs no setup")
        if body.custom_url is not None and provider != "custom":
            raise HTTPException(400, "only the custom provider takes a URL")
        key = (body.key or "").strip() or providers.key_for(paths, provider)
        base = (body.custom_url or store.ai_settings().custom_url) if provider == "custom" else spec.base_url
        models: list[str] = []
        if body.key is not None and key and base:  # a new key is checked against the provider before it is kept
            try:
                models = await providers.list_models(base, key, spec.label)
            except providers.ProviderError as exc:
                raise HTTPException(400 if exc.kind in ("auth", "bad_model") else 502, str(exc)) from exc
        model = (body.model or "").strip()
        if model and models and model not in models:
            raise HTTPException(400, f"{spec.label} does not offer {model} to this key")
        if body.key is not None:
            await asyncio.to_thread(providers.set_key, paths, provider, body.key)
        if body.model is not None or body.custom_url is not None:
            await asyncio.to_thread(store.set_ai, provider=provider if body.model is not None else None,
                                    model=body.model, custom_url=body.custom_url)
        return {**ai_view(), "models": models}

    @router.delete("/ai/{provider}")
    def forget_ai(provider: providers.ProviderId) -> dict[str, Any]:
        """Remove a cloud provider's key and model; its boards go back to the local AI."""
        if not providers.SPECS[provider].cloud:
            raise HTTPException(400, "the local AI cannot be removed")
        providers.set_key(paths, provider, None)
        store.set_ai(provider=provider, model="", custom_url="" if provider == "custom" else None)
        for board in store.list():
            if board.ai == provider:
                store.update(board.id, ai="local")
        return ai_view()

    async def save_png(b64: str | None) -> Path | None:
        """The board screenshot for the AI, in LAW's tmp folder (the job deletes it after reading)."""
        if not b64:
            return None
        try:
            png = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(400, "the board image is not base64") from exc
        if not png.startswith(b"\x89PNG") or len(png) > MAX_IMAGE_BYTES:
            raise HTTPException(400, "the board image must be a PNG under 8 MB")
        paths.tmp.mkdir(parents=True, exist_ok=True)
        image_path = paths.tmp / f"draw-{uuid.uuid4().hex}.png"
        await asyncio.to_thread(image_path.write_bytes, png)
        return image_path

    @router.post("/boards/{board_id}/turn", status_code=202)
    async def start_turn(request: Request, board_id: str, body: TurnRequest) -> dict[str, Any]:
        """One AI turn on this board, queued as a `draw_turn` job; poll /draw/turns/{job}."""
        board = _board(board_id)
        if not ai_ready(board.ai):
            raise HTTPException(409, f"set up {providers.SPECS[board.ai].label} first")
        image_path = await save_png(body.image)
        job = Job(kind="draw_turn", source="draw", payload={
            "board": board_id, "provider": board.ai, "words": body.words, "shapes": body.shapes,
            "history": body.history, "image": str(image_path) if image_path else None,
            "page": body.page, "pages": body.pages})
        job = await request.app.state.store.submit(request.app.state.resolve(job))
        return {"job": job.id, "provider": board.ai, "cloud": providers.SPECS[board.ai].cloud}

    # ---- voice: push-to-talk in (Whisper), replies out (Kokoro); both local, both existing jobs ----------------
    @router.post("/boards/{board_id}/listen", status_code=202)
    async def listen(request: Request, board_id: str) -> dict[str, Any]:
        """A push-to-talk recording (16 kHz mono WAV from the board page), transcribed by the `stt` job."""
        _board(board_id)
        wav = await request.body()
        if len(wav) > MAX_VOICE_BYTES:
            raise HTTPException(413, "the recording is too long (about 8 minutes at most)")
        if len(wav) < 44 or wav[:4] != b"RIFF" or wav[8:12] != b"WAVE":
            raise HTTPException(400, "send the recording as a WAV file")
        paths.tmp.mkdir(parents=True, exist_ok=True)
        audio = paths.tmp / f"draw-voice-{uuid.uuid4().hex}.wav"
        await asyncio.to_thread(audio.write_bytes, wav)
        job = Job(kind="stt", source="draw", payload={"audio": str(audio), "delete_audio": True})
        job = await request.app.state.store.submit(request.app.state.resolve(job))
        return {"job": job.id}

    @router.post("/boards/{board_id}/speak", status_code=202)
    async def speak(request: Request, board_id: str, body: SpeakRequest) -> dict[str, Any]:
        """Read the AI's answer aloud: a `tts` job (Kokoro, on this Mac)."""
        _board(board_id)
        job = Job(kind="tts", source="draw", payload={"text": body.text, "ephemeral": True})
        job = await request.app.state.store.submit(request.app.state.resolve(job))
        return {"job": job.id}

    async def voice_job(request: Request, job_id: str) -> Job:
        job: Job | None = await request.app.state.store.get(job_id)
        if job is None or job.kind not in {"stt", "tts"} or job.source != "draw":
            raise HTTPException(404, f"no board voice job {job_id}")
        return job

    @router.get("/voice/{job_id}")
    async def voice_status(request: Request, job_id: str) -> dict[str, Any]:
        job = await voice_job(request, job_id)
        out: dict[str, Any] = {"status": job.status, "error": job.error}
        result = job.result or {}
        if job.kind == "stt" and "text" in result:
            out["text"] = result["text"]
        if job.kind == "tts" and "audio" in result:
            out["audio"] = f"voice/{job.id}/audio"
        return out

    @router.get("/voice/{job_id}/audio")
    async def voice_audio(request: Request, job_id: str) -> FileResponse:
        job = await voice_job(request, job_id)
        audio = Path(str((job.result or {}).get("audio", "")))

        def servable() -> bool:  # only a file LAW wrote: its spoken replies live briefly in LAW's tmp folder
            where = audio.resolve()
            return audio.is_file() and (where.is_relative_to(paths.tmp.resolve())
                                        or where.is_relative_to(paths.outputs.resolve()))

        if job.kind != "tts" or not await asyncio.to_thread(servable):
            raise HTTPException(404, "no audio for this job")
        return FileResponse(audio, media_type="audio/wav")

    # ---- from board to project (ADR-0037 §6) ------------------------------------------------------------------
    @router.post("/boards/{board_id}/brief", status_code=202)
    async def draft_brief(request: Request, board_id: str, body: TurnRequest) -> dict[str, Any]:
        """The local AI drafts a project brief from the board (never a cloud AI); poll /draw/turns/{job}."""
        _board(board_id)
        image_path = await save_png(body.image)
        job = Job(kind="draw_brief", source="draw", payload={
            "board": board_id, "provider": "local", "words": body.words, "shapes": body.shapes,
            "history": body.history, "image": str(image_path) if image_path else None})
        job = await request.app.state.store.submit(request.app.state.resolve(job))
        return {"job": job.id}

    @router.post("/boards/{board_id}/project", status_code=202)
    async def start_project(request: Request, board_id: str, body: StartProject) -> dict[str, Any]:
        """Start the project the owner approved, as `/project new` (or `/code new`) does, with the board attached."""
        from law import projects

        board = _board(board_id)
        try:
            fields = projects.parse_template(body.brief)
        except projects.TemplateError as exc:
            raise HTTPException(400, f"the brief is not ready: {exc}") from exc
        png = b""
        if body.png:
            try:
                png = base64.b64decode(body.png, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(400, "the board picture is not base64") from exc
            if not png.startswith(b"\x89PNG"):
                raise HTTPException(400, "the board picture must be a PNG")
        staged = paths.tmp / f"draw-design-{uuid.uuid4().hex}"

        def stage() -> None:
            staged.mkdir(parents=True)
            if png:
                (staged / "board.png").write_bytes(png)
            if body.svg.lstrip().startswith("<svg"):
                (staged / "board.svg").write_text(body.svg)
            if board.path.is_file():
                (staged / "board.tldr").write_bytes(board.path.read_bytes())

        await asyncio.to_thread(stage)
        allowed = secrets.allowed_telegram_ids(secrets.read(paths.env_file))
        job = Job(kind="project_new", source="draw", payload={
            "fields": fields, "chat": min(allowed) if allowed else None, "mode": body.mode, "design": str(staged)})
        job = await request.app.state.store.submit(request.app.state.resolve(job))
        return {"job": job.id, "name": fields["name"], "repo": fields["repo"]}

    @router.get("/turns/{job_id}")
    async def get_turn(request: Request, job_id: str) -> dict[str, Any]:
        job = await request.app.state.store.get(job_id)
        if job is None or job.kind not in {"draw_turn", "draw_brief"}:
            raise HTTPException(404, f"no board turn {job_id}")
        return {"status": job.status, "result": job.result, "error": job.error}

    # ---- drawing from outside the page (Claude Code via `law draw`) ---------
    def board_http(request: Request) -> httpx.AsyncClient:
        """The law-board container, where the live rooms are. Tests put a mock client in app.state.board_http."""
        client: httpx.AsyncClient | None = getattr(request.app.state, "board_http", None)
        if client is None:
            port = registry.load(paths.registry_file).ports.board
            client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30)
            request.app.state.board_http = client
        return client

    async def board_call(request: Request, method: str, path: str, body: Any = None) -> Any:
        try:
            res = await board_http(request).request(method, path, json=body)
        except httpx.HTTPError as exc:
            raise HTTPException(502, "the board server is not running (`law install --only compose` starts it)") \
                from exc
        if res.status_code >= 400:
            try:
                detail = res.json().get("detail", res.text)
            except ValueError:
                detail = res.text
            raise HTTPException(res.status_code, detail)
        return res.json()

    @router.get("/boards/{board_id}/shapes")
    async def shapes(request: Request, board_id: str) -> dict[str, Any]:
        """The board's shapes as the AI sees them, live from its room (opened if no one has the board open)."""
        _board(board_id)
        result: dict[str, Any] = await board_call(request, "GET", f"/rooms/{board_id}/shapes")
        return result

    @router.post("/boards/{board_id}/actions")
    async def draw_actions(request: Request, board_id: str, body: DrawActions) -> dict[str, Any]:
        """Check a turn of actions like the board AI's, then draw the valid ones into the live board."""
        _board(board_id)
        live = (await board_call(request, "GET", f"/rooms/{board_id}/shapes"))["shapes"]
        rendered = await render.with_pictures(
            actions.check(actions.Reply(say=body.say, actions=body.actions), {s["id"] for s in live}))
        checked = actions.place(rendered, live)
        seen = body.seen if body.seen is not None else {s["id"]: s["version"] for s in live}
        drawn: dict[str, Any] = {"applied": 0, "skipped": [], "turn": None}
        if checked.actions:
            drawn = await board_call(request, "POST", f"/rooms/{board_id}/actions",
                                     {"actions": checked.actions, "seen": seen})
        return {**drawn, "rejected": checked.rejected}

    @router.post("/boards/{board_id}/undo")
    async def undo(request: Request, board_id: str) -> dict[str, Any]:
        """Take back the last turn drawn from outside the page (the page's own undo cannot see those)."""
        _board(board_id)
        result: dict[str, Any] = await board_call(request, "POST", f"/rooms/{board_id}/undo")
        return result

    @router.delete("/boards/{board_id}")
    async def delete_board(request: Request, board_id: str,
                           file: Annotated[Literal["keep", "trash"], Query()] = "keep") -> dict[str, Any]:
        """Remove a board from the list. file=keep leaves its .tldr where it is; file=trash moves it to LAW's trash
        (~/LAW/trash, emptied after trash_days). Its live room is closed first, so no open page saves it again."""
        _board(board_id)
        with contextlib.suppress(HTTPException):  # the board server may be stopped: nothing is open then
            await board_call(request, "POST", f"/rooms/{board_id}/drop")
        if file == "keep":
            board = await asyncio.to_thread(store.forget, board_id)
            return {"deleted": board.id, "file_kept": display(board.path, paths.user_home)}
        board, dest = await asyncio.to_thread(store.delete, board_id)
        return {"deleted": board.id, "file_trashed": display(dest, paths.user_home) if dest else None}

    @router.get("/ca.crt")
    def board_ca() -> Response:
        """The root of Caddy's local CA, which signs the board's HTTPS certificate: the iPad installs it once."""
        root = paths.data / "caddy" / "pki" / "authorities" / "local" / "root.crt"
        if not root.is_file():
            raise HTTPException(404, "no certificate yet: run `law install --only services` (Caddy makes it)")
        return Response(root.read_bytes(), media_type="application/x-x509-ca-cert",
                        headers={"content-disposition": 'attachment; filename="LAW-board-CA.crt"'})

    @router.get("/boards/{board_id}/links")
    def links(board_id: str) -> dict[str, str]:
        _board(board_id)
        return board_links(paths, board_id)

    @router.get("/boards/{board_id}/qr.svg")
    def qr(board_id: str, secure: bool = False) -> Response:
        """A QR code of the board's LAN link, drawn here (no web service sees the address)."""
        _board(board_id)
        url = board_links(paths, board_id)["https" if secure else "http"]
        out = io.BytesIO()
        segno.make(url, error="m").save(out, kind="svg", scale=5, border=2, dark="#000", light="#fff")
        return Response(out.getvalue(), media_type="image/svg+xml")

    @router.get("/boards/{board_id}/file")
    async def read_file(board_id: str) -> Response:
        """The board's `.tldr` for the board server; 204 for a board never saved."""
        _board(board_id)
        try:
            data = await asyncio.to_thread(store.read, board_id)
        except OSError as exc:
            raise HTTPException(503, str(exc)) from exc
        if data is None:
            return Response(status_code=204)
        return Response(data, media_type="application/json")

    @router.put("/boards/{board_id}/file")
    async def write_file(request: Request, board_id: str, final: bool = Query(default=False)) -> dict[str, Any]:
        """A snapshot from the board server: saved now, or at the end of the board's one-second window."""
        _board(board_id)
        try:
            doc = json.loads(await request.body())
            storage.check_tldr(doc)
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(422, f"not a board: {exc}") from exc
        try:
            written = await saver.submit(board_id, doc, final=final)
        except OSError as exc:
            raise HTTPException(507, f"save failed: {exc.strerror or exc}") from exc
        return {"written": written}

    @router.get("/settings")
    def get_settings() -> dict[str, Any]:
        folder = store.folder()
        presets = {p: display(storage.preset_folder(paths, p), paths.user_home)
                   for p in storage.PRESETS if p != "custom"}
        ports = registry.load(paths.registry_file).ports
        return {"folder": display(folder, paths.user_home), "preset": storage.preset_of(paths, folder),
                "presets": presets, "lan_host": lan_host(), "board_port": ports.board,
                "board_tls_port": ports.board_tls,
                **licence_state(secrets.read(paths.env_file).get(licence.ENV_NAME))}

    @router.put("/settings/license")
    def set_licence(body: LicenceKey) -> dict[str, Any]:
        """Add one of the owner's own tldraw licence keys (LAW ships none, ADR-0037), or remove them all with an empty
        key. A key covers the addresses it was issued for (the Mac's .local name, a tunnel), so several can be kept; a
        key for the same addresses replaces the old one. Stored only in ~/LAW/state/.env; the board page reads them at
        load, so no restart is needed."""
        key = (body.key or "").strip()
        values = secrets.read(paths.env_file)
        if key:
            if not licence.hosts(key):
                raise HTTPException(422, "That is not a tldraw licence key (it should start with tldraw-)")
            values[licence.ENV_NAME] = licence.add(values.get(licence.ENV_NAME), key)
        else:
            values.pop(licence.ENV_NAME, None)
        secrets.write(paths.env_file, values)
        return licence_state(values.get(licence.ENV_NAME))

    @router.post("/licence/request")
    async def request_key(request: Request, body: KeyRequest) -> dict[str, Any]:
        """The board page found no key for its address, or a trial key near its end; the Console's Ask tldraw again
        sends reason 'owner'. LAW asks tldraw at most as law.draw.keyfetch.refusal allows."""
        host = body.host.lower()
        why = keyfetch.refusal(paths, host, body.reason)
        if why:
            return {"asked": False, "why": why, **keyfetch.load(paths).get(host, {})}
        keyfetch.record(paths, host, status="waiting", requested=time.time(), reason=body.reason, error=None)
        job = Job(kind="tldraw_key", source="draw", payload={"host": host, "reason": body.reason})
        job = await request.app.state.store.submit(request.app.state.resolve(job))
        return {"asked": True, "job": job.id, "status": "waiting"}

    @router.get("/licence/requests")
    def key_requests() -> dict[str, Any]:
        """LAW's requests to tldraw, by address, for the Console."""
        return {"requests": keyfetch.load(paths)}

    @router.post("/settings/folder/check")
    def check_folder(body: FolderChoice) -> dict[str, Any]:
        """Before a change: does the folder exist, can LAW write there, how many boards would move."""
        try:
            folder = storage.resolve_folder(paths, body.preset, body.path)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return store.check_folder(folder).as_dict(paths.user_home)

    @router.put("/settings/folder")
    async def set_folder(body: FolderChoice) -> dict[str, Any]:
        try:
            folder = storage.resolve_folder(paths, body.preset, body.path)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        await saver.flush()  # nothing waiting may land in the old folder after the move
        try:
            return await asyncio.to_thread(store.set_folder, folder, create=body.create, move=body.move)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc

    app.include_router(router)
    return store
