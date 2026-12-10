"""HTTP routes of the Draw tab under /draw (the board server forwards the board page's /law/* here)."""

from __future__ import annotations

import asyncio
import functools
import io
import json
import subprocess
from typing import Any

import segno
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from law import registry, secrets
from law.draw import storage
from law.draw.autosave import Coalescer
from law.paths import LawPaths, display


class NewBoard(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class BoardPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    dismiss_warning: bool = False


class LicenceKey(BaseModel):
    key: str | None = Field(default=None, max_length=4096)  # None or empty: remove the key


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
    return {"http": f"http://{host}:{ports.board}/b/{board_id}", "https": f"https://{host}:{ports.board_tls}/b/{board_id}"}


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
        """What the board page needs at load: the owner's tldraw licence key, if they entered one (ADR-0037)."""
        key = secrets.read(paths.env_file).get("TLDRAW_LICENSE_KEY")
        return {"licenseKey": key} if key else {}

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
        board = store.rename(board_id, body.name) if body.name else store.get(board_id)
        if body.dismiss_warning:
            board = store.update(board_id, outside_change=None)
        return store.show(board)

    @router.delete("/boards/{board_id}")
    def forget_board(board_id: str) -> dict[str, Any]:
        """Remove a board from the list; its file is kept."""
        _board(board_id)
        board = store.forget(board_id)
        return {"forgotten": board.id, "file_kept": display(board.path, paths.user_home)}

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
                "tldraw_license_key": bool(secrets.read(paths.env_file).get("TLDRAW_LICENSE_KEY"))}

    @router.put("/settings/license")
    def set_licence(body: LicenceKey) -> dict[str, bool]:
        """The owner's own tldraw licence key (LAW ships none, ADR-0037). Stored only in ~/LAW/state/.env; the board
        page reads it at load, so no restart is needed."""
        key = (body.key or "").strip()
        values = secrets.read(paths.env_file)
        if key:
            values["TLDRAW_LICENSE_KEY"] = key
        else:
            values.pop("TLDRAW_LICENSE_KEY", None)
        secrets.write(paths.env_file, values)
        return {"tldraw_license_key": bool(key)}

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
