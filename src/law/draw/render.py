"""Mockups the board AI asks for, rendered to pictures on this Mac (ADR-0037 §3c).

A model draws poor wireframes out of boxes and lines, but writes good HTML. So for a screen it writes HTML, and LAW
renders it in headless Chromium (already installed for the agents' browser, law.browser) with scripts off and no
network: the page can only show what is in its own markup. The board receives just the PNG, as an `image` action, and
the owner sketches on top of it.

The look matches the lo-fi wireframes in LAW's proposals (owner, 2026-12-11): the screen sits in a device frame
(phone, tablet or browser window, from its width), compact greyscale type, a built-in icon set, simple charts, and
optional numbered notes beside the device. The model only writes plain, meaningful markup with the kit's classes.
"""

from __future__ import annotations

import asyncio
import base64
import html
import json
import os
import re
from typing import Any
from urllib.parse import quote

from law.diagram import icons as diagram_icons
from law.diagram.spec import EMOJI
from law.draw.actions import ARCH_PREFIX, Checked
from law.paths import LawPaths

SCALE = 2  # device pixels per CSS pixel: sharp on the iPad's Retina screen and when zoomed in
TIMEOUT_MS = 15_000
MARGIN = 24  # transparent space around the device
NOTES_W = 300  # the numbered notes column beside the device
GAP = 28  # between the device and the notes
BEZEL = {"phone": 12, "tablet": 16, "desktop": 2}
CHROME_H = 34  # a desktop browser window's title bar
FLOW_GAP = 260  # room between two screens of a flow for an arrow and its label
TAG = re.compile(r"<[^>]*>")
PIN = re.compile(r"<span[^>]*\bpin\b[^>]*>.*?</span>", re.IGNORECASE | re.DOTALL)
NUMBERED = re.compile(r"^\d+[.)]\s+")

