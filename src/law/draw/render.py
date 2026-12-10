"""Mockups the board AI asks for, rendered to pictures on this Mac (ADR-0037 §3c).

A model draws poor wireframes out of boxes and lines, but writes good HTML. So for a screen it writes HTML, and LAW
renders it in headless Chromium (already installed for the agents' browser, law.browser) with scripts off and no
network: the page can only show what is in its own markup. The board receives just the PNG, as an `image` action, and
the owner sketches on top of it.

A small wireframe kit (KIT_CSS) is always loaded, so the model writes plain, meaningful markup (`<button class="btn
primary">`) and every mockup shares one clean, greyscale style.
"""

from __future__ import annotations

import base64
import os
from typing import Any

from law.draw.actions import Checked
from law.paths import LawPaths

SCALE = 2  # device pixels per CSS pixel: sharp on the iPad's Retina screen and when zoomed in
TIMEOUT_MS = 15_000

KIT_CSS = """
*{box-sizing:border-box;margin:0;padding:0}
html,body{width:100%;height:100%}
body{font:15px/1.4 -apple-system,BlinkMacSystemFont,"Helvetica Neue",Arial,sans-serif;color:#1f2328;background:#fff;
  display:flex;flex-direction:column;overflow:hidden}
.screen{flex:1;display:flex;flex-direction:column;gap:12px;padding:16px;overflow:hidden}
.bar{display:flex;align-items:center;gap:12px;padding:12px 16px;border-bottom:1px solid #d0d7de;font-weight:600}
.status{display:flex;justify-content:space-between;padding:8px 20px 4px;font-size:13px;font-weight:600}
h1,.h1{font-size:24px;font-weight:700} h2,.h2{font-size:18px;font-weight:650} h3,.h3{font-size:15px;font-weight:650}
.muted{color:#6e7781;font-size:13px} .small{font-size:12px} .center{text-align:center;align-items:center}
.row{display:flex;gap:12px;align-items:center} .col{display:flex;flex-direction:column;gap:8px}
.spread{display:flex;justify-content:space-between;align-items:center} .grow{flex:1}
.grid{display:grid;grid-template-columns:repeat(var(--cols,4),1fr);gap:12px}
.card{border:1px solid #d0d7de;border-radius:12px;padding:14px;background:#fff}
.btn{display:inline-flex;justify-content:center;align-items:center;gap:6px;min-height:44px;padding:0 16px;
  border:1.5px solid #1f2328;border-radius:10px;background:#fff;font:inherit;font-weight:600;color:#1f2328}
.btn.primary{background:#1f2328;color:#fff} .btn.block{width:100%} .btn.link{border:0;min-height:0;padding:0;
  text-decoration:underline}
input,.input,select,textarea{display:block;width:100%;min-height:44px;padding:10px 12px;border:1.5px solid #8c959f;
  border-radius:10px;font:inherit;color:#1f2328;background:#fff}
label{display:block;font-size:13px;font-weight:600;margin-bottom:4px}
.img{background:linear-gradient(to top right,transparent calc(50% - 1px),#afb8c1,transparent calc(50% + 1px)),
  linear-gradient(to bottom right,transparent calc(50% - 1px),#afb8c1,transparent calc(50% + 1px)),#eaeef2;
  border:1px solid #afb8c1;border-radius:8px;min-height:80px}
.avatar{width:40px;height:40px;border-radius:50%;background:#d0d7de;flex:none}
.icon{width:24px;height:24px;border:1.5px solid #57606a;border-radius:6px;flex:none}
.chip{display:inline-flex;padding:4px 10px;border:1px solid #afb8c1;border-radius:999px;font-size:13px}
.list{display:flex;flex-direction:column} .list>*{display:flex;gap:12px;align-items:center;padding:12px 0;
  border-bottom:1px solid #eaeef2}
.divider{height:1px;background:#d0d7de}
.tabbar{display:flex;justify-content:space-around;padding:8px 0 22px;border-top:1px solid #d0d7de;font-size:11px;
  margin-top:auto} .tabbar>*{display:flex;flex-direction:column;align-items:center;gap:4px;color:#57606a}
.tabbar>.on{color:#1f2328;font-weight:700}
.big{font-size:32px;font-weight:700}
"""


def page_html(body: str) -> str:
    """The model's markup inside a page that loads nothing from anywhere (strict CSP) and carries the kit."""
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'; "
            "img-src data:; font-src data:\">"
            f"<style>{KIT_CSS}</style></head><body>{body}</body></html>")


async def render_mockups(actions: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Each checked `mockup` action becomes an `image` action holding its PNG (a data URL); one that cannot be
    rendered is returned as rejected. Other actions pass through unchanged, in order."""
    if not any(a.get("op") == "mockup" for a in actions):
        return actions, []
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(LawPaths.from_env().cache / "playwright"))
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import async_playwright

    out: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(headless=True)
        except PlaywrightError as exc:  # no browser installed: the rest of the turn still counts
            reason = f"mockups need LAW's headless browser (`law install`): {str(exc).splitlines()[0]}"
            return ([a for a in actions if a.get("op") != "mockup"],
                    [{"action": {**a, "html": "…"}, "reason": reason} for a in actions if a.get("op") == "mockup"])
        try:
            for action in actions:
                if action.get("op") != "mockup":
                    out.append(action)
                    continue
                w, h = round(action["w"]), round(action["h"])
                context = await browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=SCALE,
                                                    java_script_enabled=False, offline=True)
                try:
                    page = await context.new_page()
                    await page.route("**/*", lambda route: route.abort())  # nothing leaves the page
                    await page.set_content(page_html(action["html"]), wait_until="load", timeout=TIMEOUT_MS)
                    png = await page.screenshot(type="png", timeout=TIMEOUT_MS)
                except PlaywrightError as exc:
                    rejected.append({"action": {**action, "html": "…"},
                                     "reason": f"the mockup could not be drawn: {str(exc).splitlines()[0]}"})
                    continue
                finally:
                    await context.close()
                image = {k: v for k, v in action.items() if k != "html"}
                image.update(op="image", w=w, h=h, src="data:image/png;base64," + base64.b64encode(png).decode())
                out.append(image)
        finally:
            await browser.close()
    return out, rejected


async def with_pictures(checked: Checked) -> Checked:
    """A checked turn with its mockups rendered."""
    actions, rejected = await render_mockups(checked.actions)
    return checked.model_copy(update={"actions": actions, "rejected": [*checked.rejected, *rejected]})
