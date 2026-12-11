"""The Draw tab's /draw routes on the real API app (fakeredis store; no worker, no real services)."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import fakeredis
import httpx
import pytest

from law import secrets
from law.api import create_app
from law.draw import licence
from law.paths import LawPaths
from law.queue.store import JobStore

DOC = {"tldrawFileFormatVersion": 1, "schema": {"schemaVersion": 2, "sequences": {}},
       "records": [{"id": "document:document", "typeName": "document"}]}


@pytest.fixture()
async def client(sandbox: Path) -> AsyncIterator[httpx.AsyncClient]:
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    app = create_app(LawPaths.from_env(), store=store, resolve=lambda job: job)
    # Never the real law-board container: by default it is "stopped" (tests that need one use board_server).
    app.state.board_http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(503, json={"detail": "stopped"})),
        base_url="http://board")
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
    secrets.write(paths.env_file, {"TLDRAW_LICENSE_KEY": f"{fake_key('my-mac.local')} {fake_key('t.example.com')}"})
    assert (await client.get("/draw/config")).json() == {
        "licenseKeys": [fake_key("my-mac.local"), fake_key("t.example.com")]}
    settings = (await client.get("/draw/settings")).json()
    assert settings["tldraw_license_key"] is True  # never the keys themselves
    assert settings["tldraw_license_hosts"] == ["my-mac.local", "t.example.com"]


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
                     "https": f"https://my-mac.local:3021/b/{board['id']}",
                     "ca": "http://my-mac.local:3020/law/ca.crt"}
    qr = await client.get(f"/draw/boards/{board['id']}/qr.svg")
    assert qr.status_code == 200 and qr.headers["content-type"] == "image/svg+xml" and b"<svg" in qr.content
    assert (await client.get("/draw/boards/nope/qr.svg")).status_code == 404
    settings = (await client.get("/draw/settings")).json()
    assert settings["lan_host"] == "my-mac.local" and settings["board_port"] == 3020
    assert (await client.get("/console/config")).json()["board_port"] == 3020


async def test_licence_keys_are_added_replaced_and_removed_in_the_secrets_file(client: httpx.AsyncClient) -> None:
    paths = LawPaths.from_env()
    secrets.write(paths.env_file, {"HF_TOKEN": "keep-me"})
    mac, tunnel, renewed = fake_key("*.my-mac.local"), fake_key("t.example.com"), fake_key("*.my-mac.local", 2)
    assert (await client.put("/draw/settings/license", json={"key": f" {mac} "})).json() == {
        "tldraw_license_key": True, "tldraw_license_hosts": ["*.my-mac.local"]}
    await client.put("/draw/settings/license", json={"key": tunnel})  # a second address keeps the first key
    await client.put("/draw/settings/license", json={"key": renewed})  # the same addresses: replaced
    values = secrets.read(paths.env_file)
    assert values == {"HF_TOKEN": "keep-me", "TLDRAW_LICENSE_KEY": f"{tunnel} {renewed}"}
    assert paths.env_file.stat().st_mode & 0o777 == 0o600
    bad = await client.put("/draw/settings/license", json={"key": "my password"})
    assert bad.status_code == 422 and "not a tldraw licence key" in bad.json()["detail"]
    await client.put("/draw/settings/license", json={"key": ""})
    assert secrets.read(paths.env_file) == {"HF_TOKEN": "keep-me"}


def test_licence_hosts_are_read_from_the_key_and_junk_gives_none() -> None:
    assert licence.hosts(fake_key("A.Example.com", "b.example.com")) == ["a.example.com", "b.example.com"]
    assert licence.hosts("tldraw-abc") == [] and licence.hosts("x/bm90IGpzb24=.sig") == []
    assert licence.keys_of(" a, b  a\nc ") == ["a", "b", "c"]
    trial = "tldraw-2026/" + base64.b64encode(json.dumps(["id", ["*"], 16, "2026-12-25"]).encode()).decode() + ".c2ln"
    assert licence.covered(f"{fake_key('*.my-mac.local')} {trial}") == ["*.my-mac.local", "* (trial key, until 2026-12-25)"]

def fake_key(*hosts_or_serial: str | int) -> str:
    """A key shaped like tldraw's (prefix/base64 JSON.signature) for the given hosts; not a real key."""
    hosts = [h for h in hosts_or_serial if isinstance(h, str)]
    serial = next((n for n in hosts_or_serial if isinstance(n, int)), 1)
    data = base64.b64encode(json.dumps([f"id-{serial}", hosts, 73, "2027-12-11"]).encode()).decode()
    return f"tldraw-2026/{data}.c2ln"