# A small line-icon set (24x24, 2px strokes, drawn for LAW). Used as <i class="ic ic-home"></i>.
ICONS: dict[str, str] = {
    "home": "<path d='M3 11l9-8 9 8'/><path d='M5 10v10h14V10'/><path d='M10 20v-6h4v6'/>",
    "search": "<circle cx='11' cy='11' r='7'/><path d='M20 20l-4-4'/>",
    "bell": "<path d='M6 16V11a6 6 0 0 1 12 0v5l2 2H4z'/><path d='M10 21h4'/>",
    "user": "<circle cx='12' cy='8' r='4'/><path d='M4 21a8 8 0 0 1 16 0'/>",
    "settings": "<circle cx='12' cy='12' r='3'/><path d='M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M5 19l2-2"
                "M17 7l2-2'/>",
    "menu": "<path d='M4 6h16M4 12h16M4 18h16'/>",
    "more": "<circle cx='5' cy='12' r='1.5'/><circle cx='12' cy='12' r='1.5'/><circle cx='19' cy='12' r='1.5'/>",
    "back": "<path d='M15 5l-7 7 7 7'/>",
    "next": "<path d='M9 5l7 7-7 7'/>",
    "close": "<path d='M6 6l12 12M18 6L6 18'/>",
    "check": "<path d='M5 12l5 5 9-10'/>",
    "check-circle": "<circle cx='12' cy='12' r='9'/><path d='M8 12l3 3 5-6'/>",
    "x-circle": "<circle cx='12' cy='12' r='9'/><path d='M9 9l6 6M15 9l-6 6'/>",
    "alert": "<path d='M12 3l10 18H2z'/><path d='M12 10v5M12 18v.5'/>",
    "info": "<circle cx='12' cy='12' r='9'/><path d='M12 11v6M12 7.5v.5'/>",
    "plus": "<path d='M12 5v14M5 12h14'/>",
    "minus": "<path d='M5 12h14'/>",
    "qr": "<rect x='3' y='3' width='7' height='7' rx='1'/><rect x='14' y='3' width='7' height='7' rx='1'/>"
          "<rect x='3' y='14' width='7' height='7' rx='1'/><path d='M14 14h3v3M21 14v.5M14 21h3M20 18v3'/>",
    "scan": "<path d='M3 8V5a2 2 0 0 1 2-2h3M16 3h3a2 2 0 0 1 2 2v3M21 16v3a2 2 0 0 1-2 2h-3M8 21H5a2 2 0 0 1-2-2v-3'/>"
            "<path d='M7 12h10'/>",
    "send": "<path d='M4 12l16-8-6 16-3-7z'/><path d='M11 13l9-9'/>",
    "transfer": "<path d='M4 8h14l-3-3M20 16H6l3 3'/>",
    "wallet": "<rect x='3' y='6' width='18' height='14' rx='2'/><path d='M3 10h18M16 15h2'/><path d='M6 6l10-3 1 3'/>",
    "card": "<rect x='2' y='5' width='20' height='14' rx='2'/><path d='M2 10h20M6 15h4'/>",
    "bank": "<path d='M3 10l9-6 9 6M5 10v8M9 10v8M15 10v8M19 10v8M3 21h18'/>",
    "bill": "<path d='M6 3h12v18l-3-2-3 2-3-2-3 2z'/><path d='M9 8h6M9 12h6'/>",
    "receipt": "<path d='M6 3h12v18l-3-2-3 2-3-2-3 2z'/><path d='M9 8h6M9 12h4'/>",
    "phone": "<rect x='7' y='2' width='10' height='20' rx='2'/><path d='M11 18h2'/>",
    "mail": "<rect x='3' y='5' width='18' height='14' rx='2'/><path d='M3 7l9 6 9-6'/>",
    "lock": "<rect x='5' y='11' width='14' height='10' rx='2'/><path d='M8 11V8a4 4 0 0 1 8 0v3'/>",
    "eye": "<path d='M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12z'/><circle cx='12' cy='12' r='3'/>",
    "eye-off": "<path d='M3 3l18 18M10 6a9 9 0 0 1 2-.2c6 0 10 6.2 10 6.2a17 17 0 0 1-3 3.5M6.5 6.8C3.8 8.6 2 12 2 12"
               "s4 7 10 7a9 9 0 0 0 4.5-1.2'/>",
    "history": "<path d='M3 12a9 9 0 1 0 3-6.7L3 8'/><path d='M3 3v5h5M12 7v5l3 2'/>",
    "chart": "<path d='M4 20V10M10 20V4M16 20v-7M22 20H2'/>",
    "pie": "<path d='M12 3a9 9 0 1 0 9 9h-9z'/><path d='M15 3.5A9 9 0 0 1 20.5 9H15z'/>",
    "gift": "<rect x='3' y='9' width='18' height='12' rx='1'/><path d='M3 13h18M12 9v12M12 9S10 3 7 5s5 4 5 4 2-6 5-4"
            "-5 4-5 4'/>",
    "star": "<path d='M12 3l2.7 5.6 6.3.9-4.5 4.4 1 6.1-5.5-2.9-5.5 2.9 1-6.1L3 9.5l6.3-.9z'/>",
    "heart": "<path d='M12 20s-8-5-8-11a4.5 4.5 0 0 1 8-2.8A4.5 4.5 0 0 1 20 9c0 6-8 11-8 11z'/>",
    "cart": "<path d='M3 4h2l2.5 11h11L21 8H6.5'/><circle cx='9' cy='19' r='1.5'/><circle cx='17' cy='19' r='1.5'/>",
    "tag": "<path d='M3 12V4h8l10 10-8 8z'/><circle cx='7.5' cy='8.5' r='1.5'/>",
    "calendar": "<rect x='3' y='5' width='18' height='16' rx='2'/><path d='M3 10h18M8 3v4M16 3v4'/>",
    "clock": "<circle cx='12' cy='12' r='9'/><path d='M12 7v5l3 2'/>",
    "location": "<path d='M12 21s-7-6-7-11a7 7 0 0 1 14 0c0 5-7 11-7 11z'/><circle cx='12' cy='10' r='2.5'/>",
    "camera": "<path d='M4 7h3l2-3h6l2 3h3v13H4z'/><circle cx='12' cy='13' r='4'/>",
    "image": "<rect x='3' y='4' width='18' height='16' rx='2'/><circle cx='9' cy='10' r='2'/>"
             "<path d='M21 17l-5-5-9 8'/>",
    "upload": "<path d='M12 16V4M7 9l5-5 5 5M4 20h16'/>",
    "download": "<path d='M12 4v12M7 11l5 5 5-5M4 20h16'/>",
    "share": "<circle cx='6' cy='12' r='2.5'/><circle cx='18' cy='6' r='2.5'/><circle cx='18' cy='18' r='2.5'/>"
             "<path d='M8.2 11l7.6-3.8M8.2 13l7.6 3.8'/>",
    "edit": "<path d='M4 20h4L20 8l-4-4L4 16z'/><path d='M14 6l4 4'/>",
    "trash": "<path d='M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3'/>",
    "filter": "<path d='M3 5h18l-7 8v6l-4 2v-8z'/>",
    "globe": "<circle cx='12' cy='12' r='9'/><path d='M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18'/>",
    "wifi": "<path d='M2 9a15 15 0 0 1 20 0M5 12.5a10 10 0 0 1 14 0M8.5 16a5 5 0 0 1 7 0'/><circle cx='12' cy='19.5' "
            "r='.8'/>",
    "bolt": "<path d='M13 2L4 14h7l-1 8 9-12h-7z'/>",
    "car": "<path d='M5 16V11l2-5h10l2 5v5M3 16h18v3H3z'/><circle cx='7.5' cy='16' r='1.5'/><circle cx='16.5' "
           "cy='16' r='1.5'/>",
    "shield": "<path d='M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z'/><path d='M9 12l2 2 4-4'/>",
    "fingerprint": "<path d='M7 18a12 12 0 0 1-1-5 6 6 0 0 1 12 0M12 13v3a8 8 0 0 1-2 5M15 13a10 10 0 0 1-1 6"
                   "M9.5 8.5A4 4 0 0 1 16 11'/>",
    "face": "<path d='M4 8V5a1 1 0 0 1 1-1h3M16 4h3a1 1 0 0 1 1 1v3M20 16v3a1 1 0 0 1-1 1h-3M8 20H5a1 1 0 0 1-1-1v-3'/>"
            "<path d='M9 10v1M15 10v1M10 15a3 3 0 0 0 4 0'/>",
    "chat": "<path d='M4 5h16v11H9l-5 4z'/>",
    "help": "<circle cx='12' cy='12' r='9'/><path d='M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.6V14M12 17.5v.5'/>",
    "logout": "<path d='M15 4h4v16h-4M10 8l-4 4 4 4M6 12h10'/>",
    "copy": "<rect x='8' y='8' width='12' height='12' rx='2'/><path d='M16 8V4H4v12h4'/>",
    "circle": "<circle cx='12' cy='12' r='9'/>",
    "radio": "<circle cx='12' cy='12' r='9'/><circle cx='12' cy='12' r='4' fill='black'/>",
    "square": "<rect x='4' y='4' width='16' height='16' rx='3'/>",
    "check-square": "<rect x='4' y='4' width='16' height='16' rx='3'/><path d='M8 12l3 3 5-6'/>",
}


