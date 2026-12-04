# ADR-0034: Qwen4-35B-A3B becomes the coder model (oMLX 0.8.5)

- Status: accepted
- Date: 2026-12-04
- Supersedes: the "oMLX stays at 0.8.4 (pinned)" note in ADR-0033

## Context

Qwen released Qwen4-35B-A3B (Apache-2.0, 35B mixture of experts with 3B active, a built-in multi-token prediction
head) on 2026-12-03. oMLX 0.8.5 added support for it. The coder role ran on Qwen3.8-27B (8-bit, DFlash), and
project tickets were the slowest step of the pipeline: thinking tokens, not tests, take most of a ticket's time.
The owner asked for a quick test and an upgrade only if Qwen4 proved faster without a quality loss.

## Test

One real ticket replayed on both models from the same commit, with the same brief, tools and gate
(HabitSpend H-18, "dashboard: habit completion rate", estimated 1.5 h; `mlx-community/Qwen4-35B-A3B-oQ4e-mtp`):

| | Qwen4 (effort high) | Qwen3.8 (effort medium, the project's level) |
|---|---|---|
| Agent time | 20 min | 47 min |
| Gate (build + full test suite) | pass | pass |
| Blind Gemma 4 review, A/B then B/A | 9/10, 9/10, winner both times | 7/10, 6/10 |
| Defects found | none | counts the rest of the current month as missed |

Load: 33.0 GB resident; a short prompt decodes at ~42 tokens/s.

## Decision

- The `coder` role moves to Qwen4. Every other Qwen3.8 role (writer, reasoner, analyst, architect, designer,
  default, and so the translator) stays: Qwen4 was tested only on coding. The translator briefs one-off `/code`
  requests, not project tickets, and now costs one model swap there.
- Qwen4 knows the efforts xhigh, high, low and off. A project at LAW's "medium" sends "high", the level tested
  (`efforts: {medium: high}` in the registry).
- Its tokenizer and chat template ship as Python code in the model repo, so oMLX runs it with
  `trust_remote_code` for this model only. The four files were checked byte-identical (SHA-256) to
  `Qwen/Qwen4-35B-A3B` and contain no network, subprocess or eval/exec use; they are read-only on disk.
- The tokenizer imports `xgrammar`. `law install` keeps `xgrammar==0.2.9` in oMLX's own Python (`pins.omlx_python`),
  because `brew upgrade omlx` replaces that Python.
- oMLX is pinned at 0.8.5.

## Consequences

- One ticket is a small sample. The next HabitSpend tickets are measured with `ticket_stats.py`; if tickets get
  slower, fail the gate more often, or reviews find more defects than on Qwen3.8, the coder role goes back (one line
  in `settings/registry.yaml`).
- The Qwen3.8 weights stay for the other roles.
