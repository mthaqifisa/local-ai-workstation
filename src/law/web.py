"""Web search and page reading for every agent, by default (owner 2026-11-24: "all agents should have web search
capability ... it should be a default", so that data is current and accurate).

OpenCode agents search with `law search` in their shell and read pages with webfetch; a role answered by a direct
model call (the planner, the chat assistant) gets the same two abilities as the tools below. Search runs on LAW's own
SearXNG; nothing leaves the Mac but the query and the page request.
"""

from __future__ import annotations

import asyncio
import html
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from law import browser

PAGE_CHARS = 12000  # of a page's text into the prompt: enough for the passage, not a whole site
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Safari/537.36"
DROP = re.compile(r"(?is)<(script|style|noscript|svg|nav|footer|header)\b.*?</\1>")
TAG = re.compile(r"(?s)<[^>]+>")
BLOCK = re.compile(r"(?i)</?(p|div|li|h[1-6]|tr|br|section|article|table)\b[^>]*>")

SEARCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": ("Search the web (LAW's own SearXNG). Use it whenever a fact may have changed or you are not "
                        "sure of it: figures, rules, versions, dates, names. Returns title, url and snippet for each "
                        "result; open the best official one with fetch_page to confirm."),
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    },
}
FETCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "fetch_page",
        "description": (f"Read a web page or PDF as plain text (the first {PAGE_CHARS} characters, or the passages "
                        "around `find` when given). Use it to confirm what a search result says."),
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"},
            "find": {"type": "string", "description": "Optional words to look for; returns the passages around them"},
        }, "required": ["url"]},
    },
}
CRAWL_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "crawl_site",
        "description": ("Follow a website's own links from a start page (in a headless browser) and return the "
                        "passages that mention `find`. Use it when the fact is on an official site but search does "
                        "not find the page, or fetch_page shows only the start page."),
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "Start page, e.g. the official site's home or news page"},
            "find": {"type": "string", "description": "Words the page you need contains"},
        }, "required": ["url", "find"]},
    },
}
TOOLS = [SEARCH_TOOL, FETCH_TOOL, CRAWL_TOOL]


class SearchUnavailable(RuntimeError):
    """Every search engine failed: no results says nothing about whether a thing exists."""


def usable_url(url: str) -> bool:
    parts = urlparse(url)
    return parts.scheme in {"http", "https"} and bool(parts.hostname)


async def search(port: int, query: str, limit: int = 8) -> list[dict[str, Any]]:
    """SearXNG's results. With none and engines that failed, raise SearchUnavailable: from 2026-11-28 to 12-04 every
    engine was refused or suspended, the empty lists looked like "nothing found", and a reviewer failed correct
    iOS 26 facts as invented."""
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.get(f"http://127.0.0.1:{port}/search", params={"q": query, "format": "json"})
            r.raise_for_status()
            body = r.json()
        failed = [str(e[0]) for e in body.get("unresponsive_engines") or [] if e]
        reason = f"engines failed: {', '.join(failed)}"
        # A result with no host is a dead link (seen 2026-12-06: SearXNG's Brave engine returned Brave's own
        # redirect paths, `http:///go/v1/...`, for half the results; agents could open none of them).
        results = [x for x in body.get("results", []) if usable_url(str(x.get("url", "")))][:limit]
    except httpx.HTTPError as exc:  # LAW's SearXNG itself is down
        failed, reason, results = ["searxng"], f"LAW's search service: {type(exc).__name__}", []
    if results or not failed:
        return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("content", "")}
                for x in results]
    try:  # every engine failed: the same query on public search pages in a headless browser
        hits = await browser.search(query, limit)
    except Exception as exc:
        reason += f"; headless browser: {type(exc).__name__}"
        hits = []
    if hits:
        return hits
    raise SearchUnavailable(f"web search is unavailable right now ({reason}; the headless browser found nothing "
                            "either). This is not evidence that anything does not exist: treat the facts as "
                            "unchecked, open an official site you know with fetch_page or crawl_site, or say they "
                            "could not be verified.")


def html_text(page: str) -> str:
    text = BLOCK.sub("\n", DROP.sub(" ", page))
    text = html.unescape(TAG.sub(" ", text))
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def passages(text: str, find: str, width: int = 600) -> str:
    """The text around every place one of `find`'s words occurs, overlapping passages merged, in page order."""
    words = [w for w in re.findall(r"\w+", find.lower()) if len(w) > 2]
    if not words:
        return text[:PAGE_CHARS]
    low = text.lower()
    spans: list[tuple[int, int]] = []
    for w in words:
        for m in re.finditer(re.escape(w), low):
            spans.append((max(0, m.start() - width), min(len(text), m.end() + width)))
    if not spans:
        return f"(none of {find!r} on this page)\n" + text[:2000]
    spans.sort()
    merged = [spans[0]]
    for a, b in spans[1:]:
        if a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return "\n…\n".join(text[a:b] for a, b in merged)[:PAGE_CHARS]


async def pdf_text(data: bytes) -> str:
    proc = await asyncio.create_subprocess_exec("pdftotext", "-layout", "-", "-", stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, _ = await proc.communicate(data)
    return out.decode(errors="replace")


THIN_PAGE = 300  # characters of text: a page this short is a script shell or a block page, not the article


async def fetch(url: str, find: str = "") -> str:
    """A page or PDF as text. A refused or failed request, or an HTML page with almost no text (built by
    JavaScript), is read again in the headless browser."""
    if not re.match(r"https?://", url):
        return "error: give a full http(s) URL"
    problem, where, text = "", url, ""
    try:
        async with httpx.AsyncClient(timeout=45, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
            r = await client.get(url)
        where = str(r.url)
        kind = r.headers.get("content-type", "")
        if r.status_code >= 400:
            problem = f"HTTP {r.status_code}"
        elif "pdf" in kind or r.content[:5] == b"%PDF-":
            text = await pdf_text(r.content)
        elif "html" in kind or "xml" in kind or not kind:
            text = html_text(r.text)
            problem = "almost no text" if len(text) < THIN_PAGE else ""
        else:
            text = r.text
    except httpx.HTTPError as exc:
        problem = f"{type(exc).__name__}: {exc}"
    if problem:
        try:
            text = await browser.render(url)
        except browser.Blocked:
            return browser.captcha_note(url)
        except Exception as exc:
            if not text:
                return f"error: could not open {url} ({problem}; headless browser: {type(exc).__name__})"
    body = passages(text, find) if find else text[:PAGE_CHARS]
    more = "" if len(text) <= PAGE_CHARS or find else f"\n… ({len(text) - PAGE_CHARS} more characters: use find)"
    return f"{where}\n\n{body}{more}"