def _icon_url(body: str, filled: bool = False) -> str:
    paint = ("fill='black'" if filled else "fill='none' stroke='black' stroke-width='2' stroke-linecap='round' "
             "stroke-linejoin='round'")
    svg = f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' {paint}>{body}</svg>"
    return "data:image/svg+xml," + quote(svg, safe="")


# An icon name the kit does not have draws an empty circle, never a solid block (the mask would be missing).
ICON_CSS = (f'.ic{{--ic:url("{_icon_url(ICONS["circle"])}")}}'
            + "".join(f'.ic-{name}{{--ic:url("{_icon_url(body)}")}}' for name, body in ICONS.items()))

# A named product, company, app or card scheme shows its own logo (Simple Icons, CC0, read from disk like the
# architecture diagrams' logos), never an emoji (owner, 2026-12-15): <i class="ic logo-applepay"></i>.
LOGO = re.compile(r"\blogo-([a-z0-9][a-z0-9-]*)")


def logo_css(body: str) -> str:
    """CSS for each logo-<name> the markup uses; one Simple Icons does not have shows the picture placeholder."""
    rules = []
    for name in sorted(set(LOGO.findall(body))):
        hit = diagram_icons.brands().get(diagram_icons.fold(name))
        try:
            url = _icon_url(diagram_icons.icon(f"brand:{hit[0]}")[0], filled=True) if hit else None
        except ValueError:
            url = None
        rules.append(f'.logo-{name}{{--ic:url("{url or _icon_url(ICONS["image"])}")}}')
    return "".join(rules)


