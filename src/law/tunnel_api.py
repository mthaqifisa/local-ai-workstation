"""/tunnel routes for Console → Settings → Port forwarding, and the API's watch over open ports (law.tunnel)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException
from pydantic import BaseModel, Field

from law import tunnel
from law.paths import LawPaths

log = logging.getLogger(__name__)
WATCH_S = 60.0
SIGNIN_EVERY = 10  # rounds of the watch between sign-in checks while a port is on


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
    it also checks the GitHub sign-in every ten minutes: a lapsed sign-in leaves the host running but refused, so the
    owner is told once (with how to sign in again), and the host is restarted once the sign-in is back."""
    t = tunnel.Tunnel(paths)
    if any(p.get("on") for p in t.load()["ports"].values()):
        try:
            await asyncio.to_thread(t.apply)
        except tunnel.TunnelError as exc:
            log.warning("port forwarding not restored: %s", exc)
    lost = False
    n = 0
    while rounds is None or n < rounds:
        n += 1
        await asyncio.sleep(WATCH_S)
        try:
            if t.due():
                for port in await asyncio.to_thread(t.apply):
                    await asyncio.to_thread(_tell_owner, paths, f"🔒 Port {port} closed: its open time is up.")
            if n % SIGNIN_EVERY == 0 and any(p.get("on") for p in t.load()["ports"].values()):
                lost = await check_signin(paths, t, lost)
        except Exception as exc:  # the watch must outlive any one failure
            log.warning("port forwarding watch: %s", exc)


async def check_signin(paths: LawPaths, t: tunnel.Tunnel, lost: bool) -> bool:
    """One sign-in check; returns whether the sign-in is lost now."""
    if not await asyncio.to_thread(t.signed_in):
        if not lost:
            await asyncio.to_thread(_tell_owner, paths, "⚠️ Port forwarding is down: the tunnel's GitHub sign-in has "
                                    "expired. Send /portforward login for a code (or Console → Settings → Port "
                                    "forwarding → Sign in).")
        return True
    if lost:
        await asyncio.to_thread(t.restart_host)
        await asyncio.to_thread(t.apply)
        await asyncio.to_thread(_tell_owner, paths, "✅ Port forwarding is back: signed in again, the links work.")
    return False
