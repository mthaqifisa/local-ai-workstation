"""law.tunnel with a fake devtunnel and launchctl: never the real service."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from law import tunnel
from law.paths import LawPaths


class FakeMac:
    """devtunnel and launchctl as the tunnel code sees them."""

    def __init__(self, signed_in: bool = True) -> None:
        self.signed_in = signed_in
        self.tunnels: dict[str, dict[int, str]] = {}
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
        if args[:2] == ["port", "create"]:
            port = int(args[args.index("-p") + 1])
            self.tunnels[args[2]][port] = f"https://abc12-{port}.asse.devtunnels.ms/"
            return ok()
        return fail(f"unexpected {args}")


@pytest.fixture()
def paths(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> LawPaths:
    monkeypatch.setattr(tunnel, "devtunnel", lambda: "devtunnel")
    return LawPaths.from_env()


def test_first_forward_creates_one_private_tunnel_and_hosts_it(paths: LawPaths) -> None:
    mac = FakeMac()
    fwd = tunnel.Tunnel(paths, mac).forward(8100, sleep=lambda _s: None)
    assert (fwd.port, fwd.url, fwd.already) == (8100, "https://abc12-8100.asse.devtunnels.ms", False)
    assert json.loads((paths.state / "tunnel.json").read_text()) == {"id": "abc12.asse"}
    assert ["devtunnel", "create", "--json"] in mac.calls  # private: no --allow-anonymous anywhere
    assert not any("--allow-anonymous" in c or "-a" in c for c in mac.calls)
    plist = (paths.runtime / f"{tunnel.LABEL}.plist").read_bytes()
    assert b"<string>host</string>" in plist and b"abc12.asse" in plist


def test_already_forwarded_does_nothing_and_the_address_stays(paths: LawPaths) -> None:
    mac = FakeMac()
    t = tunnel.Tunnel(paths, mac)
    first = t.forward(8100, sleep=lambda _s: None)
    calls = len(mac.calls)
    again = t.forward(8100, sleep=lambda _s: None)
    assert again.already and again.url == first.url
    assert not any(c[0] == "launchctl" and c[1] in ("bootstrap", "kickstart") for c in mac.calls[calls:])
    assert sum(1 for c in mac.calls if c[1:2] == ["create"]) == 1  # the same tunnel, so the same address


def test_a_new_port_restarts_the_host_and_after_a_reboot_it_comes_back(paths: LawPaths) -> None:
    mac = FakeMac()
    t = tunnel.Tunnel(paths, mac)
    t.forward(8100, sleep=lambda _s: None)
    other = t.forward(3000, sleep=lambda _s: None)
    assert other.url == "https://abc12-3000.asse.devtunnels.ms" and mac.kickstarts == 1
    mac.hosting = False  # the Mac restarted: the host is not running, the tunnel and its ports are kept
    back = t.forward(8100, sleep=lambda _s: None)
    assert not back.already and back.url == "https://abc12-8100.asse.devtunnels.ms"


def test_not_signed_in_and_bad_ports_say_what_to_do(paths: LawPaths) -> None:
    with pytest.raises(tunnel.TunnelError, match="devtunnel user login -g"):
        tunnel.Tunnel(paths, FakeMac(signed_in=False)).forward(8100)
    with pytest.raises(tunnel.TunnelError, match="not a port number"):
        tunnel.Tunnel(paths, FakeMac()).forward(70000)
    assert tunnel.parse_port("default") == tunnel.parse_port("") == 8100
    assert tunnel.parse_port(" 3000 ") == 3000
    with pytest.raises(tunnel.TunnelError, match="not a port"):
        tunnel.parse_port("console please")


def test_a_host_that_never_connects_times_out_with_the_log(paths: LawPaths) -> None:
    mac = FakeMac()

    def stuck(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        done = mac(cmd, timeout)
        if cmd[:2] == ["devtunnel", "show"] and done.returncode == 0:
            data = json.loads(done.stdout)
            data["tunnel"]["hostConnections"] = 0
            return subprocess.CompletedProcess(cmd, 0, json.dumps(data), "")
        return done

    with pytest.raises(tunnel.TunnelError, match=r"tunnel\.log"):
        tunnel.Tunnel(paths, stuck).forward(8100, wait_s=0, sleep=lambda _s: None)