# An initials badge followed by a name: <div class="avatar">S</div><span>Samsung Pay</span>.
BADGE = re.compile(r"<(?P<tag>\w+)[^>]*\bclass=['\"][^'\"]*\bavatar\b[^'\"]*['\"][^>]*>\s*[\w.&]{1,3}\s*</(?P=tag)>"
                   r"(?P<gap>(?:\s*<[^>]+>)*\s*)(?P<name>[^<]{2,40})")


def logos_for_badges(body: str) -> str:
    """A letter badge beside a product with its own logo becomes that logo: models reach for initials (a person's
    avatar) where the kit has the brand's mark."""
    def swap(m: re.Match[str]) -> str:
        slug = diagram_icons.brand_for(m.group("name").strip(), proper_only=True)
        if not slug or not diagram_icons.has_logo(slug):
            return m.group(0)
        return f'<i class="ic l logo-{slug}"></i>{m.group("gap")}{m.group("name")}'

    return BADGE.sub(swap, body)


def plain(text: str) -> str:
    """The text without emoji: a mockup shows icons and logos from its kit, not emoji."""
    return EMOJI.sub("", text)

KIT_CSS = """
*{box-sizing:border-box;margin:0;padding:0}
html,body{background:transparent}
body{font:13px/1.4 -apple-system,BlinkMacSystemFont,"Helvetica Neue",Arial,sans-serif;color:#1f2328}
.stage{display:flex;align-items:flex-start;gap:28px;padding:24px}
.device{position:relative;flex:none;background:#fff;border:2px solid #2b2f36;overflow:hidden;
  box-shadow:0 10px 30px rgba(0,0,0,.12)}
.device.phone{border-radius:44px;padding:10px}
.device.tablet{border-radius:28px;padding:14px}
.device.desktop{border-radius:12px;padding:0;display:flex;flex-direction:column}
.view{position:relative;width:100%;height:100%;display:flex;flex-direction:column;overflow:hidden;background:#fff}
.device.desktop .view{height:auto;flex:1}
.device.phone .view{border-radius:34px}
.device.tablet .view{border-radius:16px}
.chrome{display:flex;align-items:center;gap:6px;height:34px;padding:0 12px;background:#eef0f3;flex:none;
  border-bottom:1px solid #d0d7de}.chrome i{width:10px;height:10px;border-radius:50%;background:#c4c9d0}
.chrome span{flex:1;margin:0 40px;height:20px;border-radius:6px;background:#fff}
.notch{position:absolute;top:18px;left:50%;transform:translateX(-50%);width:96px;height:26px;border-radius:14px;
  background:#2b2f36;z-index:2}
.status{display:flex;justify-content:space-between;align-items:center;height:44px;padding:4px 26px 0;font-size:12px;
  font-weight:600;flex:none}
.bar{display:flex;align-items:center;gap:10px;min-height:48px;padding:6px 16px;font-size:16px;font-weight:650;flex:none}
.bar.line{border-bottom:1px solid #e3e6ea}
.screen{flex:1;display:flex;flex-direction:column;gap:12px;padding:8px 16px 16px;overflow:hidden}
.foot{flex:none;padding:12px 16px 26px;display:flex;flex-direction:column;gap:8px}
h1,.h1{font-size:22px;line-height:1.2;font-weight:700} h2,.h2{font-size:17px;font-weight:650}
h3,.h3{font-size:14px;font-weight:650} .muted{color:#6e7781} .small{font-size:11px} .tiny{font-size:10px}
.big{font-size:30px;font-weight:700;letter-spacing:-.5px} .bold{font-weight:650}
.center{text-align:center;align-items:center;justify-content:center} .right{text-align:right}
.row{display:flex;gap:10px;align-items:center} .col{display:flex;flex-direction:column;gap:6px}
.spread{display:flex;justify-content:space-between;align-items:center;gap:10px} .grow{flex:1;min-width:0}
.wrap{flex-wrap:wrap} .gap-s{gap:4px} .gap-l{gap:18px} .push{margin-top:auto}
.grid{display:grid;grid-template-columns:repeat(var(--cols,4),1fr);gap:10px}
.card{border:1px solid #d8dde3;border-radius:14px;padding:12px;background:#fff}
.card.fill{background:#f2f4f7;border-color:transparent}
.card.dark{background:#2b2f36;color:#fff;border-color:#2b2f36}.card.dark .muted{color:#c9ced6}
.banner{display:flex;gap:8px;align-items:center;padding:10px 12px;border-radius:10px;background:#eceef1;font-size:12px}
.btn{display:inline-flex;justify-content:center;align-items:center;gap:6px;min-height:42px;padding:0 16px;
  border:1.5px solid #2b2f36;border-radius:12px;background:#fff;font:inherit;font-size:14px;font-weight:600;
  color:#1f2328}
.btn.primary{background:#2b2f36;color:#fff} .btn.block{width:100%}
.btn.small{min-height:30px;padding:0 10px;font-size:12px;border-radius:8px}
.btn.ghost{border-color:transparent;background:#f2f4f7}
.btn.link{border:0;min-height:0;padding:0;background:none;text-decoration:underline;font-weight:500}
input,.input,select,textarea{display:flex;align-items:center;width:100%;min-height:42px;padding:9px 12px;
  border:1.5px solid #a6adb6;border-radius:12px;font:inherit;font-size:14px;color:#1f2328;background:#fff}
.input.big{min-height:64px;font-size:28px;font-weight:700;justify-content:center}
label{display:block;font-size:12px;font-weight:600;margin-bottom:4px;color:#3d434b}
.field{display:flex;flex-direction:column}
.img{background:linear-gradient(to top right,transparent calc(50% - 1px),#b8bfc8,transparent calc(50% + 1px)),
  linear-gradient(to bottom right,transparent calc(50% - 1px),#b8bfc8,transparent calc(50% + 1px)),#eceef1;
  border-radius:10px;min-height:80px}
.avatar{display:grid;place-items:center;width:38px;height:38px;border-radius:50%;background:#d8dde3;flex:none;
  font-size:12px;font-weight:700;color:#3d434b}
.avatar.s{width:28px;height:28px;font-size:10px} .avatar.l{width:64px;height:64px;font-size:20px}
.ic{display:inline-block;flex:none;width:20px;height:20px;background:currentColor;
  -webkit-mask:var(--ic) center/contain no-repeat;mask:var(--ic) center/contain no-repeat;vertical-align:middle}
.ic.s{width:16px;height:16px} .ic.l{width:28px;height:28px} .ic.xl{width:56px;height:56px}
.tile{display:flex;flex-direction:column;align-items:center;gap:6px;font-size:11px;text-align:center}
.tile>.ic{width:44px;height:44px;border-radius:14px;background:#2b2f36;-webkit-mask:none;mask:none;position:relative}
.tile>.ic::after{content:"";position:absolute;inset:0;margin:auto;width:22px;height:22px;background:#fff;
  -webkit-mask:var(--ic) center/contain no-repeat;mask:var(--ic) center/contain no-repeat}
.tile.soft>.ic{background:#eceef1}.tile.soft>.ic::after{background:#2b2f36}
.chip{display:inline-flex;align-items:center;gap:4px;padding:4px 10px;border:1px solid #c4c9d0;border-radius:999px;
  font-size:12px} .chip.on{background:#2b2f36;color:#fff;border-color:#2b2f36}
.badge{display:inline-grid;place-items:center;min-width:18px;height:18px;padding:0 5px;border-radius:9px;
  background:#2b2f36;color:#fff;font-size:10px;font-weight:700}
.list{display:flex;flex-direction:column} .list>*{display:flex;gap:12px;align-items:center;padding:11px 0;
  border-bottom:1px solid #eceef1} .list>*:last-child{border-bottom:0}
.divider{height:1px;background:#e3e6ea;flex:none}
.toggle{width:40px;height:24px;border-radius:12px;background:#c4c9d0;position:relative;flex:none}
.toggle::after{content:"";position:absolute;top:3px;left:3px;width:18px;height:18px;border-radius:50%;background:#fff}
.toggle.on{background:#2b2f36}.toggle.on::after{left:19px}
.progress{height:8px;border-radius:4px;background:#e3e6ea;overflow:hidden}
.progress>i{display:block;height:100%;background:#2b2f36;border-radius:4px}
.bars{display:flex;align-items:flex-end;gap:8px;height:90px;padding-top:6px;border-bottom:1px solid #d0d7de}
.bars>i{flex:1;background:#8c959f;border-radius:4px 4px 0 0} .bars>i.on{background:#2b2f36}
.dots{display:flex;gap:5px;justify-content:center}.dots>i{width:6px;height:6px;border-radius:50%;background:#c4c9d0}
.dots>i.on{background:#2b2f36;width:16px;border-radius:3px}
.keypad{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.keypad>*{display:grid;place-items:center;height:48px;border-radius:12px;background:#f2f4f7;font-size:20px;
  font-weight:600}
.qrbox{width:200px;height:200px;margin:0 auto;border:3px solid #2b2f36;border-radius:18px;
  background:repeating-conic-gradient(#2b2f36 0 25%,#fff 0 50%) 0 0/20px 20px}
.qrbox.scan{background:transparent;border-style:dashed}
.sheet{border-radius:18px 18px 0 0;box-shadow:0 -6px 20px rgba(0,0,0,.12);padding:16px;background:#fff}
.tabbar{display:flex;justify-content:space-around;padding:8px 0 24px;border-top:1px solid #e3e6ea;font-size:10px;
  margin-top:auto;flex:none;background:#fff}
.tabbar>*{display:flex;flex-direction:column;align-items:center;gap:3px;color:#8c959f}
.tabbar>.on{color:#1f2328;font-weight:700}
.pin{display:inline-grid;place-items:center;width:20px;height:20px;border-radius:50%;background:#2b2f36;color:#fff;
  font-size:11px;font-weight:700;flex:none;box-shadow:0 0 0 2px #fff}
.notes{list-style:none;flex:none;display:flex;flex-direction:column;gap:14px;padding-top:70px;font-size:13px;
  color:#30363d;counter-reset:n}
.notes li{display:flex;gap:10px;align-items:flex-start;counter-increment:n}
.notes li::before{content:counter(n);display:grid;place-items:center;width:22px;height:22px;border-radius:50%;
  background:#2b2f36;color:#fff;font-size:11px;font-weight:700;flex:none}
"""


