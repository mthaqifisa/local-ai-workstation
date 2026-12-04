"""The owner's Chrome, the last step when web access fails (owner 2026-12-04): "If normal search failed > headless >
if failed too or requires captcha > use my chrome and ping me on telegram via tony to ask me solve the captcha".

Agents use a visible Chrome window on the Mac with LAW's own profile (~/LAW/state/chrome-law), driven over the
DevTools protocol on loopback. Chrome refuses remote debugging on the everyday profile, so this one is separate;
sign-ins and solved CAPTCHAs stay in it. When a page shows a CAPTCHA the tab comes to the front, Tony sends the owner
a screenshot, and the agent waits for the page to pass: the owner solves it, the agent never does.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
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


def ping_owner(paths: LawPaths, url: str, why: str, shot: Path | None) -> bool:
    """Tony asks the owner to solve the CAPTCHA; at most one ping per site per PING_EVERY_S."""
    from law import deliver

    host = urlparse(url).hostname or url
    if time.monotonic() - _pinged.get(host, -PING_EVERY_S) < PING_EVERY_S:
        return False
    _pinged[host] = time.monotonic()
    text = (f"🧩 An agent needs you: {host} shows a CAPTCHA{f' while {why}' if why else ''}.\n"
            f"Please solve it in the LAW Chrome window on the Mac. The agent continues by itself once the page "
            f"passes (it waits {WAIT_FOR_OWNER_S // 60} min, then uses other sources).\n{url}")
    try:
        deliver.to_telegram(paths.env_file, [shot] if shot else [], text)
    except deliver.DeliveryError as exc:
        log.warning("could not ping the owner about a CAPTCHA: %s", exc)
        return False
    return True


async def _open(paths: LawPaths, page: Any, url: str, why: str) -> None:
    """Load `url`; on a CAPTCHA, bring the tab forward, ping the owner and wait until the page passes."""
    from law.browser import SETTLE_MS, TIMEOUT_MS

    await page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
    await page.wait_for_timeout(SETTLE_MS)
    if not await _captcha(page):
        return
    await page.bring_to_front()
    shot = paths.tmp / f"captcha-{int(time.time())}.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    try:
        await page.screenshot(path=str(shot))
    except Exception:  # the ping still goes out, without the picture
        shot = None  # type: ignore[assignment]
    await asyncio.to_thread(ping_owner, paths, url, why, shot)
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
