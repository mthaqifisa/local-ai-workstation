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


def hosts(key: str) -> list[str]:
    """The addresses a key covers; empty when it is not a readable tldraw key."""
    try:
        data = key.split(".", 1)[0].split("/", 1)[1]
        decoded = json.loads(base64.b64decode(data + "=" * (-len(data) % 4)))
    except (IndexError, ValueError, binascii.Error):
        return []
    if not isinstance(decoded, list) or len(decoded) < 2 or not isinstance(decoded[1], list):
        return []
    return [h.strip().lower() for h in decoded[1] if isinstance(h, str) and h.strip()]


def add(stored: str | None, key: str) -> str:
    """The stored value with ``key`` added; a key for exactly the same addresses is replaced (a renewed key)."""
    new_hosts = sorted(hosts(key))
    kept = [k for k in keys_of(stored) if k != key and sorted(hosts(k)) != new_hosts]
    return " ".join([*kept, key])


def covered(stored: str | None) -> list[str]:
    """Every address the stored keys cover, for the Console."""
    out: list[str] = []
    for key in keys_of(stored):
        out.extend(h for h in hosts(key) if h not in out)
    return out
