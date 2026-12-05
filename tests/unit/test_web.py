"""law.web: page text, passages around a word, and the tools every role gets by default."""

from __future__ import annotations

from law import web


def test_html_text_drops_scripts_and_keeps_blocks() -> None:
    page = ("<html><head><style>p{}</style><script>x=1</script></head><body><nav>menu</nav>"
            "<p>Deposits are protected up to RM250,000 per depositor.</p><p>Second &amp; last.</p></body></html>")
    assert web.html_text(page) == "Deposits are protected up to RM250,000 per depositor.\nSecond & last."


def test_passages_find_the_words_and_say_when_absent() -> None:
    text = "a" * 2000 + " the limit is RM250,000 " + "b" * 2000
    out = web.passages(text, "limit", width=20)
    assert "RM250,000" in out and len(out) < 100
    assert web.passages("nothing here", "deposit").startswith("(none of 'deposit' on this page)")


async def test_fetch_refuses_a_non_url() -> None:
    assert (await web.fetch("pidm.gov.my")).startswith("error: give a full http(s) URL")


def test_every_answer_offers_search_fetch_and_crawl() -> None:
    names = [t["function"]["name"] for t in web.TOOLS]
    assert names == ["web_search", "fetch_page", "crawl_site"]


REAL_CLIENT = web.httpx.AsyncClient


def _searx(monkeypatch, body):  # type: ignore[no-untyped-def]
    import httpx

    def client(**kw):  # type: ignore[no-untyped-def]
        return REAL_CLIENT(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=body)), **kw)

    monkeypatch.setattr(web.httpx, "AsyncClient", client)


async def test_no_results_because_every_engine_failed_is_an_error_not_an_empty_list(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """2026-11-28..12-04: every engine refused or suspended, agents got [] and read it as "does not exist"."""
    import pytest

    async def nothing(query, limit):  # type: ignore[no-untyped-def]
        return []

    monkeypatch.setattr(web.browser, "search", nothing)
    _searx(monkeypatch, {"results": [], "unresponsive_engines": [["brave", "too many requests"]]})
    with pytest.raises(web.SearchUnavailable, match="not evidence that anything does not exist"):
        await web.search(8888, "iOS 27")


async def test_a_search_that_simply_finds_nothing_is_an_empty_list(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _searx(monkeypatch, {"results": [], "unresponsive_engines": []})
    assert await web.search(8888, "zzqx nonsense") == []
    _searx(monkeypatch, {"results": [{"title": "iOS 27", "url": "https://apple.com", "content": "x"}],
                         "unresponsive_engines": [["google cse", "too many requests"]]})
    assert (await web.search(8888, "iOS 27"))[0]["url"] == "https://apple.com"


async def test_results_without_a_host_are_dropped_before_the_limit(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """2026-12-06: SearXNG's Brave engine returned `http:///go/v1/...` links for half the results."""
    dead = [{"title": f"dead {n}", "url": f"http:///go/v1/AYE2{n}", "content": ""} for n in range(3)]
    live = [{"title": f"live {n}", "url": f"https://example.org/{n}", "content": ""} for n in range(3)]
    _searx(monkeypatch, {"results": [*dead, *live], "unresponsive_engines": []})
    assert [r["url"] for r in await web.search(8888, "q", limit=2)] == ["https://example.org/0", "https://example.org/1"]
