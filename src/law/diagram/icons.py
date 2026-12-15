"""Tile colours and icons for architecture diagrams (ADR-0038).

Icons come from two open sets installed by `law install --only diagram-tools` in ~/LAW/runtime/diagram:
Tabler (MIT, line icons for kinds of component) and Simple Icons (CC0, product logos, named `brand:<slug>`).
Both are read from disk and inlined into the SVG, so a diagram never loads anything from the network.
A part that is a named product shows its own logo (owner, 2026-12-15): given as icon: brand:<slug>, or found from
the technology line when that names one product in Simple Icons. Emoji never stand in for an icon (spec.EMOJI).
"""

from __future__ import annotations

import difflib
import functools
import json
import os
import re
from pathlib import Path

from law.diagram.spec import Kind, Tint

# Tile fills: a top and a bottom stop of a soft vertical gradient, readable with a white icon.
TINTS: dict[Tint, tuple[str, str]] = {
    "blue": ("#3B82F6", "#1D4ED8"), "sky": ("#38BDF8", "#0284C7"), "indigo": ("#818CF8", "#4F46E5"),
    "violet": ("#A78BFA", "#7C3AED"), "purple": ("#C084FC", "#9333EA"), "pink": ("#F472B6", "#DB2777"),
    "red": ("#F87171", "#DC2626"), "orange": ("#FB923C", "#EA580C"), "amber": ("#FBBF24", "#D97706"),
    "yellow": ("#FACC15", "#CA8A04"), "green": ("#4ADE80", "#16A34A"), "teal": ("#2DD4BF", "#0D9488"),
    "slate": ("#94A3B8", "#475569"), "grey": ("#A1A1AA", "#52525B"),
}

KINDS: dict[Kind, tuple[Tint, str]] = {
    "user": ("slate", "user"), "client": ("indigo", "device-mobile"), "web": ("indigo", "browser"),
    "gateway": ("blue", "api"), "service": ("sky", "settings"), "function": ("sky", "code"),
    "database": ("green", "database"), "cache": ("red", "bolt"), "queue": ("purple", "stack-2"),
    "stream": ("purple", "arrows-split"), "connector": ("orange", "plug-connected"), "storage": ("teal", "bucket"),
    "search": ("amber", "search"), "ai": ("pink", "brain"), "security": ("slate", "shield-lock"),
    "monitoring": ("yellow", "chart-line"), "external": ("grey", "world"), "network": ("teal", "network"),
    "compute": ("blue", "cpu"), "container": ("sky", "box"), "scheduler": ("amber", "calendar-time"),
    "analytics": ("violet", "chart-pie"), "email": ("orange", "mail"), "payment": ("green", "credit-card"),
    "ledger": ("yellow", "book"), "file": ("grey", "file"),
}

# Names agents reach for that Simple Icons spells differently.
BRAND_ALIASES = {"kafka": "apachekafka", "postgres": "postgresql", "k8s": "kubernetes", "mongo": "mongodb",
                 "elastic": "elasticsearch", "spark": "apachespark", "flink": "apacheflink", "gcp": "googlecloud"}


def modules() -> Path:
    """The folder holding node_modules/ for the layout engine and icon sets."""
    env = os.environ.get("LAW_DIAGRAM_MODULES")
    if env:
        return Path(env)
    from law.paths import LawPaths

    return LawPaths.from_env().runtime / "diagram"


def _tabler_dir() -> Path:
    return modules() / "node_modules" / "@tabler" / "icons" / "icons" / "outline"


def _brand_dir() -> Path:
    return modules() / "node_modules" / "simple-icons" / "icons"


def has_logo(slug: str) -> bool:
    """Whether Simple Icons, as installed, has this logo."""
    return (_brand_dir() / f"{slug}.svg").is_file()


def fold(name: str) -> str:
    """A product name folded the way Simple Icons folds titles into slugs."""
    return re.sub(r"[^a-z0-9]", "", name.lower().replace("+", "plus").replace("&", "and").replace(".", "dot"))


