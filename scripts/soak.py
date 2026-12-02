#!/usr/bin/env python3
"""Soak test (PROMPT.md §4 non-functional): LAW under real use for hours, measured, not assumed.

    soak.py run [--hours 2] [--every 300]   # sample memory every 30 s; send a short chat question every --every s
    soak.py report                          # table from every soak in ~/LAW/outputs/soak/
    soak.py note <soak-name> "<text>"       # explain a result under the table (who restarted what, and why)

Load: whatever LAW is already doing (an agent building a project, say) plus short `ask` jobs through the API, the
way Tony's chat arrives in the middle of agent work. Measured: peak memory in use (macOS, all processes) against the
registry's model budget plus the macOS and Docker allowances, each LAW service's process staying up (same pid),
zombie processes at the end, and the chat questions' answer times, the first of them a cold start (the fast model
not loaded). Memory in use on macOS always fills toward the total (caches), so the pressure signal is swap: pass
when no question failed, no service restarted, no new zombies and swap grew by at most SWAP_GROWTH_GB.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import psutil

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from law import registry  # noqa: E402 - the repo's own package, importable once src/ is on the path
from law.paths import LawPaths  # noqa: E402

LABELS = ("com.law6.valkey", "com.law6.omlx", "com.law6.api", "com.law6.worker", "com.law6.telegram",
          "com.law6.caddy")
QUESTIONS = ("In one sentence: what does a ledger's double entry guarantee?",
             "Name two differences between SwiftData and Core Data, briefly.",
             "What is 17% of 2,350? Give the number only.",
             "One-line tip for writing a clear commit message.")
SWAP_GROWTH_GB = 4.0


def pids() -> dict[str, int]:
    out = subprocess.run(["launchctl", "list"], capture_output=True, text=True, check=False).stdout
    found = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[2] in LABELS and parts[0].isdigit():
            found[parts[2]] = int(parts[0])
    return found


def zombies() -> int:
    return sum(1 for p in psutil.process_iter(["status"]) if p.info["status"] == psutil.STATUS_ZOMBIE)


def ask(api: str, question: str) -> tuple[bool, float, str]:
    t0 = time.monotonic()
    try:
        job = httpx.post(f"{api}/jobs", json={"kind": "ask", "payload": {"prompt": question, "role": "assistant"},
                                               "source": "test"}, timeout=30).json()
        while True:
            j = httpx.get(f"{api}/jobs/{job['id']}", timeout=30).json()
            if j["status"] in ("done", "failed", "dead", "cancelled"):
                ok = j["status"] == "done" and bool((j.get("result") or {}).get("answer"))
                return ok, time.monotonic() - t0, j["status"]
            if time.monotonic() - t0 > 3600:
                return False, time.monotonic() - t0, "timeout"
            time.sleep(2)
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        return False, time.monotonic() - t0, f"{type(exc).__name__}"


def run(hours: float, every: float) -> Path:
    paths = LawPaths.from_env()
    reg = registry.load(paths.registry_file)
    api = f"http://127.0.0.1:{reg.ports.law_api}"
    start_pids, start_zombies = pids(), zombies()
    swap0 = psutil.swap_memory().used / 1024 ** 3
    samples: list[dict[str, float]] = []
    asks: list[dict[str, Any]] = []
    end = time.time() + hours * 3600
    next_ask, n = time.time(), 0
    while time.time() < end:
        vm = psutil.virtual_memory()
        samples.append({"t": time.time(), "used_gb": (vm.total - vm.available) / 1024 ** 3,
                        "swap_gb": psutil.swap_memory().used / 1024 ** 3})
        if time.time() >= next_ask:
            ok, secs, status = ask(api, QUESTIONS[n % len(QUESTIONS)])
            asks.append({"n": n, "ok": ok, "seconds": round(secs, 1), "status": status})
            print(f"ask {n}: {status} {secs:.1f}s", flush=True)
            n, next_ask = n + 1, time.time() + every
        time.sleep(30)
    end_pids = pids()
    restarted = sorted(k for k in start_pids if end_pids.get(k) != start_pids[k])
    peak = max(s["used_gb"] for s in samples)
    swap_growth = max(s["swap_gb"] for s in samples) - swap0
    result = {"started": samples[0]["t"], "hours": hours, "peak_used_gb": round(peak, 1),
              "median_used_gb": round(statistics.median(s["used_gb"] for s in samples), 1),
              "total_gb": reg.machine.total_gb, "swap_growth_gb": round(swap_growth, 1), "asks": asks,
              "restarted": restarted, "zombies": zombies() - start_zombies,
              "cold_start_s": asks[0]["seconds"] if asks else None,
              "pass": all(a["ok"] for a in asks) and not restarted and zombies() <= start_zombies
              and swap_growth <= SWAP_GROWTH_GB}
    out = paths.outputs / "soak" / f"soak-{time.strftime('%Y%m%d-%H%M')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({**result, "samples": samples}, indent=1))
    return out


def report(where: Path) -> str:
    lines = ["| Soak | Hours | Questions ok | Peak memory in use (GB) | Swap growth (GB) | Cold start (s) | "
             "Median answer (s) | Services restarted | New zombies | Result |", "|---" * 10 + "|"]
    for f in sorted(where.glob("soak-*.json")):
        d = json.loads(f.read_text())
        asks = d["asks"]
        med = statistics.median(a["seconds"] for a in asks[1:]) if len(asks) > 1 else 0
        lines.append(f"| {f.stem} | {d['hours']} | {sum(a['ok'] for a in asks)}/{len(asks)} | "
                     f"{d['peak_used_gb']} of {d['total_gb']} | {d['swap_growth_gb']} | "
                     f"{d['cold_start_s']} | {med:.1f} | {', '.join(d['restarted']) or 'none'} | {d['zombies']} | "
                     f"{'PASS' if d['pass'] else 'FAIL'} |")
    notes = [f"- {f.stem}: {json.loads(f.read_text())['note']}" for f in sorted(where.glob("soak-*.json"))
             if json.loads(f.read_text()).get("note")]
    return "\n".join(lines + (["", *notes] if notes else []))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--hours", type=float, default=2.0)
    r.add_argument("--every", type=float, default=300.0)
    sub.add_parser("report")
    n = sub.add_parser("note")
    n.add_argument("name")
    n.add_argument("text")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        print(run(args.hours, args.every))
    elif args.cmd == "note":
        f = LawPaths.from_env().outputs / "soak" / f"{args.name}.json"
        d = json.loads(f.read_text())
        f.write_text(json.dumps({**d, "note": args.text}, indent=1))
    else:
        print(report(LawPaths.from_env().outputs / "soak"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
