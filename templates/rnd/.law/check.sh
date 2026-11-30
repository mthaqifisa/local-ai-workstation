#!/usr/bin/env bash
# The project's gate (LAW runs it after every ticket): build the book, then check it (tools/verify.py).
# Both always run, so one pass lists every problem.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
built=0
bash tools/build.sh || built=1
PYTHONDONTWRITEBYTECODE=1 python3 tools/verify.py
checked=$?
[ "$built" -ne 0 ] && echo "check: FAIL (the build failed, see above)" >&2
# The document's code repo (ADR-0032): its own checks, then the whole system started once and stopped again.
code=0
repo="$(PYTHONDONTWRITEBYTECODE=1 python3 tools/verify.py --code-repo)"
if [ -n "$repo" ]; then
  export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
  if [ -f "$repo/justfile" ] || [ -f "$repo/Justfile" ]; then
    (cd "$repo" && just check) || { code=1; echo "check: FAIL (just check in $repo)" >&2; }
  fi
  if [ -f "$repo/compose.yaml" ]; then
    (cd "$repo" && docker compose up -d --build --wait --wait-timeout 300) \
      || { code=1; echo "check: FAIL (the system in $repo did not start healthy)" >&2; }
    (cd "$repo" && docker compose down -v --remove-orphans) >/dev/null 2>&1
  fi
fi
exit $(( built || checked || code ))
