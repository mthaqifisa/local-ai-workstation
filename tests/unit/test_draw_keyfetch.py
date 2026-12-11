"""LAW gets a tldraw licence key for a new address (law.draw.keyfetch): when it may ask, the form and email steps
with fakes (never tldraw.dev, never the real Mail app), and the /draw/licence routes."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path

import fakeredis
import httpx
import pytest

from law import secrets
from law.api import create_app
from law.draw import keyfetch, licence
from law.paths import LawPaths
from law.queue.store import JobStore

TUNNEL = "x-8100.asse.devtunnels.ms"


def fake_key(hosts: list[str], flags: int = 73, end: str = "2027-12-11", serial: str = "id") -> str:
    """Shaped like tldraw's keys (prefix/base64 JSON.signature); not a real key."""
    data = base64.b64encode(json.dumps([serial, hosts, flags, end]).encode()).decode()
    return f"tldraw-{end}/{data}." + ("c2ln+/" * 15)[:86]  # a signature's length, not a signature


@pytest.fixture()
def paths(sandbox: Path) -> LawPaths:
    p = LawPaths.from_env()
    p.state.mkdir(parents=True, exist_ok=True)
    secrets.write(p.env_file, {keyfetch.NAME_KEY: "Sam Lee", keyfetch.EMAIL_KEY: "you@example.com",
                               licence.ENV_NAME: fake_key(["*.my-mac.local"])})
    return p


def test_when_law_may_ask_tldraw(paths: LawPaths) -> None:
    now, day, other = time.time(), 86400, "other.example.com"
    assert keyfetch.refusal(paths, TUNNEL, "missing", now) is None
    assert keyfetch.refusal(paths, "localhost", "missing", now) == "this address needs no key"
    assert keyfetch.refusal(paths, "my-mac.local", "missing", now) == "a saved key already covers this address"
    assert "not a trial near its end" in str(keyfetch.refusal(paths, "my-mac.local", "trial-ending", now))
    keyfetch.record(paths, TUNNEL, status="waiting", requested=now)
    assert "waiting for its email" in str(keyfetch.refusal(paths, TUNNEL, "owner", now))
    keyfetch.record(paths, TUNNEL, status="no-reply", requested=now - 7 * 3600)
    assert "at most once a day" in str(keyfetch.refusal(paths, TUNNEL, "owner", now))  # the owner's button too
    assert "at most once a day" in str(keyfetch.refusal(paths, other, "missing", now))  # any address
    keyfetch.record(paths, TUNNEL, status="failed", requested=now - day - 60)
    assert keyfetch.refusal(paths, other, "missing", now) is None  # a day later
    assert "less than a week ago" in str(keyfetch.refusal(paths, TUNNEL, "missing", now))
    assert keyfetch.refusal(paths, TUNNEL, "owner", now) is None  # the owner may ask again after a day
    keyfetch.record(paths, TUNNEL, status="trial-again", requested=now - 30 * day)
    assert "trial keys twice" in str(keyfetch.refusal(paths, TUNNEL, "trial-ending", now))
    values = secrets.read(paths.env_file)
    secrets.write(paths.env_file, {k: v for k, v in values.items() if k != keyfetch.EMAIL_KEY})
    assert "TLDRAW_EMAIL" in str(keyfetch.refusal(paths, other, "missing", now))


def test_no_loop_a_day_of_page_loads_sends_one_request(paths: LawPaths) -> None:
    """Every reload of a board without a key asks; only the first in a day reaches tldraw, whatever happened to it."""
    start, sent = time.time(), 0
    for minute in range(0, 24 * 60, 5):
        now = start + minute * 60
        for host in (TUNNEL, f"h{minute}.example.com"):
            if keyfetch.refusal(paths, host, "owner" if minute % 2 else "missing", now) is None:
                sent += 1
                keyfetch.record(paths, host, status="failed", requested=now)  # the form failed: still counts
    assert sent == 1


def test_a_trial_key_near_its_end_may_be_replaced(paths: LawPaths) -> None:
    end = time.strftime("%Y-%m-%d", time.localtime(time.time() + 2 * 86400))
    values = secrets.read(paths.env_file)
    values[licence.ENV_NAME] += " " + fake_key(["*"], flags=16, end=end)
    secrets.write(paths.env_file, values)
    assert keyfetch.refusal(paths, TUNNEL, "trial-ending") is None
    assert keyfetch.refusal(paths, TUNNEL, "missing") == "a saved key already covers this address"


def test_website_from_the_git_remote() -> None:
    assert keyfetch.website_of("git@github.com:me/law.git") == "https://github.com/me/law"
    assert keyfetch.website_of("https://github.com/me/law.git") == "https://github.com/me/law"
    assert keyfetch.website_of("https://user@example.com/me/law") == "https://example.com/me/law"
    assert keyfetch.website_of("ssh://git@example.com/me/law.git") == "https://example.com/me/law"
    with pytest.raises(keyfetch.KeyFetchError):
        keyfetch.website_of("not a remote")


