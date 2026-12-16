"""/tunnel routes for Console → Settings → Port forwarding, and the API's watch over open ports (law.tunnel)."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException
from pydantic import BaseModel, Field

from law import tunnel
from law.paths import LawPaths

log = logging.getLogger(__name__)
WATCH_S = 60.0
SIGNIN_EVERY = 10  # rounds of the watch between sign-in checks while a port is on
CODE_EVERY_S = 3600.0  # a fresh sign-in code at most hourly while the sign-in stays lost
CODES_MAX = 3


class PortChoice(BaseModel):
    on: bool = True
    public: bool = False
    hours: float | None = Field(default=None, gt=0, le=720)  # None: open until turned off
    new_port: int | None = Field(default=None, ge=1, le=65535)  # change the port number


def _tell_owner(paths: LawPaths, text: str) -> None:
    from law import deliver

    try:
        deliver.to_telegram(paths.env_file, [], text)
    except deliver.DeliveryError as exc:
        log.warning("could not message the owner: %s", exc)


def mount(app: FastAPI, paths: LawPaths) -> None:
    router = APIRouter(prefix="/tunnel")

    async def _apply(t: tunnel.Tunnel) -> dict[str, Any]:
        """Apply the saved choices; a failure is shown with the status (the choices stay saved)."""
        error = None
        try:
            closed = await asyncio.to_thread(t.apply)
        except tunnel.TunnelError as exc:
            error, closed = str(exc), []
        for port in closed:
            await asyncio.to_thread(_tell_owner, paths, f"🔒 Port {port} closed: its open time is up.")
        return {**await asyncio.to_thread(status_of, t), "error": error}

    @router.get("")
    async def get_status() -> dict[str, Any]:
        return await asyncio.to_thread(status_of, tunnel.Tunnel(paths))

    @router.put("/ports/{port}")
    async def put_port(port: int, choice: PortChoice) -> dict[str, Any]:
        t = tunnel.Tunnel(paths)
        target = choice.new_port or port
        try:
            t.set_port(target, on=choice.on, public=choice.public, hours=choice.hours,
                       old_port=port if choice.new_port else None)
        except tunnel.TunnelError as exc:
            raise HTTPException(422, str(exc)) from exc
        return await _apply(t)

    @router.delete("/ports/{port}")
    async def delete_port(port: int) -> dict[str, Any]:
        t = tunnel.Tunnel(paths)
        if not t.remove_port(port):
            raise HTTPException(404, f"port {port} is not set up")
        return await _apply(t)

    @router.post("/login")
    async def login() -> dict[str, str]:
        """Sign devtunnel in with GitHub: returns the page and the one-time code to enter there."""
        try:
            return await asyncio.to_thread(tunnel.Tunnel(paths).start_login)
        except tunnel.TunnelError as exc:
            raise HTTPException(502, str(exc)) from exc

    app.include_router(router)


def status_of(t: tunnel.Tunnel) -> dict[str, Any]:
    return {**t.status(), "signed_in": t.signed_in()}


async def watch(paths: LawPaths, rounds: int | None = None) -> None:
    """Runs with the API: brings back the ports that are on (after a restart), then closes ports whose hours are up
    (a check of the saved choices each minute; devtunnel is called only when something is due). While a port is on
    it also checks the GitHub sign-in every ten minutes (each minute once it is lost): a lapsed sign-in leaves the
    host running but refused, so LAW starts a device sign-in itself and Tony sends the owner the page and the code
    (owner 2026-12-17); the host is restarted as soon as the owner has entered it."""
    t = tunnel.Tunnel(paths)
    if any(p.get("on") for p in t.load()["ports"].values()):
        try:
            await asyncio.to_thread(t.apply)
        except tunnel.TunnelError as exc:
            log.warning("port forwarding not restored: %s", exc)
    state = SignIn()
    n = 0
    while rounds is None or n < rounds:
        n += 1
        await asyncio.sleep(WATCH_S)
        try:
            if t.due():
                for port in await asyncio.to_thread(t.apply):
                    await asyncio.to_thread(_tell_owner, paths, f"🔒 Port {port} closed: its open time is up.")
            if (state.lost or n % SIGNIN_EVERY == 0) and any(p.get("on") for p in t.load()["ports"].values()):
                await check_signin(paths, t, state)
        except Exception as exc:  # the watch must outlive any one failure
            log.warning("port forwarding watch: %s", exc)


@dataclass
class SignIn:
    """The watch's memory of a lost sign-in: when the last code went out and how many were sent."""

    lost: bool = False
    code_at: float = 0.0
    codes: int = 0


async def check_signin(paths: LawPaths, t: tunnel.Tunnel, state: SignIn, now: float | None = None) -> None:
    """One sign-in check. Lost: start a device sign-in and send its page and code through Tony; a new code once the
    last one has expired (GitHub codes last 15 minutes), at most CODES_MAX per outage so a night away is not a
    stream of messages. Back: restart the host so the links work again."""
    now = time.time() if now is None else now
    if not await asyncio.to_thread(t.signed_in):
        state.lost = True
        if state.codes == 0 or (state.codes < CODES_MAX and now - state.code_at >= CODE_EVERY_S):
            state.code_at, state.codes = now, state.codes + 1
            try:
                code = await asyncio.to_thread(t.start_login)
                text = (f"⚠️ Port forwarding is down: the tunnel's GitHub sign-in has expired.\n🔑 Open {code['url']} "
                        f"and enter {code['code']} (valid about 15 minutes). The links work again a minute after.")
            except tunnel.TunnelError as exc:
                text = (f"⚠️ Port forwarding is down: the tunnel's GitHub sign-in has expired, and a sign-in code "
                        f"could not be made ({exc}). Send /portforward login to try again.")
            if state.codes == CODES_MAX:
                text += "\nNo more codes will come by themselves: /portforward login gives a new one."
            await asyncio.to_thread(_tell_owner, paths, text)
        return
    if state.lost:
        await asyncio.to_thread(t.restart_host)
        await asyncio.to_thread(t.apply)
        await asyncio.to_thread(_tell_owner, paths, "✅ Port forwarding is back: signed in again, the links work.")
    state.lost, state.code_at, state.codes = False, 0.0, 0
