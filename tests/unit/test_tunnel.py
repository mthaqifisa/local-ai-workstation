"""law.tunnel and the /tunnel routes with a fake devtunnel and launchctl: never the real service."""

from __future__ import annotations

import json
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

import fakeredis
import httpx
import pytest

from law import tunnel
from law.api import create_app
from law.paths import LawPaths
from law.queue.store import JobStore


class FakeMac:
    """devtunnel and launchctl as the tunnel code sees them."""

    def __init__(self, signed_in: bool = True) -> None:
        self.signed_in = signed_in
        self.tunnels: dict[str, dict[int, str]] = {}
        self.public: set[int] = set()
        self.hosting = False
        self.calls: list[list[str]] = []
        self.kickstarts = 0

    def __call__(self, cmd: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        args = cmd[1:]

        def ok(out: str = "") -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, out, "")

        def fail(err: str) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 1, "", err)

        if cmd[0] == "launchctl":
            if args[0] == "print":
                return ok("state = running") if self.hosting else fail("not found")
            if args[0] == "bootstrap":
                self.hosting = True
            elif args[0] == "bootout":
                self.hosting = False
            elif args[0] == "kickstart":
                self.kickstarts += 1
            return ok()
        if args[:2] == ["user", "show"]:
            return ok("Logged in as you using GitHub.") if self.signed_in else ok("Not logged in.")
        if args[0] == "create":
            self.tunnels["abc12.asse"] = {}
            return ok(json.dumps({"tunnel": {"tunnelId": "abc12.asse"}}))
        if args[0] == "show":
            ports = self.tunnels.get(args[1])
            if ports is None:
                return fail("Tunnel not found")
            listed = [{"portNumber": p, "portUri": u} for p, u in ports.items()]
            return ok(json.dumps({"tunnel": {"tunnelId": args[1], "ports": listed,
                                             "hostConnections": 1 if self.hosting else 0}}))
        port = int(args[args.index("-p") + 1]) if "-p" in args else 0
        if args[:2] == ["port", "create"]:
            self.tunnels[args[2]][port] = f"https://abc12-{port}.asse.devtunnels.ms/"
            return ok()
        if args[:2] == ["port", "delete"]:
            self.tunnels[args[2]].pop(port, None)
            self.public.discard(port)
            return ok()
        if args[:2] == ["access", "create"] and "--anonymous" in args:
            self.public.add(port)
            return ok()
        if args[:2] == ["access", "reset"]:
            self.public.discard(port)
            return ok()
        return fail(f"unexpected {args}")


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture()
def paths(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> LawPaths:
    monkeypatch.setattr(tunnel, "devtunnel", lambda: "devtunnel")
    monkeypatch.setattr(tunnel, "installed", lambda: True)
    return LawPaths.from_env()


def no_wait(_s: float) -> None:
    return None


def test_first_forward_creates_one_private_tunnel_and_hosts_it(paths: LawPaths) -> None:
    mac = FakeMac()
    fwd = tunnel.Tunnel(paths, mac).forward(8100, sleep=no_wait)
    assert (fwd.port, fwd.url, fwd.already) == (8100, "https://abc12-8100.asse.devtunnels.ms", False)
    saved = json.loads((paths.state / "tunnel.json").read_text())
    assert saved["id"] == "abc12.asse" and saved["ports"]["8100"]["on"] and not saved["ports"]["8100"]["public"]
    assert mac.public == set() and not any("--anonymous" in c for c in mac.calls)  # private unless asked
    plist = (paths.runtime / f"{tunnel.LABEL}.plist").read_bytes()
    assert b"<string>host</string>" in plist and b"abc12.asse" in plist


def test_already_forwarded_does_nothing_and_the_address_stays(paths: LawPaths) -> None:
    mac = FakeMac()
    t = tunnel.Tunnel(paths, mac)
    first = t.forward(8100, sleep=no_wait)
    calls = len(mac.calls)
    again = t.forward(8100, sleep=no_wait)
    assert again.already and again.url == first.url
    assert not any(c[0] != "launchctl" or c[1] != "print" for c in mac.calls[calls:])
    assert sum(1 for c in mac.calls if c[1:2] == ["create"]) == 1  # the same tunnel, so the same address


def test_public_off_port_change_and_restart(paths: LawPaths) -> None:
    mac = FakeMac()
    t = tunnel.Tunnel(paths, mac)
    t.forward(8100, sleep=no_wait)
    t.set_port(3000, on=True, public=True, hours=None)
    t.apply(sleep=no_wait)
    assert set(mac.tunnels["abc12.asse"]) == {8100, 3000} and mac.public == {3000} and mac.kickstarts == 1
    t.set_port(3000, on=True, public=False, hours=None)  # back to private
    t.apply(sleep=no_wait)
    assert mac.public == set()
    t.set_port(3001, on=True, public=False, hours=None, old_port=3000)  # a new port number
    t.apply(sleep=no_wait)
    assert set(mac.tunnels["abc12.asse"]) == {8100, 3001} and "3000" not in t.load()["ports"]
    t.set_port(3001, on=False, public=False, hours=None)  # off: closed but remembered
    t.apply(sleep=no_wait)
    assert set(mac.tunnels["abc12.asse"]) == {8100} and t.load()["ports"]["3001"]["on"] is False
    mac.hosting = False  # the Mac restarted: the API applies the choices again and the same links come back
    t.apply(sleep=no_wait)
    assert mac.hosting and t.load()["ports"]["8100"]["url"] == "https://abc12-8100.asse.devtunnels.ms"
    t.set_port(8100, on=False, public=False, hours=None)  # nothing on: the host stops
    t.apply(sleep=no_wait)
    assert not mac.hosting


def test_a_port_with_hours_closes_when_they_are_up(paths: LawPaths) -> None:
    mac, clock = FakeMac(), Clock()
    t = tunnel.Tunnel(paths, mac, now=clock)
    t.set_port(8100, on=True, public=False, hours=2)
    t.apply(sleep=no_wait)
    assert t.load()["ports"]["8100"]["until"] == clock.t + 7200 and not t.due()
    clock.t += 7199
    assert not t.due()
    clock.t += 2
    assert t.due() and t.apply(sleep=no_wait) == [8100]
    assert not mac.hosting and t.load()["ports"]["8100"] | {"url": None} == {
        "on": False, "public": False, "hours": 2, "until": None, "applied_public": False, "url": None}
    assert t.forward(8100, sleep=no_wait).url  # turning it on again gives it its hours again
    assert t.load()["ports"]["8100"]["until"] == clock.t + 7200


def test_not_signed_in_bad_input_and_a_host_that_never_connects(paths: LawPaths) -> None:
    with pytest.raises(tunnel.TunnelError, match="devtunnel user login -g"):
        tunnel.Tunnel(paths, FakeMac(signed_in=False)).forward(8100)
    t = tunnel.Tunnel(paths, FakeMac())
    with pytest.raises(tunnel.TunnelError, match="not a port number"):
        t.set_port(70000, on=True, public=False, hours=None)
    with pytest.raises(tunnel.TunnelError, match="hours"):
        t.set_port(8100, on=True, public=False, hours=0)
    assert tunnel.parse_port("default") == tunnel.parse_port("") == 8100
    assert tunnel.parse_port(" 3000 ") == 3000
    with pytest.raises(tunnel.TunnelError, match="not a port"):
        tunnel.parse_port("console please")
    mac = FakeMac()

    def stuck(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        done = mac(cmd, timeout)
        if cmd[:2] == ["devtunnel", "show"] and done.returncode == 0:
            data = json.loads(done.stdout)
            data["tunnel"]["hostConnections"] = 0
            return subprocess.CompletedProcess(cmd, 0, json.dumps(data), "")
        return done

    slow = tunnel.Tunnel(paths, stuck)
    slow.set_port(8100, on=True, public=False, hours=None)
    with pytest.raises(tunnel.TunnelError, match=r"tunnel\.log"):
        slow.apply(wait_s=0, sleep=no_wait)


def test_tony_summary() -> None:
    text = tunnel.describe({"ports": [
        {"port": 8100, "on": True, "public": False, "hours": None, "until": None, "url": "https://x-8100.example"},
        {"port": 3000, "on": False, "public": True, "hours": 2, "until": None, "url": None}]})
    assert "8100: on, private (always)\n  https://x-8100.example" in text and "3000: off, public" in text
    assert "No ports" in tunnel.describe({"ports": []})


@pytest.fixture()
async def client(paths: LawPaths, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[httpx.AsyncClient, FakeMac]]:
    mac = FakeMac()
    real = tunnel.Tunnel.__init__

    def init(self: tunnel.Tunnel, p: LawPaths, run: tunnel.Run = mac, now: object = None) -> None:
        real(self, p, mac)

    monkeypatch.setattr(tunnel.Tunnel, "__init__", init)
    monkeypatch.setattr(tunnel.time, "sleep", no_wait)
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    app = create_app(paths, store=store, resolve=lambda job: job)
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://law") as http,
        app.router.lifespan_context(app),
    ):
        yield http, mac
    await store.close()


async def test_console_routes(client: tuple[httpx.AsyncClient, FakeMac]) -> None:
    http, mac = client
    assert (await http.get("/tunnel")).json() == {"installed": True, "id": None, "hosting": False, "ports": [],
                                                  "signed_in": True}
    put = (await http.put("/tunnel/ports/8100", json={"on": True, "public": False, "hours": 4})).json()
    assert put["error"] is None and put["hosting"] and put["ports"][0]["url"].endswith("-8100.asse.devtunnels.ms")
    moved = (await http.put("/tunnel/ports/8100", json={"on": True, "public": True, "new_port": 8200})).json()
    assert [p["port"] for p in moved["ports"]] == [8200] and mac.public == {8200}
    assert (await http.put("/tunnel/ports/8200", json={"hours": 0})).status_code == 422
    gone = (await http.delete("/tunnel/ports/8200")).json()
    assert gone["ports"] == [] and not gone["hosting"]
    assert (await http.delete("/tunnel/ports/8200")).status_code == 404
    mac.signed_in = False
    failed = (await http.put("/tunnel/ports/8100", json={"on": True})).json()
    assert "not signed in" in failed["error"] and failed["ports"][0]["on"]  # the choice is kept for later
