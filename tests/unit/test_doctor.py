"""`law doctor` decides healthy or not from ports, models, pinned versions and the queue; macOS permissions and the
optional services only inform. Probes are faked; nothing touches the network or the Mac."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from law import doctor, registry, secrets
from law.paths import LawPaths

REPO = Path(__file__).resolve().parents[2]
OPTIONAL = {"comfyui", "homepage", "portainer"}


@pytest.fixture
def mac(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    paths = LawPaths(repo=REPO, home=sandbox / "LAW", user_home=sandbox)
    reg = registry.load(paths.registry_file)
    for m in reg.llm_models:
        (paths.llm_models / m.id).mkdir(parents=True, exist_ok=True)
        (paths.llm_models / m.id / ".law-complete").write_text(m.revision)
    secrets.write(paths.env_file, {"LAW_TELEGRAM_TOKEN": "123:abc", "LAW_TELEGRAM_USER_IDS": "42,7"})
    state: dict[str, Any] = {"down": set(), "versions": {"opencode": reg.pins.opencode, "omlx": reg.pins.omlx},
                             "queue": {"queued": 1, "running": 0}}
    port_names = {getattr(reg.ports, n): n for n in ("valkey", "llm_internal", "llm_public", "law_api", "open_webui",
                                                      "searxng", "homepage", "portainer", "comfyui", "board")}
    monkeypatch.setattr(doctor, "_port_up", lambda port, host="127.0.0.1": port_names.get(port) not in state["down"])
    monkeypatch.setattr(doctor, "_automation_ok", lambda: False)
    monkeypatch.setattr(doctor, "_screen_ok", lambda p: True)
    monkeypatch.setattr(doctor, "_lan_ip", lambda: "192.168.1.20")
    monkeypatch.setattr(doctor, "_version", lambda cmd: state["versions"]["omlx" if cmd == ["omlx"] else "opencode"])

    class Resp:
        def json(self) -> Any:
            if state["queue"] is None:
                raise doctor.httpx.ConnectError("refused")
            return state["queue"]

    monkeypatch.setattr(doctor.httpx, "get", lambda url, timeout=5: Resp())

    def run() -> tuple[bool, str]:
        buf = io.StringIO()
        ok = doctor.run_doctor(paths, Console(file=buf, width=200))
        return ok, buf.getvalue()

    return type("Mac", (), {"run": staticmethod(run), "state": state, "paths": paths, "reg": reg})


def test_a_healthy_mac(mac: Any) -> None:
    ok, out = mac.run()
    assert ok and "all healthy" in out and "2 allowed id(s)" in out and "queued=1 running=0" in out
    assert "http://192.168.1.20:" in out and "not granted" in out  # Automation off only informs
    assert "Draw board" in out and f"http://192.168.1.20:{mac.reg.ports.board}" in out


def test_optional_services_may_be_down(mac: Any) -> None:
    mac.state["down"] = set(OPTIONAL)
    assert mac.run()[0]


@pytest.mark.parametrize("break_it,shown", [
    (lambda m: m.state["down"].add("llm_internal"), "down"),
    (lambda m: m.state["down"].add("board"), "down"),
    (lambda m: m.state["versions"].update(omlx="0.0.1"), "mismatch"),
    (lambda m: m.state.update(queue=None), "unreachable"),
    (lambda m: next(iter((m.paths.llm_models).glob("*/.law-complete"))).unlink(), "missing"),
])
def test_each_failure_makes_it_unhealthy(mac: Any, break_it: Any, shown: str) -> None:
    break_it(mac)
    ok, out = mac.run()
    assert not ok and shown in out and "some checks failed" in out
