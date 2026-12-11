"""Tile colours and icons for architecture diagrams (ADR-0038).

Icons come from two open sets installed by `law install --only diagram-tools` in ~/LAW/runtime/diagram:
Tabler (MIT, line icons for kinds of component) and Simple Icons (CC0, product logos, named `brand:<slug>`).
Both are read from disk and inlined into the SVG, so a diagram never loads anything from the network.
"""

from __future__ import annotations

import difflib
import functools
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


def tile(kind: Kind, color: Tint | None, name: str | None) -> tuple[tuple[str, str], str]:
    """A node's gradient stops and icon name."""
    tint, default_icon = KINDS[kind]
    return TINTS[color or tint], name or default_icon
