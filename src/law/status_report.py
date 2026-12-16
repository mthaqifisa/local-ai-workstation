"""Tony's /status as a picture: the Mac's meters and the agents at work, drawn as one dashboard PNG.

The page is plain HTML and CSS (no scripts, no network), rendered in LAW's headless Chromium like the board's
mockups. The top is a row of tall meters, one per resource, so the whole machine reads at a glance on a phone;
below it each running agent gets a block with its step in the pipeline, its ticket and how long it has run.
Colour carries meaning only: teal is calm, amber busy, coral hot (for the battery, the other way round).
"""

from __future__ import annotations

import html
import os
import re
import time
from pathlib import Path
from typing import Any

from law.paths import LawPaths

WIDTH = 1000  # CSS pixels; rendered at SCALE for a sharp photo on a phone
SCALE = 1.6
TIMEOUT_MS = 15_000
CALM, BUSY, HOT = "#4fd1c5", "#f5b942", "#ff6b5e"
LIVE = {"working", "thinking", "stalled", "stuck", "queued", "held"}
HEALTH = {"working": ("Working", CALM), "thinking": ("Thinking", "#7aa7ff"), "queued": ("Queued", "#7aa7ff"),
          "stalled": ("Stalled", BUSY), "stuck": ("Stuck", HOT), "held": ("On hold", "#9aa3b2")}


def level(percent: float, inverse: bool = False) -> str:
    """The colour for a reading: calm under 60%, busy under 85%, hot above (inverse for a battery's charge)."""
    p = 100 - percent if inverse else percent
    return CALM if p < 60 else BUSY if p < 85 else HOT


