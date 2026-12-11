"""The owner's tldraw licence keys (ADR-0037 §2).

A hobby key covers the addresses its owner named (for example the Mac's ``.local`` name); a tunnel address needs a key
of its own. LAW keeps every key the owner entered, space-separated in ``TLDRAW_LICENSE_KEY``, and the board page picks
the one that covers the address it is opened on.

A key is ``<prefix>/<base64 JSON>.<signature>``; the JSON is a list whose second item is the list of hosts. LAW reads
the hosts only to show and choose keys; tldraw itself checks the signature.
"""

from __future__ import annotations

import base64
import binascii
import json
import re

ENV_NAME = "TLDRAW_LICENSE_KEY"
_SPLIT = re.compile(r"[\s,]+")


def keys_of(value: str | None) -> list[str]:
    """The keys in the stored value, in order, without repeats."""
    seen: list[str] = []
    for key in _SPLIT.split(value or ""):
        if key and key not in seen:
            seen.append(key)
    return seen


EVALUATION = 1 << 4  # tldraw's EVALUATION_LICENSE flag: a trial key that stops working on its expiry date


def _decoded(key: str) -> list[object]:
    """The key's JSON list ([id, hosts, flags, expiry]); empty when it is not a readable tldraw key."""
    try:
        data = key.split(".", 1)[0].split("/", 1)[1]
        decoded = json.loads(base64.b64decode(data + "=" * (-len(data) % 4)))
    except (IndexError, ValueError, binascii.Error):
        return []
    return decoded if isinstance(decoded, list) and len(decoded) >= 2 and isinstance(decoded[1], list) else []


def hosts(key: str) -> list[str]:
    """The addresses a key covers; empty when it is not a readable tldraw key."""
    found = _decoded(key)
    listed = found[1] if found and isinstance(found[1], list) else []
    return [h.strip().lower() for h in listed if isinstance(h, str) and h.strip()]


def describe(key: str) -> list[str]:
    """The key's addresses for the Console; a trial key says when it stops working."""
    found = _decoded(key)
    trial = len(found) >= 4 and isinstance(found[2], int) and found[2] & EVALUATION and isinstance(found[3], str)
    return [f"{h} (trial key, until {found[3]})" if trial else h for h in hosts(key)]


def add(stored: str | None, key: str) -> str:
    """The stored value with ``key`` added; a key for exactly the same addresses is replaced (a renewed key)."""
    new_hosts = sorted(hosts(key))
    kept = [k for k in keys_of(stored) if k != key and sorted(hosts(k)) != new_hosts]
    return " ".join([*kept, key])


def covered(stored: str | None) -> list[str]:
    """Every address the stored keys cover, for the Console."""
    out: list[str] = []
    for key in keys_of(stored):
        out.extend(h for h in describe(key) if h not in out)
    return out
