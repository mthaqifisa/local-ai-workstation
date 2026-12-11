"""Forward a port of this Mac to the internet through a private dev tunnel, without VS Code (owner 2026-12-11).

VS Code's port forwarding is Microsoft Dev Tunnels, and it stops when VS Code closes. LAW uses the same service
through Microsoft's `devtunnel` command-line tool (Homebrew cask `devtunnel`, free), signed in once by the owner with
GitHub (`devtunnel user login -g`). LAW keeps one persistent tunnel (its id in ~/LAW/state/tunnel.json), so the
address stays the same across restarts and a tldraw key for it keeps working. The tunnel stays private: only the
owner's own GitHub account can open it, as with VS Code.

The host runs as the launchd agent com.law6.tunnel, started only on the owner's command (`/portforward` in Telegram,
`law tunnel` on the Mac); it is kept alive while it runs and is not started at login.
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
        raise TunnelError("the devtunnel tool is not installed: brew install --cask devtunnel")
    return found


@dataclass
class Forward:
    port: int
    url: str
    already: bool  # the tunnel was already hosting this port


class Tunnel:
    """The owner's LAW tunnel. `run` is replaceable for tests."""

    def __init__(self, paths: LawPaths, run: Run = _run) -> None:
        self.paths = paths
        self.run = run

    # ---- devtunnel ----

    def _dt(self, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        return self.run([devtunnel(), *args], timeout)

    def signed_in(self) -> bool:
        done = self._dt("user", "show")
        return done.returncode == 0 and "not logged in" not in (done.stdout + done.stderr).lower()

    @property
    def state_file(self) -> Path:
        return self.paths.state / "tunnel.json"

    def _saved_id(self) -> str | None:
        try:
            value = json.loads(self.state_file.read_text()).get("id")
        except (FileNotFoundError, ValueError, AttributeError):
            return None
        return value if isinstance(value, str) and value else None

    def _save_id(self, tunnel_id: str) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps({"id": tunnel_id}, indent=2) + "\n")
        self.state_file.chmod(0o600)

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

    def tunnel_id(self) -> str:
        """LAW's persistent tunnel: the saved one if it still exists, else a new private one."""
        saved = self._saved_id()
        if saved and self.show(saved) is not None:
            return saved
        done = self._dt("create", "--json")
        if done.returncode != 0:
            raise TunnelError(f"could not create the tunnel: {(done.stderr or done.stdout).strip()[:300]}")
        try:
            data = json.loads(done.stdout)
            tunnel_id = str((data.get("tunnel") or data)["tunnelId"])
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise TunnelError(f"devtunnel create gave no tunnel id: {done.stdout[:300]}") from exc
        self._save_id(tunnel_id)
        return tunnel_id

    @staticmethod
    def ports_of(tunnel: dict[str, Any]) -> dict[int, str]:
        """Port number -> its web address, from `devtunnel show --json`."""
        out: dict[int, str] = {}
        for port in tunnel.get("ports") or []:
            if not isinstance(port, dict) or not isinstance(port.get("portNumber"), int):
                continue
            uri = port.get("portUri") or port.get("portForwardingUris", [None])[0]
            if isinstance(uri, str):
                out[port["portNumber"]] = uri.rstrip("/")
        return out

    @staticmethod
    def hosts_connected(tunnel: dict[str, Any]) -> int:
        count = tunnel.get("hostConnections")
        return count if isinstance(count, int) else 0

    def add_port(self, tunnel_id: str, port: int) -> None:
        done = self._dt("port", "create", tunnel_id, "-p", str(port), "--protocol", "http")
        if done.returncode != 0 and "already exists" not in (done.stdout + done.stderr).lower():
            raise TunnelError(f"could not add port {port}: {(done.stderr or done.stdout).strip()[:300]}")

    # ---- the host (launchd) ----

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

    def hosting(self) -> bool:
        done = self.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], 15)
        return done.returncode == 0 and re.search(r"\bstate = running\b", done.stdout) is not None

    def start_host(self, tunnel_id: str, restart: bool) -> None:
        """Load the host agent, or restart it so it serves a port added since it started."""
        self.paths.runtime.mkdir(parents=True, exist_ok=True)
        self.paths.logs.mkdir(parents=True, exist_ok=True)
        body = self._plist_body(tunnel_id)
        changed = not self.plist.exists() or self.plist.read_bytes() != body
        loaded = self.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], 15).returncode == 0
        if loaded and changed:
            self.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], 30)
            loaded = False
        if changed:
            self.plist.write_bytes(body)
        if not loaded:
            done = self.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(self.plist)], 30)
            if done.returncode != 0:
                raise TunnelError(f"could not start the tunnel host: {(done.stderr or done.stdout).strip()[:300]}")
        elif restart:
            self.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LABEL}"], 30)

    def stop(self) -> bool:
        """Stop hosting (the tunnel and its address are kept for next time)."""
        return self.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], 30).returncode == 0

    # ---- the whole step ----

    def forward(self, port: int = DEFAULT_PORT, wait_s: float = 45, sleep: Callable[[float], None] = time.sleep,
                ) -> Forward:
        """Make `port` reachable through LAW's tunnel and return its address. Does nothing when it already is."""
        if not 1 <= port <= 65535:
            raise TunnelError(f"{port} is not a port number")
        if not self.signed_in():
            raise TunnelError(f"devtunnel is not signed in: on the Mac run `{LOGIN_HINT}` once (GitHub)")
        tunnel_id = self.tunnel_id()
        tunnel = self.show(tunnel_id) or {}
        ports = self.ports_of(tunnel)
        if port in ports and self.hosting() and self.hosts_connected(tunnel) > 0:
            return Forward(port, ports[port], already=True)
        new_port = port not in ports
        if new_port:
            self.add_port(tunnel_id, port)
        self.start_host(tunnel_id, restart=new_port)
        deadline = time.monotonic() + wait_s
        while True:
            tunnel = self.show(tunnel_id) or {}
            ports = self.ports_of(tunnel)
            if port in ports and self.hosts_connected(tunnel) > 0:
                return Forward(port, ports[port], already=False)
            if time.monotonic() >= deadline:
                raise TunnelError(f"the tunnel host did not come up within {wait_s:.0f} s; see ~/LAW/logs/tunnel.log")
            sleep(2)


def parse_port(arg: str) -> int:
    """`/portforward 3000`, `/portforward default` (the Console, 8100) or nothing."""
    word = arg.strip().lower()
    if word in ("", "default", "console"):
        return DEFAULT_PORT
    if not word.isdigit():
        raise TunnelError(f"'{arg.strip()}' is not a port: use a number like 8100, or default")
    return int(word)
