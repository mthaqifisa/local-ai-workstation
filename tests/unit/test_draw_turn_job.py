"""The `draw_turn` job end to end through the real worker: local by default, cloud only when chosen."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import fakeredis
import pytest

from law import registry, roles, secrets
from law.app import handlers, resolver
from law.draw import providers
from law.draw.storage import Boards
from law.handlers.base import Runtime
from law.llm import LLM
from law.paths import LawPaths
from law.queue.jobs import Job, Status
from law.queue.scheduler import Capacity
from law.queue.store import JobStore
from law.queue.worker import Worker

REPO = Path(__file__).resolve().parents[2]
ANSWER = {"say": "Added checkout", "actions": [
    {"op": "create", "ref": "pay", "kind": "box", "x": 300, "y": 0, "text": "Checkout"},
    {"op": "connect", "from": "shape:cart", "to": "pay"},
    {"op": "label", "id": "shape:ghost", "text": "?"}]}


class BoardLLM(LLM):
    def __init__(self) -> None:
        super().__init__("http://fake/v1")
        self.bodies: list[dict[str, Any]] = []

    async def complete(self, body, on_thought=None):  # type: ignore[no-untyped-def,override]
        self.bodies.append(body)
        return {"message": {"content": json.dumps(ANSWER)}, "finish_reason": "stop"}


@pytest.fixture()
async def setup(sandbox: Path) -> AsyncIterator[tuple[Runtime, JobStore, Worker, Boards]]:
    paths = LawPaths(repo=REPO, home=sandbox / "LAW", user_home=sandbox)
    reg = registry.load(paths.registry_file)
    rt = Runtime(paths, reg, roles.load(paths.settings / "roles.yaml"), BoardLLM())
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    yield rt, store, Worker(store, handlers(rt), Capacity(budget_gb=48), resolver(rt)), Boards(paths)
    await store.close()


def turn(board: str, provider: str, image: str | None = None) -> Job:
    return Job(kind="draw_turn", payload={"board": board, "provider": provider, "words": "add checkout",
                                          "shapes": [{"id": "shape:cart", "kind": "box", "text": "Cart"}],
                                          "image": image})


async def test_a_local_turn_runs_on_the_designers_vision_model_with_thinking_off(setup: Any) -> None:
    rt, store, w, boards = setup
    board = boards.create("Shop")
    image = rt.paths.tmp / "draw-test.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"\x89PNG fake")
    job = resolver(rt)(turn(board.id, "local", str(image)))
    vision = rt.reg.model(rt.model_id("designer"))
    assert vision.vision and job.resource == f"llm:{vision.id}" and job.lane == "heavy"
    assert job.payload["share_model"] == "same"
    await store.submit(job)
    await w.drain()
    done = await store.require(job.id)
    assert done.status == Status.DONE and done.result is not None
    assert done.result["say"] == "Added checkout" and [a["op"] for a in done.result["actions"]] == ["create", "connect"]
    assert "shape:ghost" in done.result["rejected"][0]["reason"]
    body = rt.llm.bodies[0]
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["messages"][1]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert not image.exists()  # the screenshot is removed once read
    assert boards.get(board.id).cloud_calls == 0


async def test_a_cloud_turn_needs_no_local_model_and_counts_its_calls(setup: Any,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    rt, store, w, boards = setup
    board = boards.create("Shop")
    providers.set_key(rt.paths, "gemini", "sk-test-gemini-key")
    sent: list[tuple[str, str]] = []

    async def fake(base: str, key: str, model: str, call: providers.Call, provider: str, timeout_s: float = 120) -> str:
        sent.append((base, model))
        return json.dumps(ANSWER)

    monkeypatch.setattr(providers, "openai_compatible", fake)
    job = resolver(rt)(turn(board.id, "gemini"))
    assert (job.lane, job.resource, job.max_attempts) == ("none", "", 1)
    await store.submit(job)
    await w.drain()
    done = await store.require(job.id)
    assert done.result is not None and done.result["say"] == "Added checkout" and done.result["cloud_calls"] == 1
    assert sent == [(providers.SPECS["gemini"].base_url, providers.SPECS["gemini"].suggested_model)]
    assert rt.llm.bodies == []  # nothing ran locally


async def test_a_failed_cloud_turn_offers_local_and_is_not_retried(setup: Any) -> None:
    rt, store, w, boards = setup
    board = boards.create("Shop")
    job = resolver(rt)(turn(board.id, "claude"))  # no key was ever set
    await store.submit(job)
    await w.drain()
    done = await store.require(job.id)
    assert done.status == Status.DONE and done.result is not None
    assert done.result["error_kind"] == "no_key" and done.result["offer_local"] is True
    assert "ANTHROPIC_API_KEY" not in secrets.read(rt.paths.env_file)


async def test_an_unknown_board_or_provider_is_refused(setup: Any) -> None:
    rt, store, w, _ = setup
    with pytest.raises(ValueError, match="unknown board AI"):
        resolver(rt)(turn("x", "skynet"))
    job = await store.submit(resolver(rt)(turn("no-such-board", "local")))
    await w.drain()
    assert (await store.require(job.id)).status == Status.FAILED
