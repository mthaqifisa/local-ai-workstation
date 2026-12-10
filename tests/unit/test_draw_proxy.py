"""/draw-board: the board page and its live-sync socket through the LAW API's port (tunnels, port forwards)."""

from __future__ import annotations

import asyncio
import socket
import threading
from collections.abc import Iterator

import httpx
import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient
from websockets.asyncio.server import ServerConnection, serve

from law.draw import proxy


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


@pytest.fixture()
def echo_board() -> Iterator[str]:
    """A stand-in board server: echoes socket messages prefixed with the path it was reached at."""
    port = _free_port()
    ready = threading.Event()
    stop: asyncio.Future[None] | None = None
    loop = asyncio.new_event_loop()

    async def echo(conn: ServerConnection) -> None:
        path = conn.request.path if conn.request else ""
        async for message in conn:
            await conn.send(f"{path}|{message!s}" if isinstance(message, str) else message)

    async def main() -> None:
        nonlocal stop
        stop = loop.create_future()
        async with serve(echo, "127.0.0.1", port):
            ready.set()
            await stop

    thread = threading.Thread(target=loop.run_until_complete, args=(main(),), daemon=True)
    thread.start()
    ready.wait(5)
    yield f"http://127.0.0.1:{port}"
    loop.call_soon_threadsafe(lambda: stop.set_result(None) if stop and not stop.done() else None)
    thread.join(5)
    loop.close()


def app_for(base: str, transport: httpx.MockTransport | None = None) -> FastAPI:
    app = FastAPI()
    proxy.mount(app, lambda: base)
    if transport is not None:
        app.state.board_http = httpx.AsyncClient(transport=transport, base_url=base)
    return app


def test_pages_and_assets_are_forwarded_with_method_query_and_body() -> None:
    seen: list[tuple[str, str, bytes]] = []

    def board(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), request.content))
        return httpx.Response(200, content=b"<html>board</html>", headers={"content-type": "text/html"})

    with TestClient(app_for("http://board", httpx.MockTransport(board))) as http:
        page = http.get("/draw-board/b/plan-1a2b3c")
        assert page.status_code == 200 and page.text == "<html>board</html>"
        assert page.headers["content-type"] == "text/html"
        http.post("/draw-board/law/boards/plan/turn?x=1", content=b'{"words":"hi"}')
    assert seen[0][:2] == ("GET", "http://board/b/plan-1a2b3c")
    assert seen[1] == ("POST", "http://board/law/boards/plan/turn?x=1", b'{"words":"hi"}')


def test_a_stopped_board_server_is_a_clear_502() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with TestClient(app_for("http://board", httpx.MockTransport(down))) as http:
        res = http.get("/draw-board/b/plan")
    assert res.status_code == 502 and "law install --only compose" in res.text


def test_the_sync_socket_is_relayed_both_ways(echo_board: str) -> None:
    with TestClient(app_for(echo_board)) as http, \
            http.websocket_connect("/draw-board/connect/plan-1a2b3c?sessionId=s1") as ws:
        ws.send_text("hello")
        assert ws.receive_text() == "/connect/plan-1a2b3c?sessionId=s1|hello"
        ws.send_bytes(b"\x00\x01")
        assert ws.receive_bytes() == b"\x00\x01"


def test_an_unreachable_board_server_closes_the_socket() -> None:
    with TestClient(app_for(f"http://127.0.0.1:{_free_port()}")) as http, \
            http.websocket_connect("/draw-board/connect/plan") as ws, pytest.raises(WebSocketDisconnect) as closed:
        ws.receive_text()
    assert closed.value.code == 1013