# ---- the board AI ------------------------------------------------------------
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


async def test_boards_start_on_the_local_ai_and_cloud_providers_explain_their_setup(client: httpx.AsyncClient) -> None:
    board = await new_board(client)
    assert board["ai"] == "local"
    rows = {r["id"]: r for r in (await client.get("/draw/ai")).json()["providers"]}
    assert rows["local"]["ready"] is True and "setup" not in rows["local"]
    for pid in ("claude", "openai", "gemini", "custom"):
        assert rows[pid]["ready"] is False and rows[pid]["key"] is None
        assert any("~/LAW/state/.env" in step for step in rows[pid]["setup"])
    assert rows["claude"]["key_page"] == "https://platform.claude.com/settings/keys"


async def test_a_board_cannot_switch_to_a_cloud_ai_before_it_is_set_up(client: httpx.AsyncClient) -> None:
    board = await new_board(client)
    res = await client.patch(f"/draw/boards/{board['id']}", json={"ai": "openai"})
    assert res.status_code == 409 and "set up OpenAI first" in res.json()["detail"]


async def test_a_new_key_is_checked_stored_only_in_env_and_shown_masked(client: httpx.AsyncClient, sandbox: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    from law.draw import providers

    async def models(base: str, key: str, provider: str) -> list[str]:
        if key != "sk-good-key-123456":
            raise providers.ProviderError("auth", f"{provider} refused the key (401)")
        return ["gpt-a", "gpt-b"]

    monkeypatch.setattr(providers, "list_models", models)
    bad = await client.put("/draw/ai/openai", json={"key": "sk-bad"})
    assert bad.status_code == 400 and "refused the key" in bad.json()["detail"]
    wrong_model = await client.put("/draw/ai/openai", json={"key": "sk-good-key-123456", "model": "gpt-z"})
    assert wrong_model.status_code == 400
    ok = await client.put("/draw/ai/openai", json={"key": "sk-good-key-123456", "model": "gpt-b"})
    assert ok.status_code == 200 and ok.json()["models"] == ["gpt-a", "gpt-b"]
    row = next(r for r in ok.json()["providers"] if r["id"] == "openai")
    assert row == {**row, "ready": True, "key": "…3456", "model": "gpt-b"} and "setup" not in row
    paths = LawPaths.from_env()
    assert secrets.read(paths.env_file)["OPENAI_API_KEY"] == "sk-good-key-123456"
    assert (paths.env_file.stat().st_mode & 0o777) == 0o600
    board = await new_board(client)
    assert (await client.patch(f"/draw/boards/{board['id']}", json={"ai": "openai"})).json()["ai"] == "openai"
    # the key is nowhere but .env: not in draw.json, not in any board file, not in any API answer
    assert "sk-good-key" not in (paths.state / "draw.json").read_text()
    assert "sk-good-key" not in (await client.get("/draw/ai")).text + (await client.get("/draw/settings")).text
    for file in (sandbox / "LAW" / "boards").rglob("*"):
        assert not file.is_file() or b"sk-good-key" not in file.read_bytes()


async def test_forgetting_a_provider_removes_its_key_and_returns_its_boards_to_local(
        client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from law.draw import providers

    async def models(base: str, key: str, provider: str) -> list[str]:
        return []

    monkeypatch.setattr(providers, "list_models", models)
    await client.put("/draw/ai/gemini", json={"key": "AIza-test-key-0001"})
    board = await new_board(client)
    await client.patch(f"/draw/boards/{board['id']}", json={"ai": "gemini"})
    await client.delete("/draw/ai/gemini")
    assert "GEMINI_API_KEY" not in secrets.read(LawPaths.from_env().env_file)
    assert (await client.get(f"/draw/boards/{board['id']}")).json()["ai"] == "local"


async def test_the_custom_provider_needs_its_url(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from law.draw import providers

    seen: list[str] = []

    async def models(base: str, key: str, provider: str) -> list[str]:
        seen.append(base)
        return ["m"]

    monkeypatch.setattr(providers, "list_models", models)
    assert (await client.put("/draw/ai/custom", json={"custom_url": "not a url"})).status_code == 422
    assert (await client.put("/draw/ai/openai", json={"custom_url": "https://x/v1"})).status_code == 400
    res = await client.put("/draw/ai/custom", json={"custom_url": "https://llm.example.com/v1/", "key": "fake",
                                                    "model": "m"})
    assert seen == ["https://llm.example.com/v1/"]
    row = next(r for r in res.json()["providers"] if r["id"] == "custom")
    assert row["ready"] is True and row["custom_url"] == "https://llm.example.com/v1"


async def test_a_turn_is_queued_with_the_screenshot_in_the_cache(client: httpx.AsyncClient) -> None:
    board = await new_board(client)
    res = await client.post(f"/draw/boards/{board['id']}/turn", json={
        "words": "add a login screen", "shapes": [{"id": "shape:a", "kind": "box"}], "image": PNG,
        "history": [{"who": "owner", "text": "hi"}]})
    assert res.status_code == 202 and res.json()["provider"] == "local" and res.json()["cloud"] is False
    turn = (await client.get(f"/draw/turns/{res.json()['job']}")).json()
    assert turn["status"] == "queued" and turn["result"] is None
    job = (await client.get(f"/jobs/{res.json()['job']}")).json()
    image = Path(job["payload"]["image"])
    assert image.parent == LawPaths.from_env().tmp
    assert (await asyncio.to_thread(image.read_bytes)).startswith(b"\x89PNG")
    assert job["payload"]["words"] == "add a login screen" and job["payload"]["board"] == board["id"]


@pytest.mark.parametrize("image", ["not base64!", "aGVsbG8="])  # the second is base64 but not a PNG
async def test_a_turn_with_a_bad_image_is_refused(client: httpx.AsyncClient, image: str) -> None:
    board = await new_board(client)
    res = await client.post(f"/draw/boards/{board['id']}/turn", json={"image": image})
    assert res.status_code == 400


async def test_turns_are_only_draw_jobs(client: httpx.AsyncClient) -> None:
    other = (await client.post("/jobs", json={"kind": "ask", "payload": {"prompt": "hi"}})).json()
    assert (await client.get(f"/draw/turns/{other['id']}")).status_code == 404


# ---- drawing from outside the page (`law draw`, used by Claude Code) ---------------------------------------------
class FakeBoardServer:
    """The law-board container's /rooms routes, in memory."""

    def __init__(self) -> None:
        self.shapes: list[dict[str, Any]] = [{"id": "shape:cart", "kind": "box", "x": 0, "y": 0, "text": "Cart",
                                              "version": "v1"}]
        self.posted: list[dict[str, Any]] = []
        self.dropped: list[str] = []
        self.down = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused")
        if request.url.path.endswith("/shapes"):
            return httpx.Response(200, json={"shapes": self.shapes})
        if request.url.path.endswith("/actions"):
            body = json.loads(request.content)
            self.posted.append(body)
            return httpx.Response(200, json={"turn": "t1", "applied": len(body["actions"]), "skipped": []})
        if request.url.path.endswith("/drop"):
            self.dropped.append(request.url.path.split("/")[2])
            return httpx.Response(200, json={"dropped": True})
        if request.url.path.endswith("/undo"):
            return httpx.Response(409, json={"detail": "nothing to undo"})
        return httpx.Response(404, json={"detail": "no such board"})


@pytest.fixture()
async def board_server(client: httpx.AsyncClient) -> FakeBoardServer:
    fake = FakeBoardServer()
    app = client._transport.app  # type: ignore[attr-defined]
    app.state.board_http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle), base_url="http://board")
    return fake


async def test_outside_turns_are_checked_before_they_reach_the_board(
        client: httpx.AsyncClient, board_server: FakeBoardServer) -> None:
    board = await new_board(client)
    shapes = (await client.get(f"/draw/boards/{board['id']}/shapes")).json()["shapes"]
    assert [s["text"] for s in shapes] == ["Cart"]
    res = await client.post(f"/draw/boards/{board['id']}/actions", json={"actions": [
        {"op": "create", "ref": "pay", "kind": "box", "x": 300, "y": 0, "text": "Pay"},
        {"op": "connect", "from": "shape:cart", "to": "pay"},
        {"op": "label", "id": "shape:nope", "text": "x"},
        {"op": "create", "ref": "bad", "kind": "star", "x": 0, "y": 0},
    ]})
    body = res.json()
    assert res.status_code == 200 and body["applied"] == 2
    assert sorted(r["reason"] for r in body["rejected"]) == ["kind: Input should be 'box', 'ellipse', 'diamond', "
                                                             "'cloud', 'text', 'note' or 'frame'",
                                                             "unknown shape id shape:nope"]
    sent = board_server.posted[0]
    assert [a["op"] for a in sent["actions"]] == ["create", "connect"]
    assert sent["seen"] == {"shape:cart": "v1"}  # no `seen` given: the versions LAW just read


async def test_outside_turns_pass_seen_and_report_board_errors(
        client: httpx.AsyncClient, board_server: FakeBoardServer) -> None:
    board = await new_board(client)
    await client.post(f"/draw/boards/{board['id']}/actions", json={
        "actions": [{"op": "label", "id": "shape:cart", "text": "Basket"}], "seen": {"shape:cart": "v0"}})
    assert board_server.posted[0]["seen"] == {"shape:cart": "v0"}
    nothing = await client.post(f"/draw/boards/{board['id']}/actions", json={"actions": [{"op": "delete", "id": "x"}]})
    assert nothing.json()["applied"] == 0 and len(board_server.posted) == 1  # nothing valid: board not called
    assert (await client.post(f"/draw/boards/{board['id']}/undo")).status_code == 409
    assert (await client.get("/draw/boards/nope-123456/shapes")).status_code == 404
    board_server.down = True
    down = await client.get(f"/draw/boards/{board['id']}/shapes")
    assert down.status_code == 502 and "law install --only compose" in down.json()["detail"]


async def test_deleting_a_board_keeps_its_file_or_moves_it_to_law_trash(
        client: httpx.AsyncClient, board_server: FakeBoardServer, sandbox: Path) -> None:
    kept = await new_board(client, "Keep me")
    await client.put(f"/draw/boards/{kept['id']}/file?final=1", content=json.dumps(DOC))
    res = (await client.delete(f"/draw/boards/{kept['id']}?file=keep")).json()
    assert res["file_kept"] == "~/LAW/boards/Keep me.tldr"
    assert (sandbox / "LAW" / "boards" / "Keep me.tldr").is_file()

    gone = await new_board(client, "Bin me")
    await client.put(f"/draw/boards/{gone['id']}/file?final=1", content=json.dumps(DOC))
    res = (await client.delete(f"/draw/boards/{gone['id']}?file=trash")).json()
    assert res["file_trashed"].startswith(f"~/LAW/trash/board-{gone['id']}-") and res["file_trashed"].endswith(".tldr")
    assert not (sandbox / "LAW" / "boards" / "Bin me.tldr").exists()
    assert next(p.name for p in (sandbox / "LAW" / "trash").iterdir()).startswith(f"board-{gone['id']}-")
    assert board_server.dropped == [kept["id"], gone["id"]]  # the live rooms were closed first
    assert (await client.get(f"/draw/boards/{gone['id']}")).status_code == 404

    never_saved = await new_board(client, "Empty")
    assert (await client.delete(f"/draw/boards/{never_saved['id']}?file=trash")).json()["file_trashed"] is None
    assert (await client.delete(f"/draw/boards/{never_saved['id']}")).status_code == 404
    assert (await client.delete(f"/draw/boards/{kept['id']}?file=shred")).status_code in (404, 422)


# ---- voice ----------------------------------------------------------------------------------------------------
def tiny_wav() -> bytes:
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 1600)
    return buf.getvalue()


