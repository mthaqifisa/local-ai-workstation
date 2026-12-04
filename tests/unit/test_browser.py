"""The headless browser and crawler agents fall back on when plain web access fails (owner 2026-12-04)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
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
        assert "law browse" in prompt and "law crawl" in prompt and "Never try to get around a CAPTCHA yourself" in prompt, name
    assert any(t["function"]["name"] == "crawl_site" for t in web.TOOLS)


class OwnerTab(FakePage):
    """A tab in the owner's Chrome: CAPTCHA until `solved_after` checks, then the page."""

    def __init__(self, solved_after: int) -> None:
        super().__init__({})
        self.checks, self.solved_after, self.front = 0, solved_after, False

    async def goto(self, url: str, **_: Any) -> None:
        self.url = url

    async def title(self) -> str:
        self.checks += 1
        return "Captcha" if self.checks <= self.solved_after else "Results"

    async def inner_text(self, _: str) -> str:
        return "I'm not a robot" if self.checks <= self.solved_after else "The rate is 3.50 percent."

    async def bring_to_front(self) -> None:
        self.front = True

    async def screenshot(self, path: str) -> None:
        Path(path).write_bytes(b"png")  # noqa: ASYNC240


def owner_tab(monkeypatch: pytest.MonkeyPatch, tab: OwnerTab, pings: list[str]) -> None:
    from law import owner_chrome

    @asynccontextmanager
    async def fake(paths):  # type: ignore[no-untyped-def]
        yield tab

    def ping(paths, url, why):  # type: ignore[no-untyped-def]
        pings.append(url)
        return True

    async def no_wait(_: float) -> None:
        return None

    monkeypatch.setattr(owner_chrome, "_tab", fake)
    monkeypatch.setattr(owner_chrome, "ping_owner", ping)
    monkeypatch.setattr(owner_chrome.asyncio, "sleep", no_wait)


async def test_a_captcha_in_the_owners_chrome_pings_the_owner_and_waits_for_them_to_solve_it(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Owner 2026-12-04: normal search > headless > their Chrome, with a Telegram ping via Tony for a CAPTCHA."""
    from law import owner_chrome

    tab, pings = OwnerTab(solved_after=3), []  # type: ignore[var-annotated]
    owner_tab(monkeypatch, tab, pings)
    assert await owner_chrome.render("https://th.example/agihan") == "The rate is 3.50 percent."
    assert pings == ["https://th.example/agihan"] and tab.front


async def test_an_unsolved_captcha_gives_up_after_the_wait_and_the_agent_moves_on(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from law import owner_chrome

    tab, pings = OwnerTab(solved_after=10**6), []  # type: ignore[var-annotated]
    owner_tab(monkeypatch, tab, pings)
    clock = iter(range(0, 10**6, 60))
    monkeypatch.setattr(owner_chrome.time, "monotonic", lambda: next(clock))
    with pytest.raises(owner_chrome.OwnerChromeUnavailable, match="not solved"):
        await owner_chrome.render("https://th.example/agihan")


async def test_the_headless_browser_hands_a_captcha_page_to_the_owners_chrome(monkeypatch: pytest.MonkeyPatch) -> None:
    use(monkeypatch, {"https://a.example/": ("Captcha", "unusual traffic from your network", [])})
    tab, pings = OwnerTab(solved_after=1), []  # type: ignore[var-annotated]
    owner_tab(monkeypatch, tab, pings)
    assert await browser.render("https://a.example/") == "The rate is 3.50 percent."
    assert pings == ["https://a.example/"]


class Mac:
    """The commands the hand-off runs, recorded; Chrome Remote Desktop's host up or down."""

    def __init__(self, remote_up: bool, starts: bool = True) -> None:
        self.remote_up, self.starts, self.cmds = remote_up, starts, []  # type: ignore[var-annotated]

    def __call__(self, cmd, timeout=30):  # type: ignore[no-untyped-def]
        import subprocess

        self.cmds.append(cmd[0] if cmd[0] != "launchctl" else " ".join(cmd[:2]))
        if cmd[0] == "pgrep" and "remoting" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 0 if self.remote_up else 1, "", "")
        if cmd[0] == "launchctl":
            self.remote_up = self.starts
        if cmd[0] == "screencapture":
            Path(cmd[-1]).write_bytes(b"png")
        return subprocess.CompletedProcess(cmd, 0, "4242\n" if cmd[0] == "pgrep" else "", "")


