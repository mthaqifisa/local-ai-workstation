"""Mockups rendered by LAW's own headless Chromium (law.draw.render). Run with `pytest -m integration`."""

from __future__ import annotations

import base64

import pytest

from law.draw import render

pytestmark = pytest.mark.integration
pytest.importorskip("playwright.async_api")


async def test_a_mockup_becomes_a_sharp_png_and_nothing_else_reaches_the_board() -> None:
    html = ('<div class="status"><span>9:41</span></div><div class="screen"><h1>Welcome back</h1>'
            '<input placeholder="Email"><button class="btn primary block">Log in</button>'
            '<img src="https://example.com/tracker.png"><script>document.body.innerHTML = "hacked"</script></div>')
    acts = [{"op": "create", "ref": "a", "kind": "box", "x": 0, "y": 0},
            {"op": "mockup", "ref": "login", "x": 10, "y": 20, "w": 390, "h": 844, "html": html, "name": "Login"}]
    out, rejected = await render.render_mockups(acts)
    assert rejected == [] and out[0] == acts[0]
    image = out[1]
    assert image["op"] == "image" and "html" not in image and image["name"] == "Login" and image["x"] == 10
    png = base64.b64decode(image["src"].removeprefix("data:image/png;base64,"))
    assert png.startswith(b"\x89PNG")
    width, height = int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")
    framed = render.frame_size(390, 844, notes=False)  # the phone's bezel and a margin around the screen
    assert (width, height) == (framed[0] * render.SCALE, framed[1] * render.SCALE) and image["w"] == framed[0]


async def test_notes_widen_the_picture_and_every_icon_is_a_valid_svg() -> None:
    import xml.etree.ElementTree as ET
    from urllib.parse import unquote

    for body in render.ICONS.values():
        ET.fromstring(unquote(render._icon_url(body).removeprefix("data:image/svg+xml,")))
    act = {"op": "mockup", "ref": "a", "x": 0, "y": 0, "w": 1280, "h": 800, "html": "<h1>Admin</h1>",
           "notes": ["one"]}
    out, rejected = await render.render_mockups([act])
    assert rejected == [] and (out[0]["w"], out[0]["h"]) == render.frame_size(1280, 800, notes=True)