@functools.cache
def brands() -> dict[str, tuple[str, str]]:
    """Every product Simple Icons has a logo for: its folded title, aliases and slug, each to its slug and title."""
    data = modules() / "node_modules" / "simple-icons" / "data" / "simple-icons.json"
    if not data.is_file():
        return {}
    raw = json.loads(data.read_text(encoding="utf-8"))
    out: dict[str, tuple[str, str]] = {}
    for item in raw if isinstance(raw, list) else raw.get("icons", []):
        slug = item.get("slug") or fold(item["title"])
        aliases = item.get("aliases") or {}
        names = [item["title"], slug, *aliases.get("aka", []), *(aliases.get("loc") or {}).values(),
                 *(d.get("title", "") for d in aliases.get("dup", []))]
        for name in names:
            out.setdefault(fold(name), (slug, item["title"]))
    for alias, slug in BRAND_ALIASES.items():
        out.setdefault(alias, (slug, alias))
    return out


VERSION = re.compile(r"\bv?\d+(?:\.\d+)*[a-z]?\b", re.IGNORECASE)
PARTS = re.compile(r"\s*(?:[/,+|()]|\bon\b|\bwith\b|\band\b)\s*", re.IGNORECASE)
PROPER = re.compile(r"\s|[a-z][A-Z]|\d")  # "Apple Pay", "PostgreSQL", "S3": a name, not an everyday word


def brand_for(text: str, proper_only: bool = False) -> str | None:
    """The Simple Icons slug of the one product `text` names (a version number aside), or None.
    With proper_only (a component's own label), a one-word everyday label ("Ledger") is never read as a product."""
    words = " ".join(VERSION.sub(" ", text).split())
    if not words or (proper_only and not PROPER.search(words)):
        return None
    def named(part: str) -> str | None:
        hit = brands().get(fold(part))
        # An acronym is its own thing: "SWIFT" the bank network is not Swift the language.
        return hit[0] if hit and not (part.isupper() and len(part) > 1 and not hit[1].isupper()) else None

    whole = named(words)
    if whole or proper_only:
        return whole
    found = {slug for p in PARTS.split(words) if p and (slug := named(p))}
    return found.pop() if len(found) == 1 else None


_INNER = re.compile(r"<svg[^>]*>(.*)</svg>", re.DOTALL)
_TITLE = re.compile(r"<title>.*?</title>", re.DOTALL)
_BLANK = re.compile(r'<path stroke="none" d="M0 0h24v24H0z" fill="none"\s*/>')


@functools.cache
def icon(name: str) -> tuple[str, bool]:
    """An icon's SVG body on a 24x24 grid, and whether it is a filled logo (True) or a line icon (False).
    Raises ValueError naming close matches when there is no such icon."""
    brand = name.startswith("brand:")
    slug = name.removeprefix("brand:").strip().lower()
    if brand:
        slug = BRAND_ALIASES.get(slug, slug)
    folder = _brand_dir() if brand else _tabler_dir()
    path = folder / f"{slug}.svg"
    if not path.is_file():
        if not folder.is_dir():
            raise ValueError("the icon sets are not installed (`law install --only diagram-tools`)")
        close = difflib.get_close_matches(slug, [p.stem for p in folder.glob("*.svg")], n=4, cutoff=0.6)
        names = ", ".join(("brand:" if brand else "") + c for c in close)
        kind = "product logo" if brand else "icon"
        raise ValueError(f"no {kind} {name}" + (f"; close: {names}" if names else
                                                  "; use the kind's own icon or a Tabler icon name"))
    m = _INNER.search(path.read_text(encoding="utf-8"))
    body = _BLANK.sub("", _TITLE.sub("", m.group(1) if m else "")).strip()
    return body, brand


def tile(kind: Kind, color: Tint | None, name: str | None, tech: str = "",
         label: str = "") -> tuple[tuple[str, str], str]:
    """A node's gradient stops and icon name: the icon it was given, else the logo of the product its technology
    (or its own name) names, else its kind's icon. A person is never drawn as a logo."""
    tint, default_icon = KINDS[kind]
    if not name and kind != "user":
        slug = brand_for(tech) or brand_for(label, proper_only=True)
        name = f"brand:{slug}" if slug and has_logo(slug) else None
    return TINTS[color or tint], name or default_icon