async def test_push_to_talk_queues_a_transcription_of_a_wav_kept_only_in_law_tmp(
        client: httpx.AsyncClient, sandbox: Path) -> None:
    from law.queue.jobs import Status

    board = await new_board(client)
    assert (await client.post(f"/draw/boards/{board['id']}/listen", content=b"not audio")).status_code == 400
    res = await client.post(f"/draw/boards/{board['id']}/listen", content=tiny_wav(),
                            headers={"content-type": "audio/wav"})
    assert res.status_code == 202
    store = client._transport.app.state.store  # type: ignore[attr-defined]
    job = await store.get(res.json()["job"])
    assert job.kind == "stt" and job.source == "draw" and job.payload["delete_audio"] is True
    assert Path(job.payload["audio"]).parent == sandbox / "LAW" / "cache" / "tmp"
    assert (await client.get(f"/draw/voice/{job.id}")).json() == {"status": "queued", "error": None}
    await store.finish(job, Status.DONE, result={"text": "add a login screen", "file": "x.txt"})
    assert (await client.get(f"/draw/voice/{job.id}")).json()["text"] == "add a login screen"


async def test_replies_are_spoken_and_only_law_outputs_are_served(client: httpx.AsyncClient, sandbox: Path) -> None:
    from law.queue.jobs import Job, Status

    board = await new_board(client)
    assert (await client.post(f"/draw/boards/{board['id']}/speak", json={"text": ""})).status_code == 422
    res = await client.post(f"/draw/boards/{board['id']}/speak", json={"text": "I added a login screen."})
    store = client._transport.app.state.store  # type: ignore[attr-defined]
    job = await store.get(res.json()["job"])
    assert job.kind == "tts" and job.payload == {"text": "I added a login screen.", "ephemeral": True}
    wav = sandbox / "LAW" / "cache" / "tmp" / "voice" / "reply.wav"  # a spoken reply is not kept
    wav.parent.mkdir(parents=True, exist_ok=True)
    wav.write_bytes(tiny_wav())
    await store.finish(job, Status.DONE, result={"audio": str(wav)})
    status = (await client.get(f"/draw/voice/{job.id}")).json()
    assert status["audio"] == f"voice/{job.id}/audio"
    audio = await client.get(f"/draw/voice/{job.id}/audio")
    assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav" and audio.content[:4] == b"RIFF"

    outside = sandbox / "secret.wav"
    outside.write_bytes(tiny_wav())
    other = await store.submit(Job(kind="tts", source="draw", payload={"text": "x"}))
    await store.finish(other, Status.DONE, result={"audio": str(outside)})
    assert (await client.get(f"/draw/voice/{other.id}/audio")).status_code == 404
    not_draw = await store.submit(Job(kind="tts", source="cli", payload={"text": "x"}))
    assert (await client.get(f"/draw/voice/{not_draw.id}")).status_code == 404


