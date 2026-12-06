# Test report

Generated 2026-12-06 08:19 on arm64 macOS 27.2.1 by `scripts/test_report.py` from raw results in `~/LAW/outputs/test-artifacts/`. Do not edit by hand.

## Engineering gates

| Layer | Result | Tests | Failures | Skipped | Time (s) | Detail |
|---|---|---|---|---|---|---|
| lint (ruff) | PASS |  |  |  | 0.0 | All checks passed! |
| types (mypy --strict) | PASS |  |  |  | 0.3 | Success: no issues found in 76 source files |
| unit | PASS | 950 | 0 | 0 | 57.8 |  |
| unit coverage (gate 85% lines, 75% branches) | PASS |  |  |  | 0 | 85.6% lines, 76.9% branches |
| integration | PASS | 13 | 0 | 0 | 27.8 |  |
| e2e (browser: Console, Open WebUI, Homepage) | PASS | 4 | 0 | 0 | 7.6 |  |
| installer re-run (expect 0 changes) | PASS |  |  |  | 2.7 | changed 0 item(s); ok |

## Capability evaluation (golden set, independent judge)

Latest result per case from `eval-20261019-213459.json`, `eval-20261020-074822.json`, `eval-20261123-112105.json`, `eval-20261123-180748.json`. **10/10 passed.**

| Case | Domain | Result | Checks | Judge | Time (s) |
|---|---|---|---|---|---|
| calc-compound-interest | computation | PASS | number ✓ | n/a | 56.8 |
| calc-loan-payment | computation | PASS | number ✓ | n/a | 64.8 |
| calc-statistics | computation | PASS | number ✓ | n/a | 87.4 |
| reason-logic | reasoning | PASS | any ✓ | n/a | 14.1 |
| reason-base-rate | reasoning | PASS | number ✓ | n/a | 106.0 |
| judgement-vendor | judgement | PASS | must ✓, judge ✓ | 5/5 | 365.6 |
| doc-exec-memo | documentation | PASS | must ✓, judge ✓ | 5/5 | 336.6 |
| code-function | coding | PASS | must ✓, judge ✓ | 4/5 | 135.5 |
| code-sql | coding | PASS | must ✓, judge ✓ | 5/5 | 77.8 |
| design-critique | design | PASS | must ✓, judge ✓ | 5/5 | 441.1 |

## Soak (hours of real use, `scripts/soak.py`)

| Soak | Hours | Questions ok | Peak memory in use (GB) | Swap growth (GB) | Cold start (s) | Median answer (s) | Services restarted | New zombies | Result |
|---|---|---|---|---|---|---|---|---|---|
| soak-20261202-2043 | 2.0 | 20/20 | 59.4 of 64 | 2.1 | 22.2 | 24.2 | com.law6.worker | 0 | FAIL |
| soak-20261202-2258 | 2.0 | 22/22 | 59.8 of 64 | 0.3 | 28.3 | 20.2 | none | 0 | PASS |

- soak-20261202-2043: the one restart was the build session's: the worker was restarted by hand at minute 2 to load new code; every other check passed
