"""The web pages a person opens, in a real browser (Playwright, headless Chromium), from the Mac's LAN address with no
login (ADR-0006): the LAW Console and each of its tabs, Open WebUI's chat screen, the Homepage dashboard and its
links, and a SearXNG search. Run with `pytest -m e2e tests/integration/test_web_e2e.py` while LAW is running."""

from __future__ import annotations

import re
import socket
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from law import registry
from law.paths import LawPaths

pytestmark = pytest.mark.e2e
sync_api = pytest.importorskip("playwright.sync_api")


def _lan_ip() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 80))  # no packet is sent: this only picks the LAN interface
            return str(s.getsockname()[0])
        except OSError:
            return "127.0.0.1"


@pytest.fixture(scope="module")
def ports() -> Any:
    return registry.load(LawPaths.from_env().registry_file).ports


@pytest.fixture(scope="module")
def host() -> str:
    return _lan_ip()


@pytest.fixture(scope="module")
def page() -> Iterator[Any]:
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        yield context.new_page()
        browser.close()


def _up(url: str) -> bool:
    try:
        return httpx.get(url, timeout=5).status_code < 500
    except httpx.HTTPError:
        return False


def test_the_console_opens_without_login_and_every_tab_renders(page: Any, ports: Any, host: str) -> None:
    url = f"http://{host}:{ports.law_api}/"
    if not _up(url):
        pytest.skip("the LAW API is not running")
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(url, wait_until="networkidle")
    assert page.title() == "LAW Console"
    assert page.locator("input[type=password]").count() == 0
    for tab in ("overview", "jobs", "agents", "projects", "personas", "services", "storage", "settings"):
        page.locator(f'[data-tab="{tab}"]').first.click()
        page.wait_for_timeout(400)
    assert errors == [], errors


def test_open_webui_opens_its_chat_without_login(page: Any, ports: Any, host: str) -> None:
    url = f"http://{host}:{ports.open_webui}/"
    if not _up(url):
        pytest.skip("Open WebUI is not running")
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_selector("textarea, #chat-input, [contenteditable=true]", timeout=60_000)
    assert "auth" not in page.url and page.locator("input[type=password]").count() == 0


def test_the_homepage_dashboard_links_are_all_alive(page: Any, ports: Any, host: str) -> None:
    url = f"http://{host}:{ports.homepage}/"
    if not _up(url):
        pytest.skip("Homepage is not running")
    page.goto(url, wait_until="networkidle")
    # this Mac's services: plain http with a port (the dashboard names the Mac by its LAN hostname)
    links = {a for a in page.eval_on_selector_all("a[href^='http:']", "els => els.map(e => e.href)")
             if re.match(r"http://[^/]+:\d+", a)}
    assert links, "the dashboard shows no local service links"
    dead = [a for a in sorted(links) if not _up(a)]
    optional = (f":{ports.comfyui}", f":{ports.portainer}")  # started on demand
    assert [a for a in dead if not a.rstrip("/").endswith(optional)] == []


def test_a_web_search_returns_results(ports: Any, host: str) -> None:
    url = f"http://{host}:{ports.searxng}/search"
    if not _up(f"http://{host}:{ports.searxng}/"):
        pytest.skip("SearXNG is not running")
    r = httpx.get(url, params={"q": "Bank Negara Malaysia", "format": "json"}, timeout=30)
    assert r.status_code == 200 and len(r.json().get("results", [])) > 0
