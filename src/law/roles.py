"""Typed view of settings/roles.yaml."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict

# The web is every agent's default (owner 2026-11-24: "all agents should have web search capability ... it should be a
# default"). OpenCode has only webfetch, so without this the agents guessed addresses (a research ticket tried
# pidm.com.my for an hour; a search finds the official pidm.gov.my page with the figure at once).
SEARCH_NOTE = ("You have the web. Use it whenever a fact may have changed or you are not sure of it (figures, rules, "
               "versions, dates, names): search first, do not guess a site's address. In a shell, "
               "`law search \"<query>\"` (LAW's own SearXNG) prints JSON results with title, url and snippet; without "
               "a shell, use the web_search tool. Prefer the official source (the regulator's, the agency's or the "
               "company's own site), then reputable news, and open the page (webfetch, curl or fetch_page) to confirm "
               "the fact before you use it. If a search or a page fails (an error, a refusal, an empty or script-only "
               "page), switch to the headless browser and crawler at once instead of guessing: in a shell `law browse "
               "<url> --find \"words\"` renders the page as a browser sees it and `law crawl <site> --find \"words\"` "
               "follows the site's own links to the pages that mention them; without a shell, fetch_page falls back "
               "to the browser itself and crawl_site crawls. When the headless browser fails too, these open the "
               "page in LAW's Chrome window; a CAPTCHA there goes to the owner (Tony pings them) and the command "
               "waits up to 10 minutes for them to solve it. Never try to get around a CAPTCHA yourself: wait for "
               "that, or use another source.\n"
               "Your built-in knowledge stops at your training date and the world has moved on since: newer releases, "
               "versions, prices, laws and events exist that you have never seen. Treat what you remember as possibly "
               "outdated. For anything that can change, the web is the source, not your memory. A fact you do not "
               "recognise is not wrong because it is new to you: search it before you call it invented or outdated.")


class Role(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    model_role: str
    temperature: float
    reasoning: Literal["off", "low", "medium", "xhigh"] = "medium"
    tools: list[str]
    # Chat answers up to this many characters skip the independent review (ADR-0017); 0 reviews every answer.
    quick_reply_chars: int = 0
    summary: str
    prompt: str


class Roles(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: int
    house_standard: str
    roles: dict[str, Role]

    def system_prompt(self, name: str, today: date | None = None) -> str:
        """The role's prompt with the web note. `today` (live requests) states the date; rendered agent configs
        outlive the day they are written, so they tell the agent to read the clock instead."""
        when = (f"Today is {today:%A %d %B %Y}." if today else
                "Run `date` for today's date; never assume the year from your training.")
        return f"{self.roles[name].prompt.strip()}\n\n{SEARCH_NOTE} {when}\n\n{self.house_standard.strip()}"

    def get(self, name: str) -> Role:
        if name not in self.roles:
            raise KeyError(f"unknown role {name!r}; known: {', '.join(sorted(self.roles))}")
        return self.roles[name]


def load(path: Path) -> Roles:
    return Roles.model_validate(yaml.safe_load(path.read_text()))
