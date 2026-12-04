"""The owner's Chrome, the last step when web access fails (owner 2026-12-04): "If normal search failed > headless >
if failed too or requires captcha > use my chrome and ping me on telegram via tony to ask me solve the captcha".

Agents use a visible Chrome window on the Mac with LAW's own profile (~/LAW/state/chrome-law), driven over the
DevTools protocol on loopback. Chrome refuses remote debugging on the everyday profile, so this one is separate;
sign-ins and solved CAPTCHAs stay in it. When a page shows a CAPTCHA, Chrome Remote Desktop is checked (started only
if it is not running) and Tony shows the owner the screen; then the CAPTCHA window comes to the front and Tony shows
that. The agent waits for the page to pass: the owner solves it, the agent never does.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import subprocess
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

import httpx

from law.paths import LawPaths

log = logging.getLogger(__name__)

CDP_PORT = 9333  # Chrome binds its DevTools port to loopback only
CHROME_APP = "Google Chrome"
START_WAIT_S = 20
WAIT_FOR_OWNER_S = 600  # then the agent goes on with other sources
POLL_S = 5
PING_EVERY_S = 600  # one Telegram ping per site per this long, however many agents are waiting
GOOGLE_OWN = ("google.com", "google.com.my", "gstatic.com", "googleusercontent.com", "googleadservices.com")
_pinged: dict[str, float] = {}


class OwnerChromeUnavailable(RuntimeError):
    """Chrome could not be started or reached, or the owner did not clear the CAPTCHA in time."""


def profile(paths: LawPaths) -> Path:
    return paths.state / "chrome-law"


async def _reachable() -> bool:
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            return (await client.get(f"http://127.0.0.1:{CDP_PORT}/json/version")).status_code == 200
    except httpx.HTTPError:
        return False


async def ensure(paths: LawPaths) -> None:
    """LAW's Chrome window is running with its DevTools port; start it if not."""
    if await _reachable():
        return
    profile(paths).mkdir(parents=True, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        "open", "-na", CHROME_APP, "--args", f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={profile(paths)}", "--no-first-run", "--no-default-browser-check",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    await proc.wait()
    for _ in range(START_WAIT_S * 2):
        if await _reachable():
            return
        await asyncio.sleep(0.5)
    raise OwnerChromeUnavailable(f"{CHROME_APP} did not open its DevTools port {CDP_PORT}")


@asynccontextmanager
async def _tab(paths: LawPaths) -> AsyncIterator[Any]:
    """A new tab in LAW's Chrome window, closed afterwards (the window and its cookies stay)."""
    await ensure(paths)
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await context.new_page()
        try:
            yield page
        finally:
            with contextlib.suppress(Exception):
                await page.close()


async def _captcha(page: Any) -> bool:
    from law.browser import CAPTCHA

    text = await page.inner_text("body")
    return bool(CAPTCHA.search(await page.title()) or (len(text) < 3000 and CAPTCHA.search(text)))


REMOTE_LABEL = "org.chromium.chromoting"  # Chrome Remote Desktop's host, a launchd agent in the owner's session
REMOTE_PROCESS = "remoting_me2me_host --host-config"
REMOTE_START_WAIT_S = 20
REMOTE_PLIST = Path("/Library/LaunchAgents", f"{REMOTE_LABEL}.plist")


def _run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


REMOTE_CONFIG = Path("/Library/PrivilegedHelperTools/org.chromium.chromoting.json")
REMOTE_ACCESS = "https://remotedesktop.google.com/access"


def remote_link(config: Path = REMOTE_CONFIG) -> str:
    """The link that opens this Mac in Chrome Remote Desktop: its own session when the host's id can be read (on
    the Mac, at run time; never stored in the repo), else the list of the owner's computers."""
    import json

    try:
        host = str(json.loads(config.read_text()).get("host_id") or "")
    except (OSError, ValueError):
        host = ""
    return f"{REMOTE_ACCESS}/session/{host}" if host else REMOTE_ACCESS


def remote_access_text(paths: LawPaths) -> str:
    """The link and, when the owner saved it (law secrets set LAW_REMOTE_DESKTOP_PIN), the PIN."""
    from law import secrets

    pin = secrets.read(paths.env_file).get("LAW_REMOTE_DESKTOP_PIN", "")
    return (f"Open the Mac: {remote_link()}\n"
            + (f"PIN: {pin}" if pin else "PIN: not saved in LAW (law secrets set LAW_REMOTE_DESKTOP_PIN)"))


def remote_desktop_running() -> bool:
    return _run(["pgrep", "-f", REMOTE_PROCESS]).returncode == 0


def ensure_remote_desktop() -> str:
    """Chrome Remote Desktop's host is running, so the owner can reach the Mac from their phone. Checked first and
    started only when it is not (owner 2026-12-04). Returns what happened, in words for the owner."""
    if remote_desktop_running():
        return "Chrome Remote Desktop is already running"
    if not REMOTE_PLIST.exists():
        return "Chrome Remote Desktop is not installed on the Mac (remotedesktop.google.com/access sets it up)"
    _run(["launchctl", "kickstart", f"gui/{os.getuid()}/{REMOTE_LABEL}"])
    for _ in range(REMOTE_START_WAIT_S):
        if remote_desktop_running():
            return "Chrome Remote Desktop was not running: I started it"
        time.sleep(1)
    return "Chrome Remote Desktop was not running and did not start: please check it on the Mac"


def screen(paths: LawPaths, name: str) -> Path | None:
    """The Mac's whole screen, as the owner will see it over Chrome Remote Desktop."""
    shot = paths.tmp / f"{name}-{int(time.time())}.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    ok = _run(["screencapture", "-x", str(shot)]).returncode == 0 and shot.exists()
    return shot if ok else None


def window_to_front() -> None:
    """LAW's Chrome window in front of every other app (the owner's own Chrome included)."""
    pid = _run(["pgrep", "-f", f"remote-debugging-port={CDP_PORT}"]).stdout.split()
    if pid:
        _run(["osascript", "-e", 'tell application "System Events" to set frontmost of '
              f"(first process whose unix id is {pid[0]}) to true"])


def due(host: str) -> bool:
    """At most one hand-off per site per PING_EVERY_S, however many agents wait on it."""
    if time.monotonic() - _pinged.get(host, -PING_EVERY_S) < PING_EVERY_S:
        return False
    _pinged[host] = time.monotonic()
    return True


def tell_owner(paths: LawPaths, text: str, shot: Path | None) -> bool:
    from law import deliver

    try:
        deliver.to_telegram(paths.env_file, [shot] if shot else [], text)
    except deliver.DeliveryError as exc:
        log.warning("could not message the owner: %s", exc)
        return False
    return True


def ping_owner(paths: LawPaths, url: str, why: str) -> bool:
    """Owner 2026-12-04: make sure Chrome Remote Desktop runs and show it, then bring the CAPTCHA window to the
    front and show that: two Telegram messages from Tony, each with a screenshot of the Mac's screen."""
    host = urlparse(url).hostname or url
    if not due(host):
        return False
    remote = ensure_remote_desktop()
    tell_owner(paths, f"🖥 {remote}. This is the Mac's screen now; a CAPTCHA window comes next.\n"
                      f"{remote_access_text(paths)}", screen(paths, "remote-desktop"))
    window_to_front()
    time.sleep(1)  # the window redraws in front before the picture
    return tell_owner(paths, (
        f"🧩 An agent needs you: {host} shows a CAPTCHA{f' while {why}' if why else ''}.\n"
        f"The LAW Chrome window with it is now in front on the Mac (screenshot). Solve it there, at the Mac or over "
        f"Chrome Remote Desktop. The agent continues by itself once the page passes (it waits "
        f"{WAIT_FOR_OWNER_S // 60} min, then uses other sources).\n{url}"), screen(paths, "captcha"))


async def _open(paths: LawPaths, page: Any, url: str, why: str) -> None:
    """Load `url`; on a CAPTCHA, bring the tab forward, ping the owner and wait until the page passes."""
    from law.browser import SETTLE_MS, TIMEOUT_MS

    await page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
    await page.wait_for_timeout(SETTLE_MS)
    if not await _captcha(page):
        return
    await page.bring_to_front()  # the CAPTCHA tab in front within LAW's window
    await asyncio.to_thread(ping_owner, paths, url, why)
    deadline = time.monotonic() + WAIT_FOR_OWNER_S
    while time.monotonic() < deadline:
        await asyncio.sleep(POLL_S)
        with contextlib.suppress(Exception):  # the page navigates while the owner solves it
            if not await _captcha(page):
                await page.wait_for_timeout(SETTLE_MS)
                return
    raise OwnerChromeUnavailable(f"the CAPTCHA on {url} was not solved within {WAIT_FOR_OWNER_S // 60} min")


async def render(url: str, why: str = "", paths: LawPaths | None = None) -> str:
    """The page's visible text, read in LAW's Chrome window (the owner clears a CAPTCHA if one appears)."""
    paths = paths or LawPaths.from_env()
    async with _tab(paths) as page:
        await _open(paths, page, url, why)
        text: str = await page.inner_text("body")
    return text


# Google's result links are opaque redirects (/goto?url=<encrypted>, seen 2026-12-04) that resolve only in a browser.
RESULTS_JS = """() => [...document.querySelectorAll('a h3')].map(h => {
  const a = h.closest('a'); const box = a.closest('[data-hveid]') || a.parentElement;
  return [a.href, h.innerText.trim(), (box ? box.innerText : '').trim().slice(0, 500)]; })"""


async def search(query: str, limit: int = 6, paths: LawPaths | None = None) -> list[dict[str, Any]]:
    """Google results, searched in LAW's Chrome window (the owner clears a CAPTCHA if one appears); each result's
    real address is found by opening it in the same tab."""
    paths = paths or LawPaths.from_env()
    hits: list[dict[str, Any]] = []
    async with _tab(paths) as page:
        await _open(paths, page, f"https://www.google.com/search?q={quote_plus(query)}&hl=en",
                    f"searching for {query!r}")
        rows = [r for r in await page.evaluate(RESULTS_JS) if r[1]][:limit]
        for href, title, box in rows:
            url = href
            if (urlparse(href).hostname or "").startswith("www.google."):
                with contextlib.suppress(Exception):  # unresolved: the Google link still opens the page
                    await page.goto(href, wait_until="commit", timeout=10000)
                    await page.wait_for_url(lambda u: "google." not in (urlparse(u).hostname or ""), timeout=8000)
                    url = page.url
            hits.append({"title": title[:160], "url": url, "snippet": " ".join(box.split())[:400]})
    return hits
