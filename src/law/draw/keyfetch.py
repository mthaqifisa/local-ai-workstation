"""LAW gets the owner's tldraw licence key for a new address (owner request 2026-12-11, ADR-0037 §2).

When a board is opened on an address that no saved key covers, or the key that covers it is a trial ending within
three days, the board page asks LAW for a key. The ``tldraw_key`` job fills tldraw's hobby licence form with the
owner's name and email (``TLDRAW_NAME``, ``TLDRAW_EMAIL`` in ~/LAW/state/.env), waits for tldraw's email in the
Mac's Mail app (the owner's own accounts, read through AppleScript; LAW stores no mail password), saves the key that
covers the address and tells the owner through Tony.

LAW asks tldraw, it never works around the licence check. tldraw decides what key it sends: when it answers a request
made because a trial was ending with another trial key, LAW keeps that key but asks no more on its own; the owner
asks tldraw for a hobby key or presses "Ask tldraw again" in the Console.

Requests are kept in ~/LAW/state/tldraw-keys.json: one entry per address.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

from law import secrets
from law.draw import licence
from law.paths import LawPaths

FORM_URL = "https://tldraw.dev/get-a-license/hobby"
NAME_KEY = "TLDRAW_NAME"
EMAIL_KEY = "TLDRAW_EMAIL"
TRIAL_WARN_DAYS = 3  # a trial key this close to its end makes the page ask for a key
WAITING_S = 6 * 3600  # a request younger than this is still waiting for its email
AUTO_GAP_S = 7 * 24 * 3600  # automatic requests for one address at least this far apart
# Owner 2026-12-11: at most one request to tldraw a day, whatever the address or reason (the owner's own button too),
# so nothing can loop: a failed form or a missing email counts as that day's request.
DAILY_GAP_S = 24 * 3600
MAIL_POLL_S = 120.0
MAIL_WAIT_S = 5.5 * 3600  # within the worker's 6 h job limit
# prefix/base64 JSON.signature: an ECDSA P-256 signature is 64 bytes, 86 base64 characters (plus '==' when padded).
# The fixed length keeps a key that an email wrapped over lines from taking the next word along when joined.
KEY_RE = re.compile(r"tldraw-[A-Za-z0-9-]+/[A-Za-z0-9+/=]+\.[A-Za-z0-9+/]{86}(?:==)?")
LOOPBACK = re.compile(r"^(localhost|.*\.localhost|127(?:\.\d{1,3}){3}|::1|\[::1\])$")

Reason = Literal["missing", "trial-ending", "owner"]
Status = Literal["waiting", "saved", "trial", "trial-again", "no-reply", "failed"]


class KeyFetchError(RuntimeError):
    pass


# ---- requests and their state ----------------------------------------------------------------------------------


def state_file(paths: LawPaths) -> Path:
    return paths.state / "tldraw-keys.json"


def load(paths: LawPaths) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(state_file(paths).read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record(paths: LawPaths, host: str, **fields: Any) -> dict[str, Any]:
    data = load(paths)
    entry = {**data.get(host, {}), **fields}
    data[host] = entry
    file = state_file(paths)
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.chmod(0o600)
    tmp.replace(file)
    return entry


def refusal(paths: LawPaths, host: str, reason: Reason, now: float | None = None) -> str | None:
    """Why LAW will not ask tldraw for this address now; None when it may."""
    now = time.time() if now is None else now
    host = host.lower()
    if not host or LOOPBACK.match(host):
        return "this address needs no key"
    values = secrets.read(paths.env_file)
    if not values.get(NAME_KEY, "").strip() or not values.get(EMAIL_KEY, "").strip():
        return f"set {NAME_KEY} and {EMAIL_KEY} (law secrets) so LAW can fill tldraw's form"
    requests = load(paths)
    entry = requests.get(host, {})
    asked = float(entry.get("requested", 0))
    if entry.get("status") == "waiting" and now - asked < WAITING_S:
        return "LAW already asked tldraw and is waiting for its email"
    last = max((float(e.get("requested", 0)) for e in requests.values()), default=0.0)
    if now - last < DAILY_GAP_S:
        after = time.strftime("%Y-%m-%d %H:%M", time.localtime(last + DAILY_GAP_S))
        return f"LAW asks tldraw at most once a day; the next request can go after {after}"
    if reason == "owner":
        return None
    if entry.get("status") == "trial-again":
        return "tldraw answered with trial keys twice: ask tldraw for a hobby key, or press Ask tldraw again"
    if now - asked < AUTO_GAP_S:
        return "LAW asked tldraw for this address less than a week ago"
    keys = licence.keys_of(values.get(licence.ENV_NAME))
    key = licence.key_for(host, keys)
    if reason == "missing" and key:
        return "a saved key already covers this address"
    if reason == "trial-ending" and (key is None or not ending(key, now)):
        return "the key for this address is not a trial near its end"
    return None


def ending(key: str, now: float) -> bool:
    """A trial key within TRIAL_WARN_DAYS of its end date."""
    end = licence.trial_end(key)
    if end is None:
        return False
    try:
        end_s = time.mktime(time.strptime(end, "%Y-%m-%d"))
    except ValueError:
        return False
    return end_s - now <= TRIAL_WARN_DAYS * 86400


# ---- the form --------------------------------------------------------------------------------------------------


def project_website(repo: Path) -> str:
    """The public page of LAW's own repository (git remote 'origin'), for the form's website field."""
    try:
        url = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"], capture_output=True,
                             text=True, timeout=10, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise KeyFetchError("LAW's repository has no 'origin' remote to give as the project website") from exc
    return website_of(url)


def website_of(remote: str) -> str:
    match = re.match(r"^(?:git@([^:]+):|ssh://git@([^/]+)/|https?://(?:[^@/]+@)?([^/]+)/)(.+?)(?:\.git)?/?$", remote)
    if not match:
        raise KeyFetchError(f"cannot turn the git remote into a web address: {remote!r}")
    host = next(h for h in match.groups()[:3] if h)
    return f"https://{host}/{match.group(4)}"


def description(host: str, website: str) -> str:
    return (f"Personal, non-commercial whiteboard on my own computer (LAW, an open-source local AI workstation: "
            f"{website}). I sketch with tldraw and a local AI draws on the same board. This key is for opening my "
            f"board at {host}.")


async def fill_form(name: str, email: str, website: str, host: str) -> None:
    """Fill and send tldraw's hobby licence form in LAW's headless Chromium. Done when tldraw says it got it."""
    from law.paths import LawPaths as _Paths

    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(_Paths.from_env().cache / "playwright"))
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import async_playwright

    first, _, last = name.strip().partition(" ")
    fields = {"Kelly": first, "O'Malley": last or first,
              "https://www.example.com": website, "cooltech.com": host,
              "Tell us about your project": description(host, website)}
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.goto(FORM_URL, wait_until="domcontentloaded", timeout=60_000)
            for placeholder, value in fields.items():  # the form's own placeholder texts
                await page.get_by_placeholder(placeholder, exact=True).fill(value, timeout=30_000)
            await page.locator('input[type="email"]').fill(email, timeout=30_000)
            await page.get_by_role("button", name="Submit").click()
            await page.wait_for_url(re.compile(r"how-did-you-hear"), timeout=60_000)
        except PlaywrightError as exc:
            raise KeyFetchError(f"tldraw's form did not take the request: {exc}") from exc
        finally:
            await browser.close()


# ---- the email -------------------------------------------------------------------------------------------------

MAIL_SCRIPT = """
on run argv
  set cutoff to (current date) - ((item 1 of argv) as integer)
  set out to ""
  tell application "Mail"
    set boxes to {inbox}
    repeat with acc in accounts
      try
        set end of boxes to mailbox "Junk" of acc
      end try
    end repeat
    repeat with mb in boxes
      repeat with m in (messages of mb whose date received > cutoff and sender contains "tldraw")
        set out to out & (content of m) & linefeed & "----LAW----" & linefeed
      end repeat
    end repeat
  end tell
  return out
