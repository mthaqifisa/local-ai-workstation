"""Architecture, flow, sequence and ER diagrams in LAW's house style, for the Draw tab, documents, R&D and books
(ADR-0038).

    spec (what the agent writes) -> layout (ELK; sequence diagrams: law.diagram.sequence; ER diagrams:
    law.diagram.erd) -> SVG (house style)
    -> PNG (headless Chromium)

Every render runs the deterministic checks (law.diagram.check) and, for the PNG, measures every text in the browser.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path

from law.diagram import check, draw, erd, layout, sequence
from law.diagram.spec import GUIDE, Spec, load, parse

SCALE = 2  # device pixels per SVG pixel: sharp in print and on Retina screens
TIMEOUT_MS = 20_000

__all__ = ["GUIDE", "Rendered", "Spec", "load", "parse", "render", "render_file", "to_png"]


@dataclass
class Rendered:
    svg: str
    width: float
    height: float
    problems: list[str] = field(default_factory=list)


def render(spec: Spec) -> Rendered:
    """Lay out and draw a spec; problems lists what the checks found (empty: it passed)."""
    if spec.type == "sequence":
        drawn = sequence.render(spec)
        return Rendered(drawn.svg, drawn.width, drawn.height, drawn.problems)
    if spec.type == "erd":
        table = erd.render(spec)
        return Rendered(table.svg, table.width, table.height, table.problems)
    lay = layout.lay_out(spec)
    return Rendered(draw.svg(lay), lay.width, lay.height, check.problems(lay))


_FIT = """() => [...document.querySelectorAll('text[data-fit]')].flatMap((t) => {
  const w = t.getBBox().width, max = Number(t.dataset.fit)
  return w > max + 1 ? [`"${t.textContent}" is ${Math.round(w)} px wide in a ${max} px space`] : []
})"""


async def to_png(svg_text: str, scale: int = SCALE) -> tuple[bytes, list[str]]:
    """The SVG as a PNG from headless Chromium (scripts in the page off, no network), and any text that does not fit
    its space as the browser measured it."""
    from law.paths import LawPaths

    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(LawPaths.from_env().cache / "playwright"))
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            ctx = await browser.new_context(device_scale_factor=scale, java_script_enabled=True, offline=True)
            page = await ctx.new_page()
            page.set_default_timeout(TIMEOUT_MS)
            await page.set_content(f"<!doctype html><html><body style='margin:0'>{svg_text}</body></html>")
            unfit: list[str] = await page.evaluate(_FIT)
            png = await page.locator("svg").first.screenshot(type="png")
        finally:
            await browser.close()
    return png, unfit


def render_file(src: Path, out_dir: Path | None = None, png: bool = True) -> tuple[list[Path], list[str]]:
    """Render diagrams/<name>.arch.yaml to <name>.svg and <name>.png beside it (or in out_dir).
    Returns the files written and the problems found; files are written even when there are problems."""
    spec = load(src)
    result = render(spec)
    stem = src.name.removesuffix(".yaml").removesuffix(".yml").removesuffix(".json").removesuffix(".arch")
    folder = out_dir or src.parent
    folder.mkdir(parents=True, exist_ok=True)
    svg_path = folder / f"{stem}.svg"
    svg_path.write_text(result.svg, encoding="utf-8")
    written = [svg_path]
    problems = list(result.problems)
    if png:
        data, unfit = asyncio.run(to_png(result.svg))
        png_path = folder / f"{stem}.png"
        png_path.write_bytes(data)
        written.append(png_path)
        problems += unfit
    return written, problems
