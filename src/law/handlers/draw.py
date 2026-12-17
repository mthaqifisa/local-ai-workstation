"""The board AI's job (`draw_turn`, ADR-0037): one answer to the owner on a Draw tab board.

Local (the default) runs on the heavy lane on the designer role's vision model and may share only that model.
A cloud provider runs on lane "none" with the owner's own key; a failed cloud call is reported (with the offer to
switch the board to local), never retried on the owner's bill.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path
from typing import Any

from law.draw import actions, agent, keyfetch, providers, render
from law.draw.storage import Boards
from law.handlers.base import Runtime
from law.handlers.core import sampling_body
from law.llm import TruncatedError
from law.queue.jobs import Job
from law.queue.worker import Context, Done, Fatal, Outcome

log = logging.getLogger(__name__)

DRAW_ROLE = "designer"
MAX_TOKENS = 32768  # the designer's thinking, then several pages of drawings and explanations in one answer
RESPONSE_FORMAT: dict[str, Any] = {"type": "json_schema",
                                   "json_schema": {"name": "board_reply", "schema": actions.REPLY_SCHEMA}}


def is_cloud(provider: str) -> bool:
    return provider in providers.SPECS and providers.SPECS[provider].cloud


def resolve(rt: Runtime, job: Job) -> Job:
    """Local turns need the designer's vision model; cloud turns need no local model."""
    provider = str(job.payload.get("provider", "local"))
    if provider not in providers.PROVIDER_IDS:
        raise ValueError(f"unknown board AI {provider!r}")
    if is_cloud(provider):
        job.resource, job.lane, job.mem_gb = "", "none", 0.0
        job.max_attempts = 1
        return job
    model = rt.reg.model(rt.model_id(DRAW_ROLE))
    job.resource, job.lane, job.mem_gb = f"llm:{model.id}", model.lane, model.mem_gb
    job.payload["share_model"] = "same"
    return job


def _read_image(path: str | None) -> str | None:
    if not path:
        return None
    file = Path(path)
    try:
        return base64.b64encode(file.read_bytes()).decode()
    finally:
        file.unlink(missing_ok=True)


def local_ask(rt: Runtime, model: str, *, board_reply: bool = True) -> agent.Ask:
    """The designer model on this Mac. A board turn thinks first and writes its JSON freely; a retry (Call.strict) is
    held to the reply schema, which always parses but leaves no room to think (oMLX starts the grammar at the first
    token for a model with no reasoning parser). A brief is plain text."""
    if not rt.reg.model(model).vision:
        raise Fatal(f"{model} cannot see images; the {DRAW_ROLE} role needs a vision model")
    # The designer thinks before it draws (owner, 2026-12-17: turns with thinking off gave shallow diagrams).
    effort = rt.roles.get(DRAW_ROLE).reasoning or "medium"
    extra, strict_extra = sampling_body(rt, model, effort), sampling_body(rt, model, "off")

    async def ask(call: providers.Call) -> str:
        content: list[dict[str, Any]] = []
        if call.image_png_b64:
            content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{call.image_png_b64}"}})
        content.append({"type": "text", "text": call.text})
        messages: list[dict[str, Any]] = [{"role": "system", "content": call.system},
                                          {"role": "user", "content": content}]
        try:
            # A free answer broke its JSON on long turns (2026-12-17: "Expecting ',' delimiter" twice), so the retry
            # is held to the reply's schema.
            strict = board_reply and call.strict
            return await rt.llm.chat(model, messages, max_tokens=MAX_TOKENS, reasoning="off" if strict else effort,
                                     extra=strict_extra if strict else extra,
                                     response_format=RESPONSE_FORMAT if strict else None)
        except TruncatedError as exc:
            raise Fatal(str(exc)) from exc

    return ask


def cloud_ask(rt: Runtime, boards: Boards, provider: providers.ProviderId) -> agent.Ask:
    spec = providers.SPECS[provider]
    key = providers.key_for(rt.paths, provider)
    if not key:
        raise providers.ProviderError("no_key", f"no {spec.label} key is set; add it in the Draw tab")
    settings = boards.ai_settings()
    model = settings.models.get(provider) or spec.suggested_model
    if not model:
        raise providers.ProviderError("bad_model", f"choose a {spec.label} model in the Draw tab")
    base = settings.custom_url if provider == "custom" else spec.base_url

    async def ask(call: providers.Call) -> str:
        if provider == "claude":
            from law.draw.actions import REPLY_SCHEMA
            return await providers.claude(key, model, call, REPLY_SCHEMA)
        if not base:
            raise providers.ProviderError("bad_model", "set the custom service URL in the Draw tab")
        return await providers.openai_compatible(base, key, model, call, spec.label)

    return ask


def _placed(checked: actions.Checked, shapes: list[agent.Shape], page: str,
            pages: list[agent.BoardPage]) -> actions.Checked:
    """Diagrams redrawn in place, new work moved clear of what is on its page, LAW's bookkeeping removed."""
    on = {bp.name: [s.model_dump() for s in bp.shapes] for bp in pages}
    here = [s.model_dump() for s in shapes]
    if page:
        on[page] = here
    return actions.place(checked, here, on)