def handoff(monkeypatch, mac: Mac) -> list[tuple[str, bool]]:  # type: ignore[no-untyped-def]
    from law import owner_chrome
    from law.paths import LawPaths

    sent: list[tuple[str, bool]] = []
    monkeypatch.setattr(owner_chrome, "_run", mac)
    monkeypatch.setattr(owner_chrome, "_pinged", {})
    monkeypatch.setattr(owner_chrome.time, "sleep", lambda s: None)
    plist = LawPaths.from_env().tmp / "chromoting.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_text("installed")
    monkeypatch.setattr(owner_chrome, "REMOTE_PLIST", plist)
    monkeypatch.setattr(owner_chrome, "tell_owner", lambda paths, text, shot: sent.append((text, shot is not None)) or True)
    return sent


def test_remote_desktop_already_running_is_not_started_again_and_the_owner_sees_both_screens(
        monkeypatch: pytest.MonkeyPatch, sandbox) -> None:  # type: ignore[no-untyped-def]
    """Owner 2026-12-04: check Chrome Remote Desktop first, start it only if needed, screenshot to Telegram that it
    runs, then bring the CAPTCHA window to the front and screenshot that."""
    from law import owner_chrome
    from law.paths import LawPaths

    mac = Mac(remote_up=True)
    sent = handoff(monkeypatch, mac)
    assert owner_chrome.ping_owner(LawPaths.from_env(), "https://www.google.com/search?q=a", "searching")
    assert "launchctl kickstart" not in mac.cmds
    assert sent[0][0].startswith("🖥 Chrome Remote Desktop is already running. This is the Mac's screen now")
    assert "Open the Mac: https://remotedesktop.google.com/access" in sent[0][0]
    assert sent[1][0].startswith("🧩 An agent needs you")
    assert all(shot for _, shot in sent)
    assert mac.cmds.index("osascript") < len(mac.cmds) - 1 and mac.cmds[-1] == "screencapture"  # front, then picture


def test_remote_desktop_not_running_is_started_before_the_owner_is_asked(monkeypatch: pytest.MonkeyPatch,
                                                                         sandbox) -> None:  # type: ignore[no-untyped-def]
    from law import owner_chrome
    from law.paths import LawPaths

    mac = Mac(remote_up=False)
    sent = handoff(monkeypatch, mac)
    owner_chrome.ping_owner(LawPaths.from_env(), "https://www.google.com/search?q=a", "searching")
    assert "launchctl kickstart" in mac.cmds and sent[0][0].startswith("🖥 Chrome Remote Desktop was not running: I started")

    mac, sent = Mac(remote_up=False, starts=False), handoff(monkeypatch, Mac(remote_up=False, starts=False))
    owner_chrome.ping_owner(LawPaths.from_env(), "https://www.google.com/search?q=a", "searching")
    assert "did not start" in sent[0][0] and sent[1][0].startswith("🧩")  # the CAPTCHA still goes to the owner


def test_the_owner_is_pinged_once_per_site_however_many_agents_wait(monkeypatch: pytest.MonkeyPatch,
                                                                    sandbox) -> None:  # type: ignore[no-untyped-def]
    from law import owner_chrome
    from law.paths import LawPaths

    sent = handoff(monkeypatch, Mac(remote_up=True))
    paths = LawPaths.from_env()
    assert owner_chrome.ping_owner(paths, "https://www.google.com/search?q=a", "searching")
    assert not owner_chrome.ping_owner(paths, "https://www.google.com/search?q=b", "searching")
    assert len(sent) == 2 and "www.google.com" in sent[1][0] and "Chrome Remote Desktop" in sent[1][0]


def test_google_result_redirects_are_unwrapped() -> None:
    links = [["https://www.google.com/url?sa=t&q=https%3A%2F%2Fwww.apple.com%2Fios%2F&ved=x", "iOS 27 - Apple official"]]
    assert browser.result_links(links, ("google.com",), 8)[0]["url"] == "https://www.apple.com/ios/"


def test_the_remote_desktop_message_links_straight_to_this_mac(tmp_path: Path) -> None:
    from law import owner_chrome

    config = tmp_path / "host.json"
    config.write_text('{"host_id": "abc-123", "private_key": "never shown"}')
    assert owner_chrome.remote_link(config) == "https://remotedesktop.google.com/access/session/abc-123"
    assert owner_chrome.remote_link(tmp_path / "missing.json") == "https://remotedesktop.google.com/access"


def test_the_remote_desktop_pin_goes_with_the_link_only_when_the_owner_saved_it(sandbox) -> None:  # type: ignore[no-untyped-def]
    """Owner 2026-12-04: send the PIN with the link. It lives only in ~/LAW/state/.env (the host keeps its hash)."""
    from law import owner_chrome, secrets
    from law.paths import LawPaths

    paths = LawPaths.from_env()
    assert "PIN: not saved in LAW" in owner_chrome.remote_access_text(paths)
    secrets.ensure(paths.env_file, imported={"LAW_REMOTE_DESKTOP_PIN": "123456"})
    assert "PIN: 123456" in owner_chrome.remote_access_text(paths)
