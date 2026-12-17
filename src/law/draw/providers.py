"""Which AI draws on a board: local (default, nothing leaves the Mac) or a cloud provider with the owner's own key.

Two wire formats cover every option: the Anthropic Messages API (official SDK) for Claude, and OpenAI-compatible chat
completions for the local oMLX server (through Caddy), OpenAI, Gemini's OpenAI endpoint and any custom URL. Keys live
only in ~/LAW/state/.env and are shown masked; only the board's words, shape list and screenshot are sent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import httpx

from law import secrets
from law.paths import LawPaths

ProviderId = Literal["local", "claude", "openai", "gemini", "custom"]
PROVIDER_IDS: tuple[ProviderId, ...] = ("local", "claude", "openai", "gemini", "custom")


@dataclass(frozen=True)
class Spec:
    label: str
    cloud: bool
    key_name: str | None  # its key in ~/LAW/state/.env
    base_url: str | None  # OpenAI-compatible base; None for Claude (SDK) and custom (owner's URL)
    suggested_model: str | None  # a starting point; the owner picks from the provider's live model list
    key_page: str | None = None  # where the owner creates a key (the provider's own page)


SPECS: dict[ProviderId, Spec] = {
    "local": Spec("Local (this Mac)", False, None, None, None),
    # claude-opus-5-5: Anthropic's current default model (claude-api reference, 2026-11-03).
    "claude": Spec("Claude", True, "ANTHROPIC_API_KEY", None, "claude-opus-5-5",
                   "https://platform.claude.com/settings/keys"),
    # From each provider's own model page (2026-12-10); LAW checks the live /models list when the key is saved.
    "openai": Spec("OpenAI", True, "OPENAI_API_KEY", "https://api.openai.com/v1", "gpt-6.1-terra",
                   "https://platform.openai.com/api-keys"),
    "gemini": Spec("Gemini", True, "GEMINI_API_KEY", "https://generativelanguage.googleapis.com/v1beta/openai",
                   "gemini-3.8-flash", "https://aistudio.google.com/apikey"),
    "custom": Spec("Custom (OpenAI-compatible)", True, "LAW_BOARD_CUSTOM_KEY", None, None),
}


def setup_steps(provider: ProviderId) -> list[str]:
    """What the owner does to use a cloud provider for drawing, shown in the Draw tab until it is set up."""
    spec = SPECS[provider]
    if not spec.cloud:
        return []
    where = (f"Create a key on {spec.label}'s own page: {spec.key_page}" if spec.key_page
             else "Get the base URL (ending in /v1) and a key from your OpenAI-compatible service")
    return [
        f"{spec.label} is a paid cloud service billed to your own account; LAW only uses it for drawing on boards "
        "you switch to it. Voice, project briefs and everything else stay on this Mac.",
        where + ("" if spec.key_page else " and enter the URL below") + ".",
        "On the Mac, open the LAW Console's Draw tab, choose it under Board AI and paste the key. LAW keeps it only "
        "in ~/LAW/state/.env on this Mac (readable by you only); it is never written to the repo or the board "
        "files, and only its last 4 characters are shown again.",
        "Pick a model and press Check and save: LAW tests the key with the provider before keeping it.",
        "Each turn sends the board's words, shape list and a screenshot to the provider; the turn count is shown.",
    ]


ErrorKind = Literal["no_key", "auth", "rate_limit", "offline", "refused", "bad_model", "failed"]


class ProviderError(Exception):
    """A cloud call that did not work, with a kind the board shows and a hint (switch to local)."""

    def __init__(self, kind: ErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def mask(key: str) -> str:
    return f"…{key[-4:]}" if len(key) >= 12 else "set"


def key_for(paths: LawPaths, provider: ProviderId) -> str | None:
    name = SPECS[provider].key_name
    return secrets.read(paths.env_file).get(name) if name else None


def set_key(paths: LawPaths, provider: ProviderId, key: str | None) -> None:
    """Store or (with None/empty) remove a provider's key in ~/LAW/state/.env (0600)."""
    name = SPECS[provider].key_name
    if name is None:
        raise ValueError(f"{SPECS[provider].label} needs no key")
    values = secrets.read(paths.env_file)
    if key and key.strip():
        values[name] = key.strip()
    else:
        values.pop(name, None)
    secrets.write(paths.env_file, values)