def clean_notes(notes: list[Any]) -> list[str]:
    """Notes as plain text: models sometimes copy the pin's markup or the number into them; LAW draws the number."""
    out = []
    for note in notes:
        text = NUMBERED.sub("", " ".join(TAG.sub(" ", PIN.sub(" ", str(note))).split()))
        if text:
            out.append(text)
    return out


def device_of(w: float) -> str:
    """The frame for a screen this wide: a phone, a tablet or a browser window."""
    return "phone" if w < 600 else "tablet" if w < 1000 else "desktop"


def frame_size(w: float, h: float, notes: bool) -> tuple[int, int]:
    """The picture's size in CSS pixels: the screen, its device's bezel, the margin and the notes column."""
    kind = device_of(w)
    bezel = BEZEL[kind]
    top = CHROME_H if kind == "desktop" else 0
    return (round(w + 2 * bezel + 2 * MARGIN + (NOTES_W + GAP if notes else 0)),
            round(h + 2 * bezel + top + 2 * MARGIN))


def page_html(body: str, w: float = 390, h: float = 844, notes: list[str] | tuple[str, ...] = ()) -> str:
    """The model's markup inside a device frame, in a page that loads nothing from anywhere (strict CSP)."""
    body, notes = logos_for_badges(plain(body)), [plain(n) for n in notes]
    kind = device_of(w)
    bezel = BEZEL[kind]
    top = CHROME_H if kind == "desktop" else 0
    extra = ("<div class='chrome'><i></i><i></i><i></i><span></span></div>" if kind == "desktop"
             else "<div class='notch'></div>" if kind == "phone" else "")
    listed = (f"<ol class='notes' style='width:{NOTES_W}px'>"
              + "".join(f"<li><span>{html.escape(n)}</span></li>" for n in notes) + "</ol>" if notes else "")
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'; "
            "img-src data:; font-src data:\">"
            f"<style>{KIT_CSS}{ICON_CSS}{logo_css(body)}</style></head><body>"
            f"<div class='stage' style='padding:{MARGIN}px;gap:{GAP}px'>"
            f"<div class='device {kind}' style='width:{w + 2 * bezel}px;height:{h + 2 * bezel + top}px'>{extra}"
            f"<div class='view'>{body}</div></div>{listed}</div></body></html>")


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
                notes = clean_notes(action.get("notes") or [])
                w, h = frame_size(action["w"], action["h"], bool(notes))
                context = await browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=SCALE,
                                                    java_script_enabled=False, offline=True)
                try:
                    page = await context.new_page()
                    await page.route("**/*", lambda route: route.abort())  # nothing leaves the page
                    await page.set_content(page_html(action["html"], action["w"], action["h"], notes),
                                           wait_until="load", timeout=TIMEOUT_MS)
                    png = await page.screenshot(type="png", omit_background=True, timeout=TIMEOUT_MS)
                except PlaywrightError as exc:
                    rejected.append({"action": {**action, "html": "…"},
                                     "reason": f"the mockup could not be drawn: {str(exc).splitlines()[0]}"})
                    continue
                finally:
                    await context.close()
                image = {k: v for k, v in action.items() if k not in ("html", "notes")}
                image.update(op="image", w=w, h=h, src="data:image/png;base64," + base64.b64encode(png).decode())
                out.append(image)
        finally:
            await browser.close()
    return out, rejected


