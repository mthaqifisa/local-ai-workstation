"""The Draw tab, black box (ADR-0018, ADR-0037): two real browsers (Playwright, headless Chromium) on one board, as the
owner's Mac and iPad would be. The owner draws, the second screen sees it, the `.tldr` file follows within about a
second, the board AI adds a box and an arrow that both screens get, and a board server killed while edits pour in
leaves a whole, readable file. Run with `pytest -m "e2e" tests/integration/test_draw_e2e.py` while LAW runs; the AI
test also needs the local designer model (`-m "e2e and heavy"`)."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from law import registry
from law.paths import LawPaths

pytestmark = pytest.mark.e2e
sync_api = pytest.importorskip("playwright.sync_api")

CONTAINER = "law6-law-board-1"
SHAPES = "() => window.editor ? window.editor.getCurrentPageShapes().map(s => ({id: s.id, type: s.type})) : null"


@pytest.fixture(scope="module")
def ports() -> Any:
    return registry.load(LawPaths.from_env().registry_file).ports


@pytest.fixture(scope="module")
def api(ports: Any) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=f"http://127.0.0.1:{ports.law_api}", timeout=30) as client:
        try:
            client.get("/draw/boards").raise_for_status()
            httpx.get(f"http://127.0.0.1:{ports.board}/healthz", timeout=5).raise_for_status()
        except httpx.HTTPError:
            pytest.skip("the LAW API or the Draw board is not running")
        yield client


@pytest.fixture
def board(api: httpx.Client) -> Iterator[str]:
    """A fresh board for one test; its file goes to LAW's trash afterwards."""
    made = api.post("/draw/boards", json={"name": f"QA board {time.strftime('%H%M%S')}"})
    made.raise_for_status()
    board_id = str(made.json()["id"])
    yield board_id
    api.delete(f"/draw/boards/{board_id}", params={"file": "trash"})


@pytest.fixture
def screens(ports: Any, board: str) -> Iterator[tuple[Any, Any]]:
    """The Mac and the iPad: two separate browser contexts on the same board."""
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch()
        pages = []
        for viewport in ({"width": 1280, "height": 900}, {"width": 1024, "height": 1366}):
            page = browser.new_context(viewport=viewport).new_page()
            page.goto(f"http://127.0.0.1:{ports.board}/b/{board}")
            page.wait_for_function("() => !!window.editor", timeout=30_000)
            pages.append(page)
        yield pages[0], pages[1]
        browser.close()


def wait_for(check: Callable[[], bool], seconds: float, what: str) -> float:
    """Seconds it took for check() to hold; fails with `what` after `seconds`."""
    start = time.monotonic()
    while time.monotonic() - start < seconds:
        if check():
            return time.monotonic() - start
        time.sleep(0.05)
    pytest.fail(f"{what} within {seconds:g} s")


def draw_box(page: Any, label: str, x: float) -> str:
    return str(page.evaluate("""([label, x]) => {
        const id = 'shape:qa' + Math.random().toString(36).slice(2, 10)
        window.editor.createShape({id, type: 'geo', x, y: 100,
          props: {w: 160, h: 90, richText: {type: 'doc', content: [{type: 'paragraph',
            content: [{type: 'text', text: label}]}]}}})
        return id
    }""", [label, x]))


def saved_ids(api: httpx.Client, board: str) -> set[str]:
    res = api.get(f"/draw/boards/{board}/file")
    if res.status_code != 200:
        return set()
    return {r["id"] for r in res.json()["records"] if r.get("typeName") == "shape"}


def test_what_the_owner_draws_reaches_the_other_screen_and_the_file_within_a_second(
        api: httpx.Client, board: str, screens: tuple[Any, Any]) -> None:
    mac, ipad = screens
    shape = draw_box(mac, "Login", 100)
    seen = wait_for(lambda: any(s["id"] == shape for s in ipad.evaluate(SHAPES)), 3, "the iPad did not get the box")
    saved = wait_for(lambda: shape in saved_ids(api, board), 3, "the .tldr file did not get the box")
    assert seen < 1.5 and saved < 1.5, f"second screen {seen:.2f} s, file {saved:.2f} s"
    ipad.evaluate("(id) => window.editor.updateShape({id, type: 'geo', x: 400})", shape)  # and back the other way
    wait_for(lambda: any(s["id"] == shape for s in mac.evaluate(
        "() => window.editor.getCurrentPageShapes().filter(s => s.x === 400).map(s => ({id: s.id}))")),
        3, "the Mac did not see the iPad's move")


@pytest.mark.heavy
def test_the_board_ai_adds_a_box_and_an_arrow_that_both_screens_see(
        api: httpx.Client, board: str, screens: tuple[Any, Any]) -> None:
    mac, ipad = screens
    login = draw_box(mac, "Login", 100)
    wait_for(lambda: login in saved_ids(api, board), 3, "the .tldr file did not get the box")
    before = {s["id"] for s in ipad.evaluate(SHAPES)}
    mac.get_by_label("Ask the AI").fill('Add a box labelled "Home" to the right of Login, and an arrow from Login to it.')
    mac.get_by_label("Ask the AI").press("Enter")

    def added() -> list[dict[str, str]]:
        return [s for s in ipad.evaluate(SHAPES) if s["id"] not in before]

    wait_for(lambda: any(s["type"] == "arrow" for s in added()) and any(s["type"] != "arrow" for s in added()),
             300, "the AI's box and arrow did not reach the second screen")
    ids = {s["id"] for s in added()}
    wait_for(lambda: ids <= saved_ids(api, board), 3, "the AI's shapes did not reach the .tldr file")
    labels = mac.evaluate("() => window.editor.getCurrentPageShapes().map(s => window.editor.getShapeUtil(s)"
                          ".getText?.(s) ?? '').join(' ')")
    assert "Home" in labels


def test_a_board_server_killed_mid_edit_leaves_a_whole_file(
        api: httpx.Client, board: str, screens: tuple[Any, Any], ports: Any) -> None:
    mac, _ = screens
    first = draw_box(mac, "Before", 100)
    wait_for(lambda: first in saved_ids(api, board), 3, "the .tldr file did not get the first box")
    mac.evaluate("""() => { window.qaTimer = setInterval(() => window.editor.createShape({type: 'geo',
        x: Math.random() * 800, y: 300 + Math.random() * 400, props: {w: 40, h: 40}}), 20) }""")
    time.sleep(1.5)
    try:
        subprocess.run(["docker", "kill", CONTAINER], check=True, capture_output=True, timeout=60)
    finally:
        mac.evaluate("() => clearInterval(window.qaTimer)")
        subprocess.run(["docker", "start", CONTAINER], check=True, capture_output=True, timeout=60)
    res = api.get(f"/draw/boards/{board}/file")
    assert res.status_code == 200
    doc = json.loads(res.text)  # whole JSON, not a half-written file
    assert first in {r["id"] for r in doc["records"] if r.get("typeName") == "shape"}
    wait_for(lambda: httpx.get(f"http://127.0.0.1:{ports.board}/healthz", timeout=2).status_code == 200
             if _reachable(ports.board) else False, 60, "the board server did not come back")


def _reachable(port: int) -> bool:
    try:
        httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=2)
        return True
    except httpx.HTTPError:
        return False
