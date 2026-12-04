"""The headless browser and crawler agents fall back on when plain web access fails (owner 2026-12-04)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from law import browser, web


class FakePage:
    """A site as a headless browser would see it: url -> (title, text, links)."""

    def __init__(self, site: dict[str, tuple[str, str, list[str]]]) -> None:
        self.site, self.url, self.opened = site, "", []  # type: ignore[var-annotated]

    async def goto(self, url: str, **_: Any) -> None:
        if url not in self.site:
            raise TimeoutError(url)
        self.url = url
        self.opened.append(url)

    async def wait_for_timeout(self, _: int) -> None:
        return None

    async def title(self) -> str:
        return self.site[self.url][0]

    async def inner_text(self, _: str) -> str:
        return self.site[self.url][1]

    async def evaluate(self, _: str) -> list[list[str]]:
        return [[h, f"link to {h} with a long label"] for h in self.site[self.url][2]]


def use(monkeypatch: pytest.MonkeyPatch, site: dict[str, tuple[str, str, list[str]]]) -> FakePage:
    page = FakePage(site)

    @asynccontextmanager
    async def fake():  # type: ignore[no-untyped-def]
        yield page

    monkeypatch.setattr(browser, "_page", fake)
    return page


def test_search_results_drop_the_engines_own_links_and_unwrap_yahoo_redirects() -> None:
    links = [["https://r.search.yahoo.com/_ylt=x/RU=https%3a%2f%2fwww.tabunghaji.gov.my%2fagihan/RK=2/RS=y",
              "Lembaga Tabung Haji - Agihan keuntungan 2025"],
             ["https://search.yahoo.com/preferences", "Settings for this search engine page"],
             ["https://example.com/x", "short"]]
    hits = browser.result_links(links, ("yahoo.com",), 8)
    assert hits == [{"title": "Lembaga Tabung Haji - Agihan keuntungan 2025",
                     "url": "https://www.tabunghaji.gov.my/agihan", "snippet": ""}]


async def test_a_captcha_page_is_reported_and_never_worked_around(monkeypatch: pytest.MonkeyPatch) -> None:
    use(monkeypatch, {"https://a.example/": ("Captcha - Search", "Verify you are human", [])})
    with pytest.raises(browser.Blocked):
        await browser.render("https://a.example/")


async def test_browser_search_skips_a_blocked_engine_for_the_next(monkeypatch: pytest.MonkeyPatch) -> None:
    yahoo = browser.SEARCH_PAGES[0][1].format(q="iOS+27")
    mwmbl = browser.SEARCH_PAGES[1][1].format(q="iOS+27")
    use(monkeypatch, {yahoo: ("Captcha", "unusual traffic from your network", []),
                      mwmbl: ("iOS 27 - Mwmbl", "results", ["https://en.wikipedia.org/wiki/IOS_27"])})
    hits = await browser.search("iOS 27")
    assert [h["url"] for h in hits] == ["https://en.wikipedia.org/wiki/IOS_27"]


async def test_the_crawler_follows_the_sites_own_links_to_the_page_that_mentions_the_words(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Live 2026-12-04: from tabunghaji.gov.my it reached /prestasi-agihan-keuntungan in 17 s."""
    page = use(monkeypatch, {
        "https://th.example/": ("Home", "Welcome", ["https://th.example/about", "https://th.example/agihan",
                                                   "https://elsewhere.example/agihan"]),
        "https://th.example/about": ("About", "About us", []),
        "https://th.example/agihan": ("Agihan", "Kadar agihan keuntungan 2025: 3.50 peratus", []),
    })
    out = await browser.crawl("https://th.example/", "agihan 2025", max_pages=5, width=30)
    assert "https://th.example/agihan" in out and "3.50 peratus" in out
    assert page.opened[1] == "https://th.example/agihan"  # likely page first
    assert "elsewhere.example" not in "".join(page.opened)  # stays on the site


async def test_every_engine_down_falls_back_to_the_browser_search(monkeypatch: pytest.MonkeyPatch) -> None:
    async def hits(query, limit):  # type: ignore[no-untyped-def]
        return [{"title": "iOS 27", "url": "https://en.wikipedia.org/wiki/IOS_27", "snippet": ""}]

    real = httpx.AsyncClient
    body = {"results": [], "unresponsive_engines": [["brave", "too many requests"]]}
    monkeypatch.setattr(web.httpx, "AsyncClient", lambda **kw: real(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)), **kw))
    monkeypatch.setattr(browser, "search", hits)
    assert (await web.search(8888, "iOS 27"))[0]["url"] == "https://en.wikipedia.org/wiki/IOS_27"


async def test_a_refused_or_script_only_page_is_read_in_the_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    real = httpx.AsyncClient
    answers = {"https://a.example/": httpx.Response(403, text="Forbidden"),
               "https://b.example/": httpx.Response(200, headers={"content-type": "text/html"},
                                                    text="<html><body><div id=app></div></body></html>"),
               "https://c.example/": httpx.Response(403, text="Forbidden")}
    monkeypatch.setattr(web.httpx, "AsyncClient", lambda **kw: real(
        transport=httpx.MockTransport(lambda r: answers[str(r.url)]), **kw))
    use(monkeypatch, {"https://a.example/": ("A", "The rate is 3.50 percent.", []),
                      "https://b.example/": ("B", "Rendered by script: 5.75 sen", []),
                      "https://c.example/": ("Captcha", "are you a robot?", [])})
    assert "3.50 percent" in await web.fetch("https://a.example/")
    assert "5.75 sen" in await web.fetch("https://b.example/")
    assert "Do not try to get around it" in await web.fetch("https://c.example/")


def test_every_role_is_told_to_switch_to_the_browser_and_crawler_when_the_web_fails() -> None:
    from pathlib import Path

    from law import roles

    r = roles.load(Path(__file__).parents[2] / "settings" / "roles.yaml")
    for name in r.roles:
        prompt = r.system_prompt(name)
        assert "law browse" in prompt and "law crawl" in prompt and "never try to get around it" in prompt, name
    assert any(t["function"]["name"] == "crawl_site" for t in web.TOOLS)
