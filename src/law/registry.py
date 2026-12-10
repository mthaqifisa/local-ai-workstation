"""Typed view of settings/registry.yaml — the single source of truth (ADR-0008)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Colima(_Strict):
    cpus: int = Field(ge=1)
    memory_gb: int = Field(ge=2)
    disk_gb: int = Field(ge=20)


class Machine(_Strict):
    total_gb: int
    macos_reserve_gb: int
    colima: Colima
    model_budget_gb: int
    llm_ssd_cache_gb: int = Field(default=20, ge=1)
    llm_idle_unload_min: int = Field(default=5, ge=1)  # oMLX frees an idle model's memory after this

    @model_validator(mode="after")
    def _budget_fits(self) -> Machine:
        if self.model_budget_gb + self.macos_reserve_gb + self.colima.memory_gb > self.total_gb:
            raise ValueError("model_budget_gb + macos_reserve_gb + colima.memory_gb exceeds total_gb")
        return self


class Network(_Strict):
    bind: str
    loopback: str


class Ports(_Strict):
    llm_public: int
    llm_internal: int
    law_api: int
    law_public: int
    open_webui: int
    homepage: int
    portainer: int
    searxng: int
    comfyui: int
    valkey: int
    board: int       # Draw tab: tldraw editor + sync rooms (law-board container, ADR-0037)
    board_tls: int   # the same board over HTTPS (Caddy, internal CA): Safari gives the mic only to secure pages

    @model_validator(mode="after")
    def _unique(self) -> Ports:
        values = list(self.model_dump().values())
        if len(values) != len(set(values)):
            raise ValueError("ports must be unique")
        return self


class Service(_Strict):
    kind: Literal["launchd", "compose"]
    label: str | None = None
    requires_secret: str | None = None


class Sampling(_Strict):
    """A model's sampling as its model card recommends: the setting its published scores were measured at.
    Too low a temperature makes thinking models loop and repeat (the Qwen and Gemma cards say so)."""
    temperature: float = Field(ge=0, le=2)
    top_p: float = Field(gt=0, le=1)
    top_k: int = Field(ge=0)
    min_p: float = 0.0
    presence_penalty: float = 0.0

    def body(self) -> dict[str, float | int]:
        """The request fields (OpenAI-compatible names, as oMLX reads them)."""
        return self.model_dump()


class LlmModel(_Strict):
    id: str
    repo: str
    revision: str = Field(min_length=40, max_length=40)
    license: str
    disk_gb: float
    mem_gb: float
    lane: Literal["heavy", "light"]
    vision: bool = False
    context: int | None = None
    roles: list[str]
    # the vendor's sampling with thinking on, and with it off ("instruct"); a role's own temperature applies only
    # to a model without them
    sampling: dict[Literal["thinking", "instruct"], Sampling] = Field(default_factory=dict)
    # speculative decoding: the id of another llm_models entry that drafts for this one (oMLX's dflash_draft_model)
    draft: str | None = None
    # per-model oMLX settings (keys of its model_settings.json, e.g. dflash_enabled), applied by `law install`
    omlx: dict[str, bool | int | float | str] = Field(default_factory=dict)
    # LAW thinking level -> the level this model knows, for a model without one of LAW's levels (Qwen4 has xhigh,
    # high, low and off, no medium). A level not listed goes through unchanged.
    efforts: dict[str, str] = Field(default_factory=dict)

    def effort(self, level: str) -> str:
        """The reasoning effort to send this model for a LAW thinking level."""
        return self.efforts.get(level, level)

    def sampling_for(self, effort: str | None) -> Sampling | None:
        """The recommended sampling at a thinking level ("off" is the instruct mode)."""
        if effort == "off" and "instruct" in self.sampling:
            return self.sampling["instruct"]
        return self.sampling.get("thinking")


class FastVideo(_Strict):
    """A distilled few-step profile (e.g. Wan 2.2 Lightning): minutes per clip instead of most of an hour."""
    steps: int
    guidance: float
    guidance_2: float
    flow_shift: float
    loras: list[str]  # "repo@revision:path/in/repo.safetensors", pre-downloaded by `law install`
    lora_roles: list[str]

    def lora_args(self, hf_home: Path) -> list[str]:
        """Absolute paths of the pinned LoRA files in the shared HF cache (pre-downloaded by `law install`).
        mlx-gen does not resolve `repo:path` from the cache by itself ("will not download LoRA files during
        generation"), so it gets the files. A file that is missing falls back to the `repo:path` form."""
        out = []
        for lora in self.loras:
            ref, path = lora.split(":", 1)
            repo, _, rev = ref.partition("@")
            local = hf_home / "hub" / f"models--{repo.replace('/', '--')}" / "snapshots" / rev / path
            out.append(str(local) if rev and local.is_file() else f"{repo}:{path}")
        return out


class Media(_Strict):
    tool: str
    model: str
    # The Hugging Face repo the tool actually downloads (mflux resolves short names like qwen-image-2.1).
    hf_repo: str | None = None
    # Companion repos the tool also downloads; `repo@revision` is pre-downloaded at that pin like hf_revision.
    hf_extra: list[str] = Field(default_factory=list)
    hf_revision: str | None = None  # pin; `law install` pre-downloads the repo at this revision
    prefetch: bool = True
    mem_gb: float
    lane: Literal["heavy", "light"]
    license: str
    quantize: int | None = None
    steps: int | None = None
    voice: str | None = None
    fast: FastVideo | None = None


class Tool(_Strict):
    name: str
    spec: str
    python: str
    check: str
    with_: list[str] = Field(default_factory=list, alias="with")
    own_venv: bool = False
    link: bool = True  # own_venv only: link `check` into runtime/bin (off when the name would clash)


class Pins(_Strict):
    """Exact versions of the agent and model runtimes: one source of truth for the installer and `law doctor`."""
    opencode: str  # npm opencode-ai, installed into ~/LAW/runtime/opencode and linked into ~/LAW/runtime/bin
    omlx: str      # Homebrew jundot/omlx/omlx (Brewfile keeps with-custom-kernel)
    # Python packages installed into oMLX's own Python (Homebrew libexec) that a model's tokenizer imports;
    # `brew upgrade omlx` drops them, `law install` puts them back. Exact versions ("name==x.y.z").
    omlx_python: list[str] = Field(default_factory=list)


class ComfyUI(_Strict):
    repo: str
    tag: str
    python: str


class TelegramSettings(_Strict):
    notify_sources: list[str] = Field(default_factory=lambda: ["cli", "api", "console"])


class Retention(_Strict):
    """How long LAW keeps history. Pruned every 6 hours by the worker and by `law reclaim`; editable in the
    Console (Storage). Live jobs are never pruned."""
    jobs_days: int = Field(default=14, ge=1)            # finished jobs and their progress logs
    agent_sessions_days: int = Field(default=14, ge=1)  # agents' full conversations (OpenCode sessions)
    logs_days: int = Field(default=14, ge=1)            # rotated logs in ~/LAW/logs
    trash_days: int = Field(default=7, ge=1)            # ~/LAW/trash


class Registry(_Strict):
    version: int
    machine: Machine
    network: Network
    ports: Ports
    services: dict[str, Service]
    llm_models: list[LlmModel]
    media: dict[str, Media] = {}
    tools: list[Tool] = []
    pins: Pins | None = None
    comfyui: ComfyUI | None = None
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    retention: Retention = Field(default_factory=Retention)

    @model_validator(mode="after")
    def _models_fit(self) -> Registry:
        ids = [m.id for m in self.llm_models]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate model id")
        for m in self.llm_models:
            if m.mem_gb > self.machine.model_budget_gb:
                raise ValueError(f"model {m.id} needs {m.mem_gb} GB > budget {self.machine.model_budget_gb}")
            if m.draft is not None and (m.draft not in ids or m.draft == m.id):
                raise ValueError(f"model {m.id}: draft {m.draft!r} is not another llm_models entry")
        return self

    def hf_repos_in_use(self) -> set[str]:
        """HF cache repos that `law reclaim` must keep."""
        repos = {m.hf_repo or m.model for m in self.media.values()}
        repos |= {r.split("@")[0] for m in self.media.values() for r in m.hf_extra}
        repos |= {r.split("@")[0] for m in self.media.values() if m.fast for r in m.fast.loras}
        return {r for r in repos if "/" in r}

    def model(self, model_id: str) -> LlmModel:
        for m in self.llm_models:
            if m.id == model_id:
                return m
        raise KeyError(model_id)

    def model_for_role(self, role: str) -> LlmModel:
        for m in self.llm_models:
            if role in m.roles:
                return m
        return self.model_for_role("default") if role != "default" else self.llm_models[0]


def load(path: Path) -> Registry:
    return Registry.model_validate(yaml.safe_load(path.read_text()))


def digest(path: Path) -> str:
    """Short hash of the registry; embedded in generated files so changes trigger reloads."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]