@dataclass(frozen=True)
class Call:
    """One board turn's request, provider-neutral."""

    system: str
    text: str
    image_png_b64: str | None
    strict: bool = False  # a retry: the answer must be the reply's JSON (the local model is held to its schema)


def _openai_messages(call: Call) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = []
    if call.image_png_b64:
        content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{call.image_png_b64}"}})
    content.append({"type": "text", "text": call.text})
    return [{"role": "system", "content": call.system}, {"role": "user", "content": content}]


def _http_error(provider: str, exc: httpx.HTTPStatusError) -> ProviderError:
    status = exc.response.status_code
    detail = exc.response.text[:300]
    if status in (401, 403):
        return ProviderError("auth", f"{provider} refused the key ({status})")
    if status == 429:
        return ProviderError("rate_limit", f"{provider} rate limit or quota reached")
    if status == 404 or (status == 400 and "model" in detail.lower()):
        return ProviderError("bad_model", f"{provider} does not know that model: {detail}")
    return ProviderError("failed", f"{provider} answered {status}: {detail}")


async def openai_compatible(base_url: str, key: str, model: str, call: Call, provider: str,
                            timeout_s: float = 120) -> str:
    """One chat completion against an OpenAI-compatible cloud endpoint, asking for a JSON object."""
    body = {"model": model, "messages": _openai_messages(call), "response_format": {"type": "json_object"}}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=10)) as client:
            r = await client.post(f"{base_url.rstrip('/')}/chat/completions", json=body,
                                  headers={"Authorization": f"Bearer {key}"})
            r.raise_for_status()
            return str(r.json()["choices"][0]["message"].get("content") or "")
    except httpx.HTTPStatusError as exc:
        raise _http_error(provider, exc) from exc
    except (httpx.TransportError, OSError) as exc:
        raise ProviderError("offline", f"{provider} is unreachable (offline?): {exc}") from exc
    except (KeyError, IndexError, ValueError) as exc:
        raise ProviderError("failed", f"{provider} sent an answer LAW could not read") from exc


async def list_models(base_url: str, key: str, provider: str) -> list[str]:
    """The model ids an OpenAI-compatible provider offers this key (checked when the owner saves it)."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=10)) as client:
            r = await client.get(f"{base_url.rstrip('/')}/models", headers={"Authorization": f"Bearer {key}"})
            r.raise_for_status()
            ids = [str(m["id"]).removeprefix("models/") for m in r.json().get("data", [])]
    except httpx.HTTPStatusError as exc:
        raise _http_error(provider, exc) from exc
    except (httpx.TransportError, OSError) as exc:
        raise ProviderError("offline", f"{provider} is unreachable (offline?): {exc}") from exc
    except (KeyError, ValueError, AttributeError) as exc:
        raise ProviderError("failed", f"{provider} sent a model list LAW could not read") from exc
    return sorted(set(ids))


async def claude(key: str, model: str, call: Call, schema: dict[str, Any], timeout_s: float = 120) -> str:
    """One Messages API call with structured JSON output, low effort (a drawing turn is short and interactive),
    and server-side refusal fallbacks."""
    import anthropic
    from anthropic.types.beta import BetaContentBlockParam

    content: list[BetaContentBlockParam] = []
    if call.image_png_b64:
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                    "data": call.image_png_b64}})
    content.append({"type": "text", "text": call.text})
    client = anthropic.AsyncAnthropic(api_key=key, timeout=timeout_s, max_retries=1)
    try:
        response = await client.beta.messages.create(
            model=model, max_tokens=16000, system=call.system,
            messages=[{"role": "user", "content": content}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        )
    except anthropic.AuthenticationError as exc:
        raise ProviderError("auth", "Claude refused the key") from exc
    except anthropic.PermissionDeniedError as exc:
        raise ProviderError("auth", f"Claude: {exc.message}") from exc
    except anthropic.NotFoundError as exc:
        raise ProviderError("bad_model", f"Claude does not know model {model}") from exc
    except anthropic.RateLimitError as exc:
        raise ProviderError("rate_limit", "Claude rate limit reached") from exc
    except anthropic.APIConnectionError as exc:
        raise ProviderError("offline", "Claude is unreachable (offline?)") from exc
    except anthropic.APIStatusError as exc:
        raise ProviderError("failed", f"Claude answered {exc.status_code}: {exc.message}") from exc
    finally:
        await client.close()
    if response.stop_reason == "refusal":
        raise ProviderError("refused", "Claude declined this request")
    return "".join(b.text for b in response.content if b.type == "text")
