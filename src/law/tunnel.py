"""Port forwarding without VS Code (owner 2026-12-11): LAW's own dev tunnel.

VS Code's port forwarding is Microsoft Dev Tunnels and stops when VS Code closes. LAW runs the same service through
Microsoft's `devtunnel` command-line tool (Homebrew cask `devtunnel`, free; installed by `law install`), signed in once
with GitHub. LAW keeps one persistent tunnel, so every port keeps the same address across restarts (a tldraw key for it
keeps working).

The owner's choices are kept in ~/LAW/state/tunnel.json, one entry per port: on or off, private (only the owner's
GitHub account can open it, the default) or public (anyone with the link), and how long it stays open (always, or a
number of hours from when it was turned on). `apply()` makes the real tunnel match: it removes ports that are off,
adds the ones that are on, sets their access, and runs the host as the launchd agent com.law6.tunnel while any port
is on. The API applies the choices at start (so ports that are on come back after a restart) and closes a port when
its hours are up. Controls: Console → Settings → Port forwarding, Tony's /portforward, `law tunnel`.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from law.paths import LawPaths

LABEL = "com.law6.tunnel"
DEFAULT_PORT = 8100  # the LAW Console (and the Draw tab through /draw-board)
LOGIN_HINT = "devtunnel user login -g"
DEVICE_URL_RE = re.compile(r"https://github\.com/login/device\S*")
DEVICE_CODE_RE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4})\b")


class TunnelError(RuntimeError):
    pass


Run = Callable[[list[str], float], subprocess.CompletedProcess[str]]


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TunnelError(f"{cmd[0]} did not run: {exc}") from exc


def devtunnel() -> str:
    found = shutil.which("devtunnel") or next(
        (p for p in ("/opt/homebrew/bin/devtunnel", "/usr/local/bin/devtunnel") if Path(p).exists()), None)
    if not found:
        raise TunnelError("the devtunnel tool is not installed: run ./install.sh (or brew install --cask devtunnel)")
    return found


def installed() -> bool:
    try:
        devtunnel()
    except TunnelError:
        return False
    return True


@dataclass
class Forward:
    port: int
    url: str
    already: bool  # the port was already on and served


def parse_port(arg: str) -> int:
    """`/portforward 3000`, `/portforward default` (the Console, 8100) or nothing."""
    word = arg.strip().lower()
    if word in ("", "default", "console"):
        return DEFAULT_PORT
    if not word.isdigit() or not 1 <= int(word) <= 65535:
        raise TunnelError(f"'{arg.strip()}' is not a port: use a number like 8100, or default")
    return int(word)


class Tunnel:
    """LAW's tunnel. `run` and `now` are replaceable for tests."""

    def __init__(self, paths: LawPaths, run: Run = _run, now: Callable[[], float] = time.time) -> None:
        self.paths = paths
        self.run = run
        self.now = now

    # ---- the owner's choices -------------------------------------------------------------------------------------

    @property
    def state_file(self) -> Path:
        return self.paths.state / "tunnel.json"

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.state_file.read_text())
        except (FileNotFoundError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("ports", {})
        return data

    def save(self, data: dict[str, Any]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        tmp.chmod(0o600)
        tmp.replace(self.state_file)

    def set_port(self, port: int, *, on: bool, public: bool, hours: float | None, old_port: int | None = None) -> None:
        """Add or change a port. `hours` None = open until turned off; otherwise it closes that long after now."""
        if not 1 <= port <= 65535:
            raise TunnelError(f"{port} is not a port number")
        if hours is not None and not 0 < hours <= 24 * 30:
            raise TunnelError("hours must be between 0 and 720 (30 days), or empty for always")
        data = self.load()
        ports = data["ports"]
        previous = ports.pop(str(old_port), None) if old_port not in (None, port) else ports.get(str(port))
        entry = dict(previous or {})
        entry.update(on=on, public=public, hours=hours,
                     until=(self.now() + hours * 3600) if on and hours is not None else None)
        ports[str(port)] = entry
        self.save(data)

    def remove_port(self, port: int) -> bool:
        data = self.load()
        found = data["ports"].pop(str(port), None) is not None
        self.save(data)
        return found

    # ---- devtunnel ------------------------------------------------------------------------------------------------

    def _dt(self, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        return self.run([devtunnel(), *args], timeout)

    def signed_in(self) -> bool:
        if not installed():
            return False
        done = self._dt("user", "show", timeout=20)
        # Only "Logged in as …" counts: "Not logged in." and "Login token expired." both exit 0 (seen 2026-12-16,
        # when an expired GitHub sign-in left the host running but refused by the relay).
        return done.returncode == 0 and re.search(r"^\s*logged in as\b", done.stdout, re.I | re.M) is not None

    def show(self, tunnel_id: str) -> dict[str, Any] | None:
        done = self._dt("show", tunnel_id, "--json")
        if done.returncode != 0:
            return None
        try:
            data = json.loads(done.stdout)
        except ValueError:
            return None
        tunnel = data.get("tunnel", data) if isinstance(data, dict) else None
        return tunnel if isinstance(tunnel, dict) else None

    def tunnel_id(self, data: dict[str, Any]) -> str:
        """LAW's persistent tunnel: the saved one if it still exists, else a new private one."""
        saved = data.get("id")
        if isinstance(saved, str) and saved and self.show(saved) is not None:
            return saved
        done = self._dt("create", "--json")
        if done.returncode != 0:
            raise TunnelError(f"could not create the tunnel: {(done.stderr or done.stdout).strip()[:300]}")
        try:
            created = json.loads(done.stdout)
            tunnel_id = str((created.get("tunnel") or created)["tunnelId"])
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise TunnelError(f"devtunnel create gave no tunnel id: {done.stdout[:300]}") from exc
        data["id"] = tunnel_id
        for entry in data["ports"].values():
            entry.pop("applied_public", None)  # a new tunnel starts private
            entry.pop("url", None)
        return tunnel_id

    @staticmethod
    def ports_of(tunnel: dict[str, Any]) -> dict[int, str]:
        """Port number -> its web address, from `devtunnel show --json`."""
        out: dict[int, str] = {}
        for port in tunnel.get("ports") or []:
            if not isinstance(port, dict) or not isinstance(port.get("portNumber"), int):
                continue
            uri = port.get("portUri") or (port.get("portForwardingUris") or [None])[0]
            if isinstance(uri, str):
                out[port["portNumber"]] = uri.rstrip("/")
        return out

    @staticmethod
    def hosts_connected(tunnel: dict[str, Any]) -> int:
        count = tunnel.get("hostConnections")
        return count if isinstance(count, int) else 0

    def _check(self, done: subprocess.CompletedProcess[str], what: str, ok_if: str = "") -> None:
        text = (done.stdout + done.stderr).lower()
        if done.returncode != 0 and not (ok_if and ok_if in text):
            raise TunnelError(f"could not {what}: {(done.stderr or done.stdout).strip()[:300]}")

    def _set_access(self, tunnel_id: str, port: int, public: bool) -> None:
        if public:
            self._check(self._dt("access", "create", tunnel_id, "-p", str(port), "--anonymous"),
                        f"make port {port} public")
        else:
            self._check(self._dt("access", "reset", tunnel_id, "-p", str(port)), f"make port {port} private")

    # ---- the host (launchd) ---------------------------------------------------------------------------------------

    @property
    def plist(self) -> Path:
        return self.paths.runtime / f"{LABEL}.plist"

    def _plist_body(self, tunnel_id: str) -> bytes:
        log = str(self.paths.logs / "tunnel.log")
        return plistlib.dumps({
            "Label": LABEL,
            "ProgramArguments": [devtunnel(), "host", tunnel_id],
            "KeepAlive": True,
            "RunAtLoad": True,
            "ThrottleInterval": 30,
            "StandardOutPath": log,
            "StandardErrorPath": log,
            "EnvironmentVariables": {"HOME": str(self.paths.user_home), "PATH": "/opt/homebrew/bin:/usr/bin:/bin"},
        })

    def _launchctl(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self.run(["launchctl", *args], 30)

    def hosting(self) -> bool:
        done = self._launchctl("print", f"gui/{os.getuid()}/{LABEL}")
        return done.returncode == 0 and re.search(r"\bstate = running\b", done.stdout) is not None

    def _start_host(self, tunnel_id: str, restart: bool) -> None:
        self.paths.runtime.mkdir(parents=True, exist_ok=True)
        self.paths.logs.mkdir(parents=True, exist_ok=True)
        body = self._plist_body(tunnel_id)
        changed = not self.plist.exists() or self.plist.read_bytes() != body
        loaded = self._launchctl("print", f"gui/{os.getuid()}/{LABEL}").returncode == 0
        if loaded and changed:
            self._launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
            loaded = False
        if changed:
            self.plist.write_bytes(body)
        if not loaded:
            self._check(self._launchctl("bootstrap", f"gui/{os.getuid()}", str(self.plist)), "start the tunnel host")
        elif restart:
            self._launchctl("kickstart", "-k", f"gui/{os.getuid()}/{LABEL}")

    def restart_host(self) -> None:
        """Restart the host so it picks up a fresh sign-in (it does not reconnect by itself once refused)."""
        self._launchctl("kickstart", "-k", f"gui/{os.getuid()}/{LABEL}")

    def _stop_host(self) -> None:
        self._launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")

    # ---- making the tunnel match the choices ----------------------------------------------------------------------

    def expired(self, data: dict[str, Any]) -> list[int]:
        """Turn off the ports whose hours are up; returns them."""
        now, closed = self.now(), []
        for port, entry in data["ports"].items():
            if entry.get("on") and entry.get("until") is not None and float(entry["until"]) <= now:
                entry.update(on=False, until=None)
                closed.append(int(port))
        return closed

    def due(self) -> bool:
        """Is a port's time up (cheap: reads the choices only)?"""
        now = self.now()
        return any(e.get("on") and e.get("until") is not None and float(e["until"]) <= now
                   for e in self.load()["ports"].values())

    def apply(self, wait_s: float = 45, sleep: Callable[[float], None] = time.sleep) -> list[int]:
        """Make the tunnel match the choices. Returns the ports closed because their hours were up."""
        data = self.load()
        closed = self.expired(data)
        wanted = {int(p): e for p, e in data["ports"].items() if e.get("on")}
        if not wanted:
            self._stop_host()
            self.save(data)
            return closed
        if not self.signed_in():
            self.save(data)
            raise TunnelError(f"devtunnel is not signed in (or its sign-in expired): send /portforward login, use "
                              f"Console → Settings → Port forwarding → Sign in, or run `{LOGIN_HINT}` on the Mac")
        tunnel_id = self.tunnel_id(data)
        current = self.ports_of(self.show(tunnel_id) or {})
        changed = False
        for port in current.keys() - wanted.keys():
            self._check(self._dt("port", "delete", tunnel_id, "-p", str(port)), f"close port {port}", "not found")
            entry = data["ports"].get(str(port))
            if entry is not None:
                entry.pop("applied_public", None)
            changed = True
        for port, entry in wanted.items():
            if port not in current:
                self._check(self._dt("port", "create", tunnel_id, "-p", str(port), "--protocol", "http"),
                            f"open port {port}", "already exists")
                entry.pop("applied_public", None)
                changed = True
            if entry.get("applied_public") != bool(entry.get("public")):
                if entry.get("public") or "applied_public" in entry:
                    self._set_access(tunnel_id, port, bool(entry.get("public")))
                entry["applied_public"] = bool(entry.get("public"))
        self.save(data)
        self._start_host(tunnel_id, restart=changed)
        deadline = time.monotonic() + wait_s
        while True:
            tunnel = self.show(tunnel_id) or {}
            urls = self.ports_of(tunnel)
            if wanted.keys() <= urls.keys() and self.hosts_connected(tunnel) > 0:
                for port, url in urls.items():
                    if str(port) in data["ports"]:
                        data["ports"][str(port)]["url"] = url
                self.save(data)
                return closed
            if time.monotonic() >= deadline:
                raise TunnelError(f"the tunnel host did not come up within {wait_s:.0f} s; see ~/LAW/logs/tunnel.log")
            sleep(2)

    def forward(self, port: int = DEFAULT_PORT, sleep: Callable[[float], None] = time.sleep) -> Forward:
        """Tony's /portforward: turn the port on (keeping its saved privacy and hours; new ports are private and stay
        open) and return its address. Does nothing to a port that is already on and served."""
        data = self.load()
        entry = data["ports"].get(str(port))
        if entry and entry.get("on") and entry.get("url") and self.hosting() and self.signed_in():
            return Forward(port, str(entry["url"]), already=True)
        if entry is None:
            self.set_port(port, on=True, public=False, hours=None)
        else:
            hours = entry.get("hours")
            self.set_port(port, on=True, public=bool(entry.get("public")),
                          hours=float(hours) if hours is not None else None)
        self.apply(sleep=sleep)
        url = self.load()["ports"][str(port)].get("url")
        if not url:
            raise TunnelError(f"port {port} has no address yet; see ~/LAW/logs/tunnel.log")
        return Forward(port, str(url), already=False)

    def status(self) -> dict[str, Any]:
        """For the Console and Tony: what is set and what runs (no network call)."""
        data = self.load()
        ports = [{"port": int(p), "on": bool(e.get("on")), "public": bool(e.get("public")),
                  "hours": e.get("hours"), "until": e.get("until"), "url": e.get("url")}
                 for p, e in sorted(data["ports"].items(), key=lambda kv: int(kv[0]))]
        return {"installed": installed(), "id": data.get("id"), "hosting": self.hosting(), "ports": ports}

    # ---- signing in (device code, so it works from the Console and over a tunnel) ---------------------------------

    def start_login(self, wait_s: float = 30) -> dict[str, str]:
        """Start `devtunnel user login -g -d` in the background; return the GitHub page and the code to enter there.
        The process finishes by itself once the owner has entered the code."""
        log = self.paths.logs / "tunnel-login.log"
        self.paths.logs.mkdir(parents=True, exist_ok=True)
        with log.open("w") as out:
            subprocess.Popen([devtunnel(), "user", "login", "-g", "-d"], stdout=out, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            text = log.read_text(errors="replace")
            code = DEVICE_CODE_RE.search(text)
            if code:
                url = DEVICE_URL_RE.search(text)
                return {"url": url.group(0) if url else "https://github.com/login/device", "code": code.group(1)}
            time.sleep(0.5)
        raise TunnelError("devtunnel gave no sign-in code; see ~/LAW/logs/tunnel-login.log")


def describe(status: dict[str, Any]) -> str:
    """Tony's summary of the ports."""
    lines = []
    for p in status["ports"]:
        state = "on" if p["on"] else "off"
        until = (time.strftime(" until %H:%M %d %b", time.localtime(p["until"])) if p.get("until") else
                 "" if not p["on"] else " (always)")
        access = "public" if p["public"] else "private"
        lines.append(f"• {p['port']}: {state}, {access}{until}" + (f"\n  {p['url']}" if p["on"] and p.get("url")
                                                                    else ""))
    return "\n".join(lines) or "No ports set up yet. Send /portforward default to open the Console."