async def test_the_ipad_can_download_the_board_ca_once_caddy_made_it(client: httpx.AsyncClient, sandbox: Path) -> None:
    missing = await client.get("/draw/ca.crt")
    assert missing.status_code == 404 and "law install --only services" in missing.json()["detail"]
    root = sandbox / "LAW" / "data" / "caddy" / "pki" / "authorities" / "local" / "root.crt"
    root.parent.mkdir(parents=True)
    root.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
    got = await client.get("/draw/ca.crt")
    assert got.status_code == 200 and got.headers["content-type"] == "application/x-x509-ca-cert"
    assert 'filename="LAW-board-CA.crt"' in got.headers["content-disposition"] and b"BEGIN CERTIFICATE" in got.content


async def test_the_local_ai_drafts_a_brief_and_an_approved_one_starts_a_project(client: httpx.AsyncClient) -> None:
    board = await new_board(client)
    draft = await client.post(f"/draw/boards/{board['id']}/brief", json={
        "shapes": [{"id": "shape:a", "kind": "frame", "text": "Login"}], "image": PNG})
    assert draft.status_code == 202
    job = (await client.get(f"/jobs/{draft.json()['job']}")).json()
    assert job["kind"] == "draw_brief" and job["payload"]["provider"] == "local"  # never a cloud AI
    assert (await client.get(f"/draw/turns/{draft.json()['job']}")).json()["status"] == "queued"

    bad = await client.post(f"/draw/boards/{board['id']}/project", json={"brief": "name: X"})
    assert bad.status_code == 400 and "please fill in" in bad.json()["detail"]
    assert (await client.post(f"/draw/boards/{board['id']}/project", json={
        "brief": "name: X\nsummary: s\ndetails: d", "png": "aGVsbG8="})).status_code == 400  # not a PNG
    brief = "name: Pocket Wallet\nsummary: An e-wallet.\ndetails:\nScreens: Login, Home."
    await client.put(f"/draw/boards/{board['id']}/file?final=1", content=json.dumps(DOC))
    res = await client.post(f"/draw/boards/{board['id']}/project", json={
        "brief": brief, "mode": "code", "png": PNG, "svg": "<svg xmlns='http://www.w3.org/2000/svg'/>"})
    assert res.status_code == 202 and res.json()["repo"] == "pocket-wallet"
    job = (await client.get(f"/jobs/{res.json()['job']}")).json()
    assert job["kind"] == "project_new" and job["payload"]["mode"] == "code"
    assert job["payload"]["fields"]["name"] == "Pocket Wallet" and job["payload"]["chat"] is None  # no allow-list
    staged = Path(job["payload"]["design"])
    assert staged.parent == LawPaths.from_env().tmp
    names = sorted(p.name for p in await asyncio.to_thread(lambda: list(staged.iterdir())))
    assert names == ["board.png", "board.svg", "board.tldr"]
    assert (await client.post("/draw/boards/nope/project", json={"brief": brief})).status_code == 404
