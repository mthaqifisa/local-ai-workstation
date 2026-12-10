"""The Draw tab's /draw routes on the real API app (fakeredis store; no worker, no real services)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import fakeredis
import httpx
import pytest

from law import secrets
from law.api import create_app
from law.paths import LawPaths
from law.queue.store import JobStore

DOC = {"tldrawFileFormatVersion": 1, "schema": {"schemaVersion": 2, "sequences": {}},
       "records": [{"id": "document:document", "typeName": "document"}]}


@pytest.fixture()
async def client(sandbox: Path) -> AsyncIterator[httpx.AsyncClient]:
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    app = create_app(LawPaths.from_env(), store=store, resolve=lambda job: job)
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://law") as http,
        app.router.lifespan_context(app),
    ):
        yield http
    await store.close()


async def new_board(http: httpx.AsyncClient, name: str = "Login flow") -> dict[str, Any]:
    res = await http.post("/draw/boards", json={"name": name})
    assert res.status_code == 201
    body: dict[str, Any] = res.json()
    return body


async def test_create_save_load_and_list(client: httpx.AsyncClient) -> None:
    board = await new_board(client)
    assert board["folder"] == "~/LAW/boards" and board["file"] == "Login flow.tldr" and board["ai"] == "local"
    assert (await client.get(f"/draw/boards/{board['id']}/file")).status_code == 204  # never saved
    put = await client.put(f"/draw/boards/{board['id']}/file?final=1", content=json.dumps(DOC))
    assert put.json() == {"written": True}
    got = await client.get(f"/draw/boards/{board['id']}/file")
    assert got.status_code == 200 and got.json() == DOC
    listing = (await client.get("/draw/boards")).json()
    assert listing["folder"] == "~/LAW/boards" and listing["preset"] == "law"
    assert [b["id"] for b in listing["boards"]] == [board["id"]] and listing["boards"][0]["last_saved"]
    assert "last_sha" not in listing["boards"][0]
    assert "/Users/" not in json.dumps(listing) and "/home/" not in json.dumps(listing)


async def test_snapshots_inside_the_window_are_coalesced(client: httpx.AsyncClient) -> None:
    board = await new_board(client)
    first = await client.put(f"/draw/boards/{board['id']}/file", content=json.dumps(DOC))
    second = await client.put(f"/draw/boards/{board['id']}/file", content=json.dumps(DOC))
    assert first.json() == {"written": True} and second.json() == {"written": False}


async def test_unknown_boards_and_bad_bodies(client: httpx.AsyncClient) -> None:
    assert (await client.get("/draw/boards/nope/file")).status_code == 404
    assert (await client.put("/draw/boards/nope/file", content=json.dumps(DOC))).status_code == 404
    board = await new_board(client)
    for body in ("not json", json.dumps({"records": []}), "\xff"):
        res = await client.put(f"/draw/boards/{board['id']}/file", content=body)
        assert res.status_code == 422
    assert (await client.post("/draw/boards", json={"name": ""})).status_code == 422


async def test_rename_dismiss_and_forget(client: httpx.AsyncClient) -> None:
    board = await new_board(client)
    renamed = (await client.patch(f"/draw/boards/{board['id']}", json={"name": "Auth v2"})).json()
    assert renamed["name"] == "Auth v2" and renamed["file"] == "Login flow.tldr"
    gone = (await client.delete(f"/draw/boards/{board['id']}")).json()
    assert gone["file_kept"].startswith("~/LAW/boards/")
    assert (await client.get(f"/draw/boards/{board['id']}")).status_code == 404


async def test_page_config_gives_the_licence_key_only_when_set(client: httpx.AsyncClient) -> None:
    paths = LawPaths.from_env()
    assert (await client.get("/draw/config")).json() == {}
    assert (await client.get("/draw/settings")).json()["tldraw_license_key"] is False
    secrets.write(paths.env_file, {"TLDRAW_LICENSE_KEY": "tldraw-test-key"})
    assert (await client.get("/draw/config")).json() == {"licenseKey": "tldraw-test-key"}
    assert (await client.get("/draw/settings")).json()["tldraw_license_key"] is True  # never the key itself


async def test_folder_change_check_create_and_move(client: httpx.AsyncClient) -> None:
    board = await new_board(client)
    await client.put(f"/draw/boards/{board['id']}/file?final=1", content=json.dumps(DOC))
    settings = (await client.get("/draw/settings")).json()
    assert settings["presets"] == {"law": "~/LAW/boards", "downloads": "~/Downloads/LAW Boards",
                                   "icloud": "~/Library/Mobile Documents/com~apple~CloudDocs/LAW Boards"}
    check = (await client.post("/draw/settings/folder/check", json={"preset": "downloads"})).json()
    assert check == {"folder": "~/Downloads/LAW Boards", "exists": False, "writable": False, "boards_to_move": 1}
    missing = await client.put("/draw/settings/folder", json={"preset": "downloads"})
    assert missing.status_code == 404
    moved = (await client.put("/draw/settings/folder", json={"preset": "downloads", "create": True,
                                                             "move": True})).json()
    assert moved == {"folder": "~/Downloads/LAW Boards", "moved": ["Login flow"], "failed": []}
    assert (await client.get(f"/draw/boards/{board['id']}/file")).json() == DOC
    bad = await client.post("/draw/settings/folder/check", json={"preset": "custom", "path": "relative"})
    assert bad.status_code == 422


async def test_a_waiting_snapshot_is_written_when_the_api_stops(sandbox: Path) -> None:
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    app = create_app(LawPaths.from_env(), store=store, resolve=lambda job: job)
    doc2 = {**DOC, "records": [*DOC["records"], {"id": "shape:a", "typeName": "shape"}]}  # type: ignore[list-item]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://law") as http:
        async with app.router.lifespan_context(app):
            board = await new_board(http)
            await http.put(f"/draw/boards/{board['id']}/file", content=json.dumps(DOC))
            assert (await http.put(f"/draw/boards/{board['id']}/file", content=json.dumps(doc2))).json() == {
                "written": False}
        path = LawPaths.from_env().home / "boards" / "Login flow.tldr"
        assert json.loads(path.read_text()) == doc2
    await store.close()



async def test_lan_links_and_qr_code(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from law.draw import routes

    monkeypatch.setattr(routes, "lan_host", lambda: "my-mac.local")
    board = await new_board(client)
    links = (await client.get(f"/draw/boards/{board['id']}/links")).json()
    assert links == {"http": f"http://my-mac.local:3020/b/{board['id']}",
                     "https": f"https://my-mac.local:3021/b/{board['id']}"}
    qr = await client.get(f"/draw/boards/{board['id']}/qr.svg")
    assert qr.status_code == 200 and qr.headers["content-type"] == "image/svg+xml" and b"<svg" in qr.content
    assert (await client.get("/draw/boards/nope/qr.svg")).status_code == 404
    settings = (await client.get("/draw/settings")).json()
    assert settings["lan_host"] == "my-mac.local" and settings["board_port"] == 3020
    assert (await client.get("/console/config")).json()["board_port"] == 3020


async def test_the_licence_key_is_saved_and_removed_from_the_secrets_file(client: httpx.AsyncClient) -> None:
    paths = LawPaths.from_env()
    secrets.write(paths.env_file, {"HF_TOKEN": "keep-me"})
    assert (await client.put("/draw/settings/license", json={"key": " tldraw-abc "})).json() == {
        "tldraw_license_key": True}
    values = secrets.read(paths.env_file)
    assert values == {"HF_TOKEN": "keep-me", "TLDRAW_LICENSE_KEY": "tldraw-abc"}
    assert paths.env_file.stat().st_mode & 0o777 == 0o600
    await client.put("/draw/settings/license", json={"key": ""})
    assert secrets.read(paths.env_file) == {"HF_TOKEN": "keep-me"}
