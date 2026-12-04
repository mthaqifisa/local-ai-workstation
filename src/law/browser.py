"""The headless browser and crawler every agent falls back on when plain web access fails (owner 2026-12-04: "If
they encounter error to get data from the internet, ask each agent to use headless browser and web crawler").

- `search`: when LAW's SearXNG has no working engine, the query runs on public search pages in headless Chromium
  (Yahoo, Mwmbl, then Brave; tested 2026-12-04). Google and Mojeek answer a headless browser with a CAPTCHA,
  Brave sometimes; such a page is skipped.
- `render`: a page that refuses a plain request, or builds its text with JavaScript, read as a browser sees it.
- `crawl`: follow a site's own links from a start page to the pages that mention the words looked for.

Last step (owner's request): LAW's visible Chrome window (law.owner_chrome). On a CAPTCHA there, Tony asks the owner
to solve it and the agent waits; LAW itself never tries to get around a bot check.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote_plus, unquote, urldefrag, urlparse

from law import owner_chrome
from law.paths import LawPaths

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/154.0 Safari/537.36")
CAPTCHA = re.compile(r"captcha|unusual traffic|are you a robot|not a robot|verify you are human", re.IGNORECASE)
LINKS_JS = ("() => [...document.querySelectorAll('a[href]')].map(a => [a.href, (a.innerText || '').trim()])"
            ".filter(l => l[0].startsWith('http'))")  # a.href is absolute, so a site's relative links count too
YAHOO_TARGET = re.compile(r"/RU=([^/]+)/R[KS]=")
GOOGLE_TARGET = re.compile(r"^https://www\.google\.[a-z.]+/url\?(?:.*&)?q=([^&]+)")
SEARCH_PAGES = [  # (name, url template, hosts whose links are the engine's own)
    ("yahoo", "https://search.yahoo.com/search?p={q}", ("yahoo.com", "yahoo.net", "bing.com")),
    ("mwmbl", "https://mwmbl.org/?q={q}", ("mwmbl.org",)),
    ("brave", "https://search.brave.com/search?q={q}", ("brave.com",)),  # sometimes a CAPTCHA: then skipped
]
TIMEOUT_MS = 20000
log = logging.getLogger(__name__)
SETTLE_MS = 1500  # scripts that fill the page after the DOM is ready


class Blocked(RuntimeError):
    """The site answered with a CAPTCHA or a bot check."""


def captcha_note(url: str) -> str:
    return (f"error: {url} shows a CAPTCHA or bot check. Do not try to get around it: use another source, "
            "another site's page on the same fact, or say the fact could not be verified.")


@asynccontextmanager
async def _page() -> AsyncIterator[Any]:
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(LawPaths.from_env().cache / "playwright"))
    from playwright.async_api import async_playwright  # here: a second or more to import, and only for fallbacks

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            context = await browser.new_context(user_agent=USER_AGENT, locale="en-US")
            yield await context.new_page()
        finally:
            await browser.close()


async def _open(page: Any, url: str) -> tuple[str, str, list[list[str]]]:
    """Load `url`; its title, visible text and links. Raises Blocked on a CAPTCHA page."""
    await page.goto(url, wait_until="domcontentloaded", timeout=TIMEOUT_MS)
    await page.wait_for_timeout(SETTLE_MS)
    title, text = await page.title(), await page.inner_text("body")
    if CAPTCHA.search(title) or (len(text) < 3000 and CAPTCHA.search(text)):
        raise Blocked(url)
    return title, text, await page.evaluate(LINKS_JS)


def result_links(links: list[list[str]], own: tuple[str, ...], limit: int) -> list[dict[str, Any]]:
    """Organic results from a search page's links: the engine's own links dropped, Yahoo's redirects unwrapped."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for href, text in links:
        m = YAHOO_TARGET.search(href) or GOOGLE_TARGET.search(href)
        url = unquote(m.group(1)) if m else href
        host = urlparse(url).hostname or ""
        label = " ".join(text.split())
        if any(host == h or host.endswith("." + h) for h in own) or len(label) < 15 or url in seen:
            continue
        seen.add(url)
        out.append({"title": label[:160], "url": url, "snippet": ""})
        if len(out) >= limit:
            break
    return out


async def search(query: str, limit: int = 8) -> list[dict[str, Any]]:
    """Results from the first public search page that answers; [] when none does."""
    async with _page() as page:
        for name, template, own in SEARCH_PAGES:
            try:
                _, _, links = await _open(page, template.format(q=quote_plus(query)))
            except Exception as exc:  # blocked, timed out or changed: the next page
                log.info("browser search on %s failed: %s", name, exc)
                continue
            hits = result_links(links, own, limit)
            if hits:
                return hits
    return await _in_owner_chrome(owner_chrome.search, query, limit) or []


async def render(url: str) -> str:
    """The page's visible text as a browser shows it. A headless failure or CAPTCHA goes to LAW's Chrome window,
    where the owner is asked to clear the CAPTCHA. Raises Blocked when that does not work either."""
    try:
        async with _page() as page:
            _, text, _ = await _open(page, url)
        return text
    except Exception as exc:
        log.info("headless browser could not read %s: %s", url, exc)
    text = await _in_owner_chrome(owner_chrome.render, url, "reading a page")
    if text is None:
        raise Blocked(url)
    return str(text)


async def _in_owner_chrome(step: Any, *args: Any) -> Any:
    """The owner's-Chrome step; None when Chrome is unavailable or the CAPTCHA was not cleared in time."""
    try:
        return await step(*args)
    except Exception as exc:
        log.info("owner's Chrome step failed: %s", exc)
        return None


def same_site(start: str, url: str) -> bool:
    a, b = urlparse(start).hostname or "", urlparse(url).hostname or ""
    return a.removeprefix("www.") == b.removeprefix("www.")


async def crawl(start: str, find: str, max_pages: int = 12, width: int = 400) -> str:
    """Breadth-first over `start`'s own site; the passages around `find`'s words, page by page, most hits first."""
    from law.web import PAGE_CHARS, passages

    if not re.match(r"https?://", start):
        return "error: give a full http(s) URL to start from"
    words = [w for w in re.findall(r"\w+", find.lower()) if len(w) > 2]
    queue, seen, found, notes = [start], {start}, [], []
    async with _page() as page:
        while queue and len(seen) - len(queue) < max_pages:
            url = queue.pop(0)
            try:
                _, text, links = await _open(page, url)
            except Blocked:
                notes.append(captcha_note(url))
                continue
            except Exception as exc:
                notes.append(f"{url}: {type(exc).__name__}")
                continue
            low = text.lower()
            hits = sum(low.count(w) for w in words)
            if hits:
                found.append((hits, url, passages(text, find, width)))
            ranked = sorted((h for h, _ in links if same_site(start, h)),
                            key=lambda h: -sum(w in h.lower() for w in words))  # likely pages first
            for href in ranked:
                href = urldefrag(href)[0]
                if href not in seen and not re.search(r"\.(?:jpe?g|png|gif|zip|mp4|dmg)$", href, re.IGNORECASE):
                    seen.add(href)
                    queue.append(href)
    visited = len(seen) - len(queue)
    if not found:
        return f"none of {find!r} on the {visited} pages read from {start}" + "".join(f"\n{n}" for n in notes[:3])
    found.sort(key=lambda f: -f[0])
    body = "\n\n".join(f"{url}\n{text}" for _, url, text in found)
    return f"{len(found)} of {visited} pages mention it:\n\n{body}"[:PAGE_CHARS]