def space_out(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Screens of one turn that share a row are spread so none covers the next and an arrow fits between them.

    The model places screens by the screen's size, but the picture is wider (frame, notes); LAW knows the real width.
    A screen keeps its order and row; only screens outside a frame are moved (in a frame, x is the owner's layout).
    """
    placed: list[dict[str, Any]] = []
    out: list[dict[str, Any]] = []
    for action in actions:
        if action.get("op") != "image" or action.get("in") or str(action.get("name", "")).startswith(ARCH_PREFIX):
            out.append(action)  # a diagram is placed whole (actions.in_place, clear_of), not spaced like a screen
            continue
        moved = dict(action)
        for other in sorted(placed, key=lambda o: o["x"]):
            same_row = abs(other["y"] - moved["y"]) < min(other["h"], moved["h"]) / 2
            if same_row and other["x"] <= moved["x"] < other["x"] + other["w"] + FLOW_GAP:
                moved["x"] = other["x"] + other["w"] + FLOW_GAP
        placed.append(moved)
        out.append(moved)
    return out


async def render_architectures(actions: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Each checked `architecture` action becomes an `image` of the diagram drawn by law.diagram, named with its spec
    so a later turn can read it back; one that cannot be drawn is returned as rejected."""
    from law import diagram

    out: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for action in actions:
        if action.get("op") != "architecture":
            out.append(action)
            continue
        try:
            spec = diagram.parse(action["spec"])
            drawn = await asyncio.to_thread(diagram.render, spec)
            png, _ = await diagram.to_png(drawn.svg)
        except (ValueError, RuntimeError, OSError) as exc:
            rejected.append({"action": action, "reason": f"the diagram could not be drawn: {exc}"})
            continue
        name = ARCH_PREFIX + json.dumps(spec.model_dump(by_alias=True, exclude_defaults=True), separators=(",", ":"))
        image: dict[str, Any] = {"op": "image", "ref": action["ref"], "x": action.get("x"), "y": action.get("y"),
                                 "w": round(drawn.width), "h": round(drawn.height), "name": name,
                                 "src": "data:image/png;base64," + base64.b64encode(png).decode()}
        if action.get("replace"):
            image["replace"] = action["replace"]
        out.append(image)
    return out, rejected


async def with_pictures(checked: Checked) -> Checked:
    """A checked turn with its mockups and architecture diagrams rendered, and its screens spaced."""
    actions, rejected = await render_mockups(checked.actions)
    actions, more = await render_architectures(actions)
    rejected = [*rejected, *more]
    actions = space_out(actions)
    return checked.model_copy(update={"actions": actions, "rejected": [*checked.rejected, *rejected]})