def make_handlers(rt: Runtime) -> dict[str, Any]:
    async def draw_turn(ctx: Context) -> Outcome:
        p = ctx.job.payload
        board_id = str(p.get("board", ""))
        provider = str(p.get("provider", "local"))
        boards = Boards(rt.paths)
        try:
            boards.get(board_id)
        except KeyError as exc:
            raise Fatal(str(exc)) from exc
        shapes = [agent.Shape.model_validate(s) for s in p.get("shapes", [])]
        history = [agent.Said.model_validate(h) for h in p.get("history", [])]
        page = str(p.get("page", ""))
        pages = [agent.BoardPage.model_validate(bp) for bp in p.get("pages", [])]
        image = await asyncio.to_thread(_read_image, p.get("image"))
        if not is_cloud(provider):
            model = ctx.job.resource.removeprefix("llm:") or rt.model_id(DRAW_ROLE)
            await ctx.progress("🖍️ thinking on this Mac")
            try:
                checked = await agent.turn(local_ask(rt, model), shapes, history, str(p.get("words", "")), image,
                                           page, pages)
                checked = _placed(await render.with_pictures(checked), shapes, page, pages)
            except ValueError as exc:
                raise Fatal(f"the local AI gave no usable answer: {exc}") from exc
            return Done({**checked.model_dump(), "provider": provider})
        pid: providers.ProviderId = provider  # type: ignore[assignment]
        await ctx.progress(f"☁️ asking {providers.SPECS[pid].label}")
        try:
            ask = cloud_ask(rt, boards, pid)

            async def counted(call: providers.Call) -> str:
                await asyncio.to_thread(boards.count_cloud_call, board_id)
                return await ask(call)

            checked = await agent.turn(counted, shapes, history, str(p.get("words", "")), image, page, pages)
            checked = _placed(await render.with_pictures(checked), shapes, page, pages)
        except providers.ProviderError as exc:
            return Done({"error": str(exc), "error_kind": exc.kind, "offer_local": True, "provider": provider,
                         "cloud_calls": boards.get(board_id).cloud_calls})
        except ValueError as exc:
            return Done({"error": f"{providers.SPECS[pid].label} gave no usable answer: {exc}", "error_kind": "failed",
                         "offer_local": True, "provider": provider, "cloud_calls": boards.get(board_id).cloud_calls})
        return Done({**checked.model_dump(), "provider": provider, "cloud_calls": boards.get(board_id).cloud_calls})

    async def draw_brief(ctx: Context) -> Outcome:
        """The project brief drafted from a board, always by the local AI (the owner edits it before anything runs)."""
        p = ctx.job.payload
        try:
            Boards(rt.paths).get(str(p.get("board", "")))
        except KeyError as exc:
            raise Fatal(str(exc)) from exc
        shapes = [agent.Shape.model_validate(s) for s in p.get("shapes", [])]
        history = [agent.Said.model_validate(h) for h in p.get("history", [])]
        image = await asyncio.to_thread(_read_image, p.get("image"))
        model = ctx.job.resource.removeprefix("llm:") or rt.model_id(DRAW_ROLE)
        await ctx.progress("📝 drafting the project brief on this Mac")
        try:
            ask = local_ask(rt, model, board_reply=False)
            text = await agent.brief(ask, shapes, history, str(p.get("words", "")), image)
        except ValueError as exc:
            raise Fatal(f"the local AI could not draft a usable brief: {exc}") from exc
        return Done({"brief": text})

    async def tldraw_key(ctx: Context) -> Outcome:
        """Get the owner's tldraw licence key for an address: tldraw's form, then its email (law.draw.keyfetch)."""
        p = ctx.job.payload
        host, reason = str(p.get("host", "")).lower(), p.get("reason", "missing")
        if reason not in ("missing", "trial-ending", "owner"):
            raise Fatal(f"unknown reason {reason!r}")

        async def say(text: str) -> None:
            await ctx.progress(text)
            await asyncio.to_thread(_tell_owner, rt, text)

        try:
            entry = await keyfetch.fetch(rt.paths, host, reason, say)
        except keyfetch.KeyFetchError as exc:
            keyfetch.record(rt.paths, host, status="failed", error=str(exc))
            raise Fatal(str(exc)) from exc
        return Done(entry)

    return {"draw_turn": draw_turn, "draw_brief": draw_brief, "tldraw_key": tldraw_key}


def _tell_owner(rt: Runtime, text: str) -> None:
    """A message to the owner's Telegram (Tony's chat); a failure is only logged, the job goes on."""
    from law import deliver

    try:
        deliver.to_telegram(rt.paths.env_file, [], text)
    except deliver.DeliveryError as exc:
        log.warning("could not message the owner: %s", exc)