end run
"""


def read_mail(since: float) -> list[str]:
    """The text of tldraw's emails that arrived after `since`, from every account in the Mac's Mail app."""
    seconds = max(60, int(time.time() - since) + 60)
    try:
        done = subprocess.run(["osascript", "-", str(seconds)], input=MAIL_SCRIPT, capture_output=True, text=True,
                              timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise KeyFetchError(f"could not read Mail: {exc}") from exc
    if done.returncode != 0:
        raise KeyFetchError(f"could not read Mail: {done.stderr.strip()[:300]}")
    return [t for t in done.stdout.split("----LAW----") if t.strip()]


def find_key(texts: list[str], host: str) -> str | None:
    """The newest key in the emails that covers the address (emails are read oldest first)."""
    found: list[str] = []
    for text in texts:
        found.extend(KEY_RE.findall(text))
        found.extend(KEY_RE.findall(re.sub(r"\s+", "", text)))  # a key wrapped over lines
    for key in reversed(found):
        if any(licence.matches(host, h) for h in licence.hosts(key)):
            return key
    return None


# ---- the whole run ---------------------------------------------------------------------------------------------

Say = Callable[[str], Awaitable[None]]


async def fetch(paths: LawPaths, host: str, reason: Reason, say: Say, *,
                form: Callable[[str, str, str, str], Awaitable[None]] = fill_form,
                mail: Callable[[float], list[str]] = read_mail,
                poll_s: float = MAIL_POLL_S, wait_s: float = MAIL_WAIT_S) -> dict[str, Any]:
    """Ask tldraw, wait for the email, save the key. Returns the address's entry in tldraw-keys.json."""
    values = secrets.read(paths.env_file)
    name, email = values.get(NAME_KEY, "").strip(), values.get(EMAIL_KEY, "").strip()
    if not name or not email:
        raise KeyFetchError(f"set {NAME_KEY} and {EMAIL_KEY} (law secrets) so LAW can fill tldraw's form")
    website = project_website(paths.repo)
    started = time.time()
    record(paths, host, status="waiting", requested=started, reason=reason, error=None)
    try:
        await form(name, email, website, host)
    except KeyFetchError as exc:
        entry = record(paths, host, status="failed", error=str(exc))
        await say(f"⚠️ tldraw key for {host}: {exc}. Request it at {FORM_URL} and add it in the Console "
                  f"(Draw → tldraw licence).")
        return entry
    await say(f"📨 Asked tldraw for a licence key for {host}; waiting for the email to {email}.")
    deadline = started + wait_s
    while True:
        try:
            key = await asyncio.to_thread(lambda: find_key(mail(started - 60), host))
        except KeyFetchError as exc:
            entry = record(paths, host, status="failed", error=str(exc))
            await say(f"⚠️ tldraw key for {host}: {exc}. Add the key from tldraw's email in the Console.")
            return entry
        if key:
            return await _save(paths, host, reason, key, say)
        if time.time() >= deadline:
            entry = record(paths, host, status="no-reply", error="no email from tldraw yet")
            await say(f"⌛ No email from tldraw for {host} after {wait_s / 3600:.1f} h. When it comes, add the key "
                      f"in the Console (Draw → tldraw licence).")
            return entry
        await asyncio.sleep(poll_s)


async def _save(paths: LawPaths, host: str, reason: Reason, key: str, say: Say) -> dict[str, Any]:
    values = secrets.read(paths.env_file)
    values[licence.ENV_NAME] = licence.add(values.get(licence.ENV_NAME), key)
    secrets.write(paths.env_file, values)
    end = licence.trial_end(key)
    if end is None:
        await say(f"✅ tldraw licence key for {host} saved. Reload the board.")
        return record(paths, host, status="saved", until=None, error=None)
    if reason == "trial-ending":
        await say(f"✅ Saved tldraw's key for {host}, but it is a trial again (until {end}). LAW will not ask again "
                  f"on its own: reply to tldraw's email asking for a hobby key, or press Ask tldraw again in the "
                  f"Console.")
        return record(paths, host, status="trial-again", until=end, error=None)
    await say(f"✅ tldraw sent a trial key for {host} (works until {end}); saved. Reload the board.")
    return record(paths, host, status="trial", until=end, error=None)
