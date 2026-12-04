#!/usr/bin/env python3
"""Apple Foundation Models vs LAW's fast model on small tasks (ADR-0017 left it open as a helper for tiny jobs).

    fm_eval.py run --model fm                  # Apple's on-device model, through /usr/bin/fm
    fm_eval.py run --model qwen4-35b-a3b-oq6e-mtp  # a model oMLX serves (run when no agent needs the memory)
    fm_eval.py report                          # table from every run in ~/LAW/outputs/fm-eval/

Two kinds of task, each checked deterministically (no judge):
- the golden set's cases with an exact answer (trained/evals/golden.yaml: number, any, must), as one-shot answers;
- single-file SwiftUI tasks (trained/evals/swift-files.yaml), type-checked with the iOS simulator SDK.
Apple's model has an 8K-token context, so it cannot run an agent session; these are the jobs it could do.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from law import secrets  # noqa: E402 - the repo's own package, importable once src/ is on the path
from law.paths import LawPaths  # noqa: E402

GOLDEN = REPO / "trained" / "evals" / "golden.yaml"
SWIFT = REPO / "trained" / "evals" / "swift-files.yaml"
NUMBER = re.compile(r"-?\d[\d,]*(?:\.\d+)?")
CODE = re.compile(r"```(?:swift)?\s*\n(.*?)```", re.DOTALL)
TIMEOUT_S = 600


def ask(model: str, prompt: str) -> tuple[str, float, str | None]:
    """(reply, seconds, error)."""
    t0 = time.monotonic()
    try:
        if model == "fm":
            env = {**os.environ, "NO_COLOR": "1"}
            out = subprocess.run(["fm", "respond", prompt], capture_output=True, text=True, timeout=TIMEOUT_S,
                                 env=env)
            text = re.sub(r"\x1b\[[0-9;]*m", "", out.stdout).strip()
            err = re.sub(r"\x1b\[[0-9;]*m", "", out.stderr).strip()
            if out.returncode != 0 or text.startswith("Error:"):
                return text, time.monotonic() - t0, (err or text)[:300]
            return text, time.monotonic() - t0, None
        paths = LawPaths.from_env()
        key = secrets.read(paths.env_file).get("LAW_SERVICE_KEY", "")
        r = httpx.post(os.environ.get("OMLX_URL", "http://127.0.0.1:8001") + "/v1/chat/completions",
                       headers={"Authorization": f"Bearer {key}"}, timeout=TIMEOUT_S,
                       json={"model": model, "messages": [{"role": "user", "content": prompt}],
                             "temperature": 0.2, "max_tokens": 6000})
        r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"] or ""
        return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip(), time.monotonic() - t0, None
    except (subprocess.TimeoutExpired, httpx.HTTPError, KeyError, ValueError) as exc:
        return "", time.monotonic() - t0, f"{type(exc).__name__}: {exc}"[:300]


def golden_ok(case: dict[str, Any], reply: str) -> bool:
    low = reply.lower()
    if "number" in case:
        lines = [ln for ln in reply.strip().splitlines() if NUMBER.search(ln)]
        if not lines:
            return False
        value = float(NUMBER.findall(lines[-1])[-1].replace(",", ""))
        return abs(value - float(case["number"]["value"])) <= float(case["number"]["tolerance"])
    if "any" in case:
        return any(a.lower() in low for a in case["any"])
    return all(m.lower() in low for m in case.get("must", []))


def swift_ok(reply: str, work: Path, name: str) -> tuple[bool, str]:
    """Type-check the reply's Swift (its first code block, or the whole reply) against the iOS simulator SDK."""
    m = CODE.search(reply)
    source = (m.group(1) if m else reply).strip()
    work.mkdir(parents=True, exist_ok=True)
    file = work / f"{name}.swift"
    file.write_text(source + "\n")
    sdk = subprocess.run(["xcrun", "--sdk", "iphonesimulator", "--show-sdk-path"], capture_output=True, text=True,
                         check=True).stdout.strip()
    version = re.search(r"(\d+\.\d+)", Path(sdk).name)
    target = f"arm64-apple-ios{version.group(1) if version else '18.0'}-simulator"
    out = subprocess.run(["xcrun", "swiftc", "-typecheck", "-sdk", sdk, "-target", target, str(file)],
                         capture_output=True, text=True, timeout=300)
    errors = [ln for ln in out.stderr.splitlines() if ": error:" in ln]
    return out.returncode == 0, "; ".join(errors[:3])[:400]


def run(model: str) -> Path:
    paths = LawPaths.from_env()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    work = paths.cache / "fm-eval" / f"{model}-{stamp}"
    rows: list[dict[str, Any]] = []
    golden = [c for c in yaml.safe_load(GOLDEN.read_text())["cases"] if not c.get("judge")]
    for case in golden:
        reply, secs, error = ask(model, case["prompt"])
        rows.append({"id": case["id"], "kind": "answer", "ok": not error and golden_ok(case, reply),
                     "no_answer": bool(error), "seconds": round(secs, 1), "error": error, "reply": reply[-600:]})
        print(f"{model} {case['id']}: {'PASS' if rows[-1]['ok'] else 'FAIL'} {secs:.1f}s {error or ''}", flush=True)
    for task in yaml.safe_load(SWIFT.read_text())["tasks"]:
        reply, secs, error = ask(model, task["prompt"])
        ok, detail = (False, "") if error else swift_ok(reply, work, task["id"])
        must = all(m in reply for m in task.get("must", []))
        rows.append({"id": task["id"], "kind": "swift", "ok": ok and must, "compiles": ok, "has_required": must,
                     "no_answer": bool(error),
                     "seconds": round(secs, 1), "error": error or detail or None, "reply": reply[-1500:]})
        print(f"{model} {task['id']}: {'PASS' if rows[-1]['ok'] else 'FAIL'} {secs:.1f}s "
              f"{rows[-1]['error'] or ''}", flush=True)
    out = paths.outputs / "fm-eval" / f"{stamp}-{model}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"model": model, "rows": rows}, indent=1))
    return out


def report(where: Path) -> str:
    lines = ["| Model | Exact answers | Swift files that compile with the required parts | Median s | No answer |",
             "|---|---|---|---|---|"]
    for f in sorted(where.glob("*.json")):
        data = json.loads(f.read_text())
        rows = data["rows"]
        ans = [r for r in rows if r["kind"] == "answer"]
        swift = [r for r in rows if r["kind"] == "swift"]
        lines.append(f"| {data['model']} | {sum(r['ok'] for r in ans)}/{len(ans)} | "
                     f"{sum(r['ok'] for r in swift)}/{len(swift)} | "
                     f"{statistics.median(r['seconds'] for r in rows):.1f} | "
                     f"{sum(bool(r.get('no_answer')) for r in rows)} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--model", required=True)
    sub.add_parser("report")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        print(run(args.model))
    else:
        print(report(LawPaths.from_env().outputs / "fm-eval"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
