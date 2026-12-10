"""The board page through the LAW API's own port: /draw-board/<path> -> the law-board container (ADR-0037).

The Console embeds the board from here, so anything that reaches the Console reaches the board too: a tunnel or
port forward of the API port alone (VS Code, a dev tunnel), behind HTTPS, where a plain-HTTP frame on another port
would be blocked or unreachable. The live-sync WebSocket is relayed message by message.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable

import httpx
import websockets
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from websockets.asyncio.client import ClientConnection

PREFIX = "/draw-board"
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "upgrade", "host", "content-length", "content-encoding",
              "te", "trailer", "proxy-authorization", "proxy-authenticate"}


def mount(app: FastAPI, board_base: Callable[[], str]) -> None:
    """Add /draw-board. `board_base()` is the container's http://host:port (read when first needed)."""

    def client(request: Request) -> httpx.AsyncClient:
        found: httpx.AsyncClient | None = getattr(request.app.state, "board_http", None)
        if found is None:
            found = httpx.AsyncClient(base_url=board_base(), timeout=30)
            request.app.state.board_http = found
        return found

    @app.websocket(PREFIX + "/connect/{board_id}")
    async def relay(ws: WebSocket, board_id: str) -> None:
        url = board_base().replace("http://", "ws://", 1) + f"/connect/{board_id}"
        if ws.url.query:
            url += "?" + ws.url.query
        await ws.accept()
        try:
            async with websockets.connect(url, max_size=64 * 1024 * 1024, open_timeout=10) as upstream:
                await _pump(ws, upstream)
        except (OSError, websockets.InvalidHandshake, TimeoutError):
            await ws.close(code=1013, reason="board server unreachable")

    @app.api_route(PREFIX + "/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    async def forward(request: Request, path: str) -> Response:
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
        body = await request.body()
        try:
            res = await client(request).request(request.method, "/" + path, params=request.query_params,
                                                headers=headers, content=body or None)
        except httpx.HTTPError:
            return Response("the board server is not running (`law install --only compose` starts it)",
                            status_code=502, media_type="text/plain")
        out = {k: v for k, v in res.headers.items() if k.lower() not in HOP_BY_HOP | {"date", "server"}}
        if request.method == "HEAD" and "content-length" in res.headers:
            out["content-length"] = res.headers["content-length"]  # no body to count, so pass the real length on
        return Response(res.content, status_code=res.status_code, headers=out)


async def _pump(ws: WebSocket, upstream: ClientConnection) -> None:
    """Copy messages both ways until either side closes."""

    async def down() -> None:
        async for message in upstream:
            if isinstance(message, bytes):
                await ws.send_bytes(message)
            else:
                await ws.send_text(message)
        close = upstream.close_code or 1000
        with contextlib.suppress(RuntimeError):
            await ws.close(code=close, reason=upstream.close_reason or "")

    async def up() -> None:
        try:
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if message.get("text") is not None:
                    await upstream.send(message["text"])
                elif message.get("bytes") is not None:
                    await upstream.send(message["bytes"])
        except WebSocketDisconnect:
            pass
        await upstream.close()

    tasks = [asyncio.create_task(down()), asyncio.create_task(up())]
    try:
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
        for task in tasks:
            task.cancel()
