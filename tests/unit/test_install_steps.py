"""Installer steps that change the machine (Homebrew, the law venv, the calculator, model downloads), driven against a
scripted SysAPI: what each step plans, the commands it runs, what it records, and how it fails."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from law import registry
from law.install import steps
from law.install.steps import Brew, CalcEnv, Ctx, LawVenv, Models
from law.paths import LawPaths
from law.sysapi import Result, SysAPI

REPO = Path(__file__).resolve().parents[2]


class ScriptedSys(SysAPI):
    """Answers each command by its first matching prefix; records every call."""

    def __init__(self, answers: dict[tuple[str, ...], Result] | None = None,
                 effects: dict[tuple[str, ...], Any] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.answers = answers or {}
        self.effects = effects or {}
        self.loaded: set[str] = set()

    def run(self, cmd, *, env=None, timeout=1800, cwd=None):  # type: ignore[no-untyped-def,override]
        self.calls.append(list(cmd))
        for prefix, effect in self.effects.items():
            if tuple(cmd[:len(prefix)]) == prefix:
                effect(cmd)
        for prefix, res in self.answers.items():
            if tuple(cmd[:len(prefix)]) == prefix:
                return res
        return Result(0, "")

    def launchd_loaded(self, label: str) -> bool:
        return label in self.loaded


def _ctx(sandbox: Path, sys: SysAPI, profile: str = "full") -> Ctx:
    paths = LawPaths(repo=REPO, home=sandbox / "LAW", user_home=sandbox)
    for d in (paths.state, paths.runtime, paths.cache, paths.llm_models):
        d.mkdir(parents=True, exist_ok=True)
    c = Ctx(paths, registry.load(paths.registry_file), sys)
    c.profile = profile
    return c


def test_brew_bundle_runs_only_when_something_is_missing(sandbox: Path) -> None:
    fine = ScriptedSys({("brew", "--cellar"): Result(1, "")})
    assert Brew(_ctx(sandbox, fine)).plan() == []
    short = ScriptedSys({("brew", "bundle", "check"): Result(1, "missing"), ("brew", "--cellar"): Result(1, "")})
    assert Brew(_ctx(sandbox, short)).plan() == ["brew bundle install (missing packages)"]
    broken = ScriptedSys({("brew", "bundle", "install"): Result(1, "Error: no bottle")})
    with pytest.raises(RuntimeError, match="no bottle"):
        Brew(_ctx(sandbox, broken)).apply()


def test_brew_rebuilds_a_formula_installed_without_its_options(sandbox: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    c = _ctx(sandbox, ScriptedSys())
    brew = Brew(c)
    wanted = brew.wanted_options()
    if not wanted:
        pytest.skip("the Brewfile installs nothing with build options")
    name, opts = next(iter(wanted.items()))
    cellar = sandbox / "Cellar" / name.rsplit("/", 1)[-1]
    (cellar / "1.0").mkdir(parents=True)
    (cellar / "1.0" / "INSTALL_RECEIPT.json").write_text(json.dumps({"used_options": []}))
    sys = ScriptedSys({("brew", "--cellar"): Result(0, str(cellar))})
    c = _ctx(sandbox, sys)
    label = c.reg.services.get(name.rsplit("/", 1)[-1])
    if label is not None and label.label:
        sys.loaded.add(label.label)
    assert f"reinstall {name} with {' '.join(opts)}" in Brew(c).plan()
    monkeypatch.setattr(steps, "jobs_running", lambda reg: 1)
    Brew(c).apply()
    assert not [cmd for cmd in sys.calls if cmd[:2] == ["brew", "reinstall"]]  # postponed under running jobs
    monkeypatch.setattr(steps, "jobs_running", lambda reg: 0)
    Brew(c).apply()
    assert ["brew", "reinstall", name, *opts] in sys.calls
    if label is not None and label.label:
        assert any(cmd[:3] == ["launchctl", "kickstart", "-k"] for cmd in sys.calls)
    (cellar / "1.0" / "INSTALL_RECEIPT.json").write_text(json.dumps({"used_options": opts}))
    assert Brew(c).missing_options() == {}
    failing = ScriptedSys({("brew", "--cellar"): Result(0, str(cellar)), ("brew", "reinstall"): Result(1, "boom")})
    (cellar / "1.0" / "INSTALL_RECEIPT.json").write_text(json.dumps({"used_options": []}))
    with pytest.raises(RuntimeError, match="reinstall"):
        Brew(_ctx(sandbox, failing)).apply()


def test_law_venv_syncs_and_writes_the_law_shim(sandbox: Path) -> None:
    out_of_date = ScriptedSys({("uv", "sync", "--locked", "--check"): Result(1, "would change")})
    c = _ctx(sandbox, out_of_date)
    step = LawVenv(c)
    assert step.plan() == ["uv sync law-venv", f"write {step.shim}"]
    step.apply()
    assert step.shim.read_text() == f'#!/bin/sh\nexec "{step.venv}/bin/law" "$@"\n'
    assert step.shim.stat().st_mode & 0o111
    assert step.verify() == ["law-venv has no law entry point"]
    (step.venv / "bin").mkdir(parents=True)
    (step.venv / "bin" / "law").write_text("")
    assert step.verify() == [] and LawVenv(_ctx(sandbox, ScriptedSys())).plan() == []
    with pytest.raises(RuntimeError, match="resolution failed"):
        LawVenv(_ctx(sandbox, ScriptedSys({("uv", "sync"): Result(1, "resolution failed")}))).apply()


def test_the_calculator_env_installs_its_pins_and_tonys_extras_once(sandbox: Path) -> None:
    sys = ScriptedSys()
    c = _ctx(sandbox, sys)
    (c.paths.state / "calc-extra.txt").write_text("statsmodels\nnetworkx\n")
    step = CalcEnv(c)
    assert step.plan()
    step.apply()
    pip = next(cmd for cmd in sys.calls if cmd[:3] == ["uv", "pip", "install"])
    assert "numpy==2.5.4" in pip and pip[-2:] == ["networkx", "statsmodels"]
    (step.venv / "bin").mkdir(parents=True)
    (step.venv / "bin" / "python").write_text("")
    assert step.verify() == []
    (c.paths.state / "calc-extra.txt").write_text("statsmodels\nnetworkx\npolars\n")  # Tony added one
    assert step.plan()
    with pytest.raises(RuntimeError, match="no matching distribution"):
        CalcEnv(_ctx(sandbox, ScriptedSys({("uv", "pip"): Result(1, "no matching distribution")}))).apply()


def test_models_download_at_their_pinned_revision_and_are_marked_complete(sandbox: Path) -> None:
    def weights(cmd: list[str]) -> None:
        dest = Path(cmd[cmd.index("--local-dir") + 1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "model.safetensors").write_text("w")

    sys = ScriptedSys(effects={(str(sandbox / "LAW" / "runtime" / "bin" / "hf"),): weights})
    c = _ctx(sandbox, sys, profile="small")
    step = Models(c)
    planned = step.plan()
    small = [m for m in c.reg.llm_models if m.lane == "light" and m.roles]
    assert len(planned) == len(small) and all("download" in p for p in planned)
    step.apply()
    assert step.plan() == [] and len(sys.calls) == len(small)
    for m in small:
        assert (c.paths.llm_models / m.id / ".law-complete").read_text().strip() == m.revision
        assert any(cmd[2:5] == [m.repo, "--revision", m.revision] for cmd in sys.calls)
    step.apply()
    assert len(sys.calls) == len(small)  # complete models are not fetched again
    empty = _ctx(sandbox / "other", ScriptedSys(), profile="small")
    if small:
        with pytest.raises(RuntimeError, match="no weights"):
            Models(empty).apply()
        failing = _ctx(sandbox / "third", ScriptedSys({(str(sandbox / "third" / "LAW" / "runtime" / "bin" / "hf"),):
                                                       Result(1, "401 Unauthorized")}), profile="small")
        with pytest.raises(RuntimeError, match="401"):
            Models(failing).apply()


def test_services_write_the_proxy_config_and_install_every_launchd_agent(sandbox: Path,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    from law.install import launchd

    class Launchd(ScriptedSys):
        def launchd_bootstrap(self, plist: Path) -> Result:
            self.loaded.add(plist.stem)
            return Result(0, "")

        def launchd_bootout(self, label: str) -> Result:
            self.loaded.discard(label)
            return Result(0, "")

    sys = Launchd()
    c = _ctx(sandbox, sys)
    c.paths.config.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(steps, "jobs_running", lambda reg: 0)
    services = steps.Services(c)
    labels = [a.label for a in services.agents()]
    assert "com.law6.telegram" not in labels  # no Telegram token: no bot
    planned = services.plan()
    assert planned[0] == f"write {c.paths.config / 'Caddyfile'}" and len(planned) == 1 + len(labels)
    services.apply()
    caddy = (c.paths.config / "Caddyfile").read_text()
    assert f"http://:{c.reg.ports.llm_public}" in caddy and f"{c.reg.ports.llm_internal}" in caddy
    assert "admin off" in caddy and "flush_interval -1" in caddy  # streams pass through unbuffered
    # the board over HTTPS for the iPad mic: Caddy's local CA, kept under ~/LAW, never in the Mac's trust store
    assert f":{c.reg.ports.board_tls} {{" in caddy and "tls internal" in caddy and "skip_install_trust" in caddy
    assert f"reverse_proxy {c.reg.network.loopback}:{c.reg.ports.board}" in caddy
    assert f"storage file_system {c.paths.data / 'caddy'}" in caddy and "auto_https disable_redirects" in caddy
    assert all(launchd.plist_path(c.paths, label).exists() for label in labels)
    assert set(labels) <= sys.loaded and services.plan() == []
    kicks = lambda: [x for x in sys.calls if x[:2] == ["launchctl", "kickstart"]]  # noqa: E731
    assert kicks() == []  # first install: Caddy starts with the file
    monkeypatch.setattr(steps, "lan_hostname", lambda _sys: "my-mac.local")  # the Mac was renamed
    assert services.plan() == [f"write {c.paths.config / 'Caddyfile'}"]
    services.apply()
    assert len(kicks()) == 1 and kicks()[0][-1].endswith("com.law6.caddy")  # no admin API: restarted to read it
    assert "https://my-mac.local:" in (c.paths.config / "Caddyfile").read_text() and services.plan() == []
    sys.loaded.discard(labels[0])  # an agent someone unloaded
    assert services.plan() == [f"load launchd agent {labels[0]}"]
    monkeypatch.setattr(steps, "wait_port", lambda port, seconds: port != c.reg.ports.law_api)
    assert services.verify() == [f"{labels[0]} not loaded", f"api not listening on :{c.reg.ports.law_api}"]
    from law import secrets

    secrets.write(c.paths.env_file, {"LAW_TELEGRAM_TOKEN": "123:abc"})
    assert any(a.label.endswith("telegram") for a in steps.Services(c).agents())


def test_compose_pulls_missing_images_one_by_one_with_retries_then_starts(sandbox: Path,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(steps.time, "sleep", lambda s: None)
    pulls: dict[str, int] = {}

    def pull(cmd: list[str]) -> None:
        pulls[cmd[-1]] = pulls.get(cmd[-1], 0) + 1

    class Docker(ScriptedSys):
        def run(self, cmd, *, env=None, timeout=1800, cwd=None):  # type: ignore[no-untyped-def,override]
            if cmd[:3] == ["docker", "pull", "-q"]:
                pull(cmd)
                self.calls.append(list(cmd))
                return Result(0 if pulls[cmd[-1]] >= 2 else 1, "TLS handshake timeout")  # fails once each
            return super().run(cmd, env=env, timeout=timeout, cwd=cwd)

    sys = Docker({("docker-compose", "-f"): Result(0, ""), ("docker", "image", "inspect", "searxng:1"): Result(0, ""),
                  ("docker", "image", "inspect"): Result(1, "")})
    sys.answers = {**{("docker-compose", "-f", str(REPO / "compose.yaml"), "config", "--images"):
                      Result(0, "openwebui:1\nsearxng:1\nhomepage:1\nlaw6-board:local\n")}, **sys.answers}
    c = _ctx(sandbox, sys)
    c.paths.config.mkdir(parents=True, exist_ok=True)
    compose = steps.Compose(c)
    planned = compose.plan()
    assert "docker compose up -d" in planned and any(p.startswith("write homepage/") for p in planned)
    compose.apply()
    assert pulls == {"openwebui:1": 2, "homepage:1": 2}  # searxng:1 was already there; each retried once
    assert any(cmd[-4:] == ["up", "-d", "--build", "--remove-orphans"] for cmd in sys.calls)
    assert (c.paths.state / "compose.stamp").exists()
    assert (c.paths.config / "homepage" / "services.yaml").is_file()

    offline = ScriptedSys({("docker-compose", "-f", str(REPO / "compose.yaml"), "config", "--images"):
                           Result(0, "x:1\n"), ("docker", "image", "inspect"): Result(1, ""),
                           ("docker", "pull"): Result(1, "no network")})
    off_ctx = _ctx(sandbox / "offline", offline)
    off_ctx.paths.config.mkdir(parents=True, exist_ok=True)
    with pytest.raises(RuntimeError, match="could not pull x:1 after 4 attempts"):
        steps.Compose(off_ctx).apply()
    broken = ScriptedSys({("docker-compose", "-f", str(REPO / "compose.yaml"), "config"): Result(1, "bad yaml")})
    b_ctx = _ctx(sandbox / "broken", broken)
    b_ctx.paths.config.mkdir(parents=True, exist_ok=True)
    with pytest.raises(RuntimeError, match="bad yaml"):
        steps.Compose(b_ctx).apply()


def test_compose_runs_the_draw_board_and_rebuilds_it_when_its_sources_change(sandbox: Path) -> None:
    c = _ctx(sandbox, ScriptedSys({("docker-compose", "-f"): Result(0, "")}))
    compose = steps.Compose(c)
    env = compose.env()
    assert env["BOARD_PORT"] == str(c.reg.ports.board) and env["LAW_API_PORT"] == str(c.reg.ports.law_api)
    assert "law-board" in steps.COMPOSE_SERVICES
    tile = compose.homepage_files()["services.yaml"]
    assert "Draw (whiteboard)" in tile and f":{c.reg.ports.board}/healthz" in tile and "/console#draw" in tile

    src = sandbox / "board"
    (src / "src").mkdir(parents=True)
    (src / "src" / "a.ts").write_text("one")
    (src / "node_modules" / "x").mkdir(parents=True)
    (src / "node_modules" / "x" / "i.js").write_text("ignored")
    first = steps.tree_digest(src)
    (src / "node_modules" / "x" / "i.js").write_text("changed but ignored")
    (src / "dist").mkdir()
    (src / "dist" / "out.js").write_text("build output")
    assert steps.tree_digest(src) == first
    (src / "src" / "a.ts").write_text("two")
    assert steps.tree_digest(src) != first
    assert steps.tree_digest(sandbox / "missing") == ""


def test_compose_yaml_builds_law_board_from_the_repo() -> None:
    import yaml

    svc = yaml.safe_load((REPO / "compose.yaml").read_text())["services"]["law-board"]
    assert svc["build"] == "./board" and svc["image"].startswith(steps.LOCAL_IMAGE_PREFIX)
    assert svc["ports"] == ["0.0.0.0:${BOARD_PORT:-3020}:3020"]  # LAN, no login (ADR-0006)
    dockerfile = (REPO / "board" / "Dockerfile").read_text()
    froms = [line for line in dockerfile.splitlines() if line.startswith("FROM ")]
    assert froms and all("@sha256:" in line for line in froms)  # base image pinned by digest
    assert (REPO / "board" / "package-lock.json").is_file()