def span(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 3600:
        return f"{max(1, s // 60)} min"
    if s < 86400:
        return f"{s // 3600} h" + (f" {s % 3600 // 60} min" if s % 3600 // 60 else "")
    return f"{s // 86400} d {s % 86400 // 3600} h"


def _num(x: float) -> str:
    return f"{x:,.1f}".rstrip("0").rstrip(".") if isinstance(x, float) else f"{x:,}"


def ticket(item: str, limit: int = 160) -> str:
    """A plan item without its acceptance criteria, cut at a word."""
    text = re.split(r"\s*\((?:acceptance|accept)\b|;\s*acceptance\b", item, maxsplit=1, flags=re.IGNORECASE)[0]
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def meters(m: dict[str, Any]) -> list[dict[str, Any]]:
    """One meter per reading the Mac offers: name, percent, value of total, and its colour."""
    out: list[dict[str, Any]] = []
    c = m.get("cpu") or {}
    if c:
        out.append({"name": "CPU", "pct": c["percent"], "value": f"{_num(c['busy_cores'])} / {c['cores']}",
                    "unit": "cores"})
    g = m.get("gpu") or {}
    if g:
        out.append({"name": "GPU", "pct": g["percent"],
                    "value": f"{_num(g['busy_cores'])} / {g['cores']}" if g.get("cores") else "", "unit": "cores"})
    r = m.get("memory") or {}
    if r:
        out.append({"name": "Memory", "pct": r["percent"],
                    "value": f"{_num(r['used_gb'])} / {_num(r['total_gb'])}", "unit": "GB"})
    chip = (m.get("temperature") or {}).get("chip")
    if chip:
        out.append({"name": "Chip heat", "pct": chip["percent"],
                    "value": f"{chip['max_c']} / {chip['limit_c']}", "unit": "°C"})
    fans = m.get("fans") or []
    for i, f in enumerate(fans, start=1):
        out.append({"name": f"Fan {i}" if len(fans) > 1 else "Fan", "pct": f["percent"],
                    "value": f"{f['rpm']:,} / {f['max_rpm']:,}", "unit": "rpm"})
    for d in m.get("storage") or []:
        out.append({"name": "Disk" if d["name"] == "Mac" else d["name"], "pct": d["percent"],
                    "value": f"{d['used_gb']:,} / {d['total_gb']:,}", "unit": "GB"})
    b = m.get("battery")
    if b:
        value = f"{b['mah']:,} / {b['full_mah']:,}" if b.get("mah") else ""
        out.append({"name": "Battery", "pct": b["percent"], "value": value, "unit": "mAh" if value else "",
                    "inverse": True})
    for x in out:
        x["color"] = level(x["pct"], bool(x.get("inverse")))
    return out


def notes(m: dict[str, Any]) -> list[str]:
    """The readings that are not a share of something: swap, other temperatures, battery health, free disk."""
    out = []
    r = m.get("memory") or {}
    if r.get("swap_total_gb"):
        out.append(f"Swap {_num(r['swap_used_gb'])} / {_num(r['swap_total_gb'])} GB")
    t = m.get("temperature") or {}
    if t.get("chip"):
        out.append(f"Chip average {t['chip']['avg_c']} °C")
    if t.get("ssd"):
        out.append(f"SSD {t['ssd']['c']} °C")
    b = m.get("battery") or {}
    if b:
        out.append(f"Power: {b['state']}" + (f", {b['remaining']} left" if b.get("remaining") else ""))
        if b.get("health_percent"):
            out.append(f"Battery health {b['health_percent']:.0f}%, {b.get('cycles', '?')} cycles")
    for d in m.get("storage") or []:
        out.append(f"{'Disk' if d['name'] == 'Mac' else d['name']} {d['free_gb']:,} GB free")
    return out


def _meter(x: dict[str, Any]) -> str:
    pct = max(0.0, min(100.0, float(x["pct"])))
    return (f"<div class='meter'><div class='tube'><div class='fill' style='height:{pct:.1f}%;background:"
            f"{x['color']}'></div></div><div class='pct' style='color:{x['color']}'>{pct:.0f}<small>%</small></div>"
            f"<div class='name'>{html.escape(x['name'])}</div><div class='val'>{html.escape(x['value'])}</div>"
            f"<div class='unit'>{html.escape(x.get('unit', ''))}</div></div>")


def _segments(index: int, total: int) -> str:
    cells = []
    for i in range(1, total + 1):
        state = "done" if i < index else "now" if i == index else ""
        cells.append(f"<i class='{state}'></i>")
    return f"<div class='segs' style='--n:{total}'>{''.join(cells)}</div>"


def _agent(j: dict[str, Any], now: float) -> str:
    word, color = HEALTH.get(j["health"], (j["health"].title(), BUSY))
    s = j.get("stage") or {}
    plan = j.get("plan") or {}
    last = j.get("last_action")
    project = Path(j["project"]).name if j.get("project") else None
    rows = []
    if s:
        rows.append(f"<div class='row'><span class='k'>Agent</span><span class='v'><b>"
                    f"{html.escape(str(s.get('role') or s['kind']))}</b>, step {s['index']} of {s['total']}"
                    f"</span></div>{_segments(int(s['index']), int(s['total']))}")
    if plan.get("next"):
        done, total = int(plan.get("done", 0)), int(plan.get("total", 0))
        bar = (f"<div class='bar'><i style='width:{100 * done / total:.1f}%'></i></div>"
               f"<div class='small'>{done} of {total} tickets done</div>" if total else "")
        rows.append(f"<div class='row'><span class='k'>Ticket</span><span class='v'>"
                    f"{html.escape(ticket(str(plan['next'])))}</span></div>{bar}")
    if last:
        rows.append(f"<div class='row'><span class='k'>Doing</span><span class='v'><code>"
                    f"{html.escape(str(last['message'])[:140])}</code><span class='ago'>"
                    f"{span(now - float(last['t']))} ago</span></span></div>")
    started = s.get("started")
    times = ([f"<div><b>{span(now - float(started))}</b><span>on this step</span></div>"] if started else []) + \
        [f"<div><b>{span(now - float(j['created']))}</b><span>since the job began</span></div>"]
    where = f"<span class='proj'>{html.escape(project)}</span>" if project and project != j["title"] else ""
    return (f"<section class='agent'><header><span class='dot' style='background:{color}'></span>"
            f"<span class='health' style='color:{color}'>{word}</span><h2>{html.escape(j['title'][:60])}</h2>"
            f"{where}<span class='id'>{html.escape(j['id'])}</span></header>{''.join(rows)}"
            f"<div class='times'>{''.join(times)}</div></section>")


CSS = """
*{box-sizing:border-box;margin:0;padding:0}
body{width:WIDTHpx;background:#151a21;color:#e8edf2;font:16px/1.45 -apple-system,BlinkMacSystemFont,"Helvetica Neue",
  Arial,sans-serif;font-variant-numeric:tabular-nums;padding:36px 40px 40px}
.top{display:flex;align-items:baseline;justify-content:space-between;margin-bottom:28px}
.top h1{font-size:30px;font-weight:700;letter-spacing:-.01em}
.top .when{color:#8a96a3;font-size:17px;text-align:right}
.top .model{display:block;color:#c3ccd6;font-size:15px;margin-top:2px}
.panel{background:#1c232c;border-radius:22px;padding:28px 18px 22px}
.meters{display:grid;grid-template-columns:repeat(var(--n),1fr);gap:6px}
.meter{display:flex;flex-direction:column;align-items:center;text-align:center;min-width:0}
.tube{position:relative;width:46px;height:230px;border-radius:23px;background:#262f3a;overflow:hidden;
  box-shadow:inset 0 0 0 1px #2f3a47}
.fill{position:absolute;left:0;right:0;bottom:0;border-radius:0 0 23px 23px}
.pct{font-size:30px;font-weight:700;margin-top:12px;line-height:1}
.pct small{font-size:16px;font-weight:600;margin-left:1px}
.name{font-size:16px;font-weight:600;margin-top:6px}
.val{font-size:14px;color:#b4bfcb;margin-top:3px;white-space:nowrap}
.unit{font-size:13px;color:#8a96a3}
.notes{display:flex;flex-wrap:wrap;gap:8px 10px;margin-top:22px;padding:0 10px}
.notes span{background:#232b35;border-radius:9px;padding:5px 11px;font-size:14px;color:#b4bfcb}
.agents{margin-top:34px}
.agents>h3{font-size:22px;font-weight:700;margin-bottom:14px}
.agents>h3 span{color:#8a96a3;font-weight:500;margin-left:8px;font-size:18px}
.agent{background:#1c232c;border-radius:22px;padding:24px 26px;margin-bottom:16px}
.agent header{display:flex;align-items:center;gap:10px;margin-bottom:16px;flex-wrap:wrap}
.dot{width:12px;height:12px;border-radius:50%}
.health{font-weight:700;font-size:16px}
.agent h2{font-size:24px;font-weight:700;margin-left:6px}
.proj{color:#8a96a3;font-size:16px}
.id{margin-left:auto;color:#5f6b78;font-size:14px}
.row{display:grid;grid-template-columns:78px 1fr;gap:14px;margin-top:12px;align-items:baseline}
.k{color:#8a96a3;font-size:15px}
.v{font-size:17px}
.v b{font-weight:700}
.segs{display:grid;grid-template-columns:repeat(var(--n),1fr);gap:3px;margin:8px 0 0 92px}
.segs i{height:9px;border-radius:3px;background:#2a333e}
.segs i.done{background:#3d7f7a}.segs i.now{background:#4fd1c5}
.bar{height:9px;border-radius:5px;background:#2a333e;margin:8px 0 0 92px;overflow:hidden}
.bar i{display:block;height:100%;background:#7aa7ff;border-radius:5px}
.small{margin:5px 0 0 92px;font-size:13px;color:#8a96a3}
code{font:14px/1.5 "SF Mono",Menlo,monospace;color:#c3ccd6;word-break:break-word}
.ago{display:block;font-size:13px;color:#8a96a3;margin-top:2px}
.times{display:flex;gap:34px;margin-top:20px;padding-top:16px;border-top:1px solid #2a333e}
.times b{display:block;font-size:24px;font-weight:700}
.times span{font-size:14px;color:#8a96a3}
.empty{background:#1c232c;border-radius:22px;padding:26px;color:#b4bfcb;font-size:18px}
"""


def page(machine: dict[str, Any], agents: dict[str, Any], now: float | None = None) -> str:
    """The dashboard as one self-contained HTML page."""
    now = now or time.time()
    ms = meters(machine)
    model = agents.get("model") or {}
    last = model.get("last") or {}
    if model.get("active"):
        state = "The model is generating" + (f" at {last['tok_s']:.0f} tokens a second" if last else "")
    elif model.get("active") is False:
        state = "The model is idle"
    else:
        state = ""
    live = [j for j in agents.get("jobs", []) if j.get("health") in LIVE]
    blocks = "".join(_agent(j, now) for j in live) or \
        "<div class='empty'>No agent is running, so the Mac is free for new work.</div>"
    chip = html.escape(str(machine.get("chip") or "Mac"))
    when = time.strftime("%-d %b, %H:%M", time.localtime(now))
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'\">"
            f"<style>{CSS.replace('WIDTH', str(WIDTH))}</style></head><body>"
            f"<div class='top'><h1>{chip}</h1><div class='when'>{when}"
            f"<span class='model'>{html.escape(state)}</span></div></div>"
            f"<div class='panel'><div class='meters' style='--n:{max(1, len(ms))}'>"
            f"{''.join(_meter(x) for x in ms)}</div>"
            f"<div class='notes'>{''.join(f'<span>{html.escape(n)}</span>' for n in notes(machine))}</div></div>"
            f"<div class='agents'><h3>Agents<span>{len(live)} running</span></h3>{blocks}</div>"
            "</body></html>")


async def render(machine: dict[str, Any], agents: dict[str, Any], now: float | None = None) -> bytes:
    """The dashboard as a PNG. Raises RuntimeError when the headless browser cannot draw it."""
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(LawPaths.from_env().cache / "playwright"))
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import async_playwright

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                context = await browser.new_context(viewport={"width": WIDTH, "height": 800},
                                                    device_scale_factor=SCALE, java_script_enabled=False,
                                                    offline=True)
                pg = await context.new_page()
                await pg.route("**/*", lambda route: route.abort())
                await pg.set_content(page(machine, agents, now), wait_until="load", timeout=TIMEOUT_MS)
                return await pg.screenshot(type="png", full_page=True, timeout=TIMEOUT_MS)
            finally:
                await browser.close()
    except PlaywrightError as exc:
        raise RuntimeError(f"the status picture could not be drawn: {str(exc).splitlines()[0]}") from exc