def test_the_key_for_the_address_is_found_in_the_email_even_wrapped() -> None:
    mac, tunnel = fake_key(["*.my-mac.local"]), fake_key([TUNNEL])
    wrapped = f"Hi,\nyour key:\n{tunnel[:40]}\n{tunnel[40:]}\nThanks"  # joined, 'Thanks' must not stick
    assert keyfetch.find_key([f"key {mac} here", wrapped], TUNNEL) == tunnel
    assert keyfetch.find_key([f"key {mac} here"], TUNNEL) is None
    newer = fake_key([TUNNEL], serial="newer")
    assert keyfetch.find_key([tunnel, newer], TUNNEL) == newer


class Recorder:
    def __init__(self) -> None:
        self.said: list[str] = []
        self.forms: list[tuple[str, str, str, str]] = []

    async def say(self, text: str) -> None:
        self.said.append(text)

    async def form(self, name: str, email: str, website: str, host: str) -> None:
        self.forms.append((name, email, website, host))


async def test_fetch_fills_the_form_reads_the_email_and_saves_the_key(paths: LawPaths) -> None:
    rec, key = Recorder(), fake_key([TUNNEL])
    replies = iter([[], [f"Here is your key: {key}"]])
    entry = await keyfetch.fetch(paths, TUNNEL, "missing", rec.say, form=rec.form,
                                 mail=lambda _since: next(replies), poll_s=0, wait_s=60)
    assert entry["status"] == "saved"
    name, email, website, host = rec.forms[0]
    assert (name, email, host) == ("Sam Lee", "you@example.com", TUNNEL) and website.startswith("https://")
    assert licence.keys_of(secrets.read(paths.env_file)[licence.ENV_NAME])[-1] == key
    assert keyfetch.load(paths)[TUNNEL]["status"] == "saved"
    assert "waiting for the email" in rec.said[0] and "saved" in rec.said[-1]


async def test_a_second_trial_is_kept_but_law_stops_asking(paths: LawPaths) -> None:
    rec, trial = Recorder(), fake_key(["*"], flags=16, end="2027-01-08")
    entry = await keyfetch.fetch(paths, TUNNEL, "trial-ending", rec.say, form=rec.form,
                                 mail=lambda _since: [trial], poll_s=0, wait_s=60)
    assert entry["status"] == "trial-again" and entry["until"] == "2027-01-08"
    assert "will not ask again" in rec.said[-1]
    assert "at most once a day" in str(keyfetch.refusal(paths, TUNNEL, "trial-ending"))
    assert "trial keys twice" in str(keyfetch.refusal(paths, TUNNEL, "trial-ending", time.time() + 2 * 86400))


async def test_no_email_and_a_refused_form_are_reported(paths: LawPaths) -> None:
    rec = Recorder()
    entry = await keyfetch.fetch(paths, TUNNEL, "missing", rec.say, form=rec.form, mail=lambda _since: [],
                                 poll_s=0, wait_s=0)
    assert entry["status"] == "no-reply" and "No email from tldraw" in rec.said[-1]

    async def refused(*_args: str) -> None:
        raise keyfetch.KeyFetchError("tldraw's form did not take the request: timeout")

    entry = await keyfetch.fetch(paths, TUNNEL, "owner", rec.say, form=refused, mail=lambda _since: [])
    assert entry["status"] == "failed" and keyfetch.FORM_URL in rec.said[-1]


@pytest.fixture()
async def client(paths: LawPaths) -> AsyncIterator[tuple[httpx.AsyncClient, JobStore]]:
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    app = create_app(paths, store=store, resolve=lambda job: job)
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://law") as http,
        app.router.lifespan_context(app),
    ):
        yield http, store
    await store.close()


async def test_the_page_asks_once_and_the_console_sees_it(client: tuple[httpx.AsyncClient, JobStore]) -> None:
    http, store = client
    first = (await http.post("/draw/licence/request", json={"host": TUNNEL.upper()})).json()
    assert first["asked"] is True
    job = await store.get(first["job"])
    assert job is not None and job.kind == "tldraw_key" and job.payload == {"host": TUNNEL, "reason": "missing"}
    again = (await http.post("/draw/licence/request", json={"host": TUNNEL})).json()
    assert again["asked"] is False and "waiting" in again["why"]
    assert (await http.get("/draw/licence/requests")).json()["requests"][TUNNEL]["status"] == "waiting"
    bad = await http.post("/draw/licence/request", json={"host": "a b/c"})
    assert bad.status_code == 422
