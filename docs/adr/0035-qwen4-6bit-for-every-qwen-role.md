# ADR-0035: Qwen4-35B-A3B 6-bit runs every Qwen role

- Status: accepted
- Date: 2026-12-05
- Supersedes: ADR-0034's "every other Qwen3.8 role stays" and its 4-bit coder

## Context

ADR-0034 moved only the coder to Qwen4 (4-bit build, `oQ4e`), the one role it had been tested on. The owner asked to
replace Qwen3.x wherever Qwen4 proves at least as good, quality first, with the fitting Qwen4 build per role. Two
builds were tried: `mlx-community/Qwen4-35B-A3B-oQ4e-mtp` and `-oQ6e-mtp` (6-bit; its per-layer n-gram tables stay
on SSD so it fits the 48 GB model budget). The models they would replace: Qwen3.8-27B 8-bit with its DFlash draft
(reasoner, writer, analyst, architect, designer, default) and Qwen3.6-35B-A3B 8-bit (fast, router, operator,
summarizer).

## Test

Every test ran with live web search (SearXNG engines repaired first, so judges could check facts).

| Test | Qwen3.x (current) | Qwen4 4-bit | Qwen4 6-bit |
|---|---|---|---|
| LAW eval, 23 cases, all Qwen roles on the one model | 21/23, 4.50, ~127 min | 21/23, 4.64, ~45 min | 22/23, 4.64, ~59 min |
| Operator: first tool call on 10 Mac requests | 10/10, 20 s (Qwen3.6) | 10/10, 13 s | 10/10, 13 s |
| Writer: proposal v2 risks section (replay) | 82 min | — | 11 min; blind review won 2/2 |
| Researcher: HabitSpend research (replay) | 72 min | — | 35 min; blind review won 2/2 |
| Coder: HabitSpend H-18 (replay) | 47 min, gate pass | 20 min, gate pass | 19 min, gate pass |
| Coder blind review vs 6-bit | split 1-1 (each won when shown first) | lost 2/2 | — |

Blind reviews: Gemma 4 31B, both orders, no model names. The 4-bit eval cited an article that could not be found
online (a possible fabrication); the 6-bit did not. One caveat: the 6-bit writer added to the risks section without
trimming it, ending at ~1,480 words against the brief's "about 900 at most" (Qwen3.8 shortened the existing text to
stay at ~1,190, which the reviewer marked down as breaking "surgical update"). The section was already over the cap.

The first coder gate run failed every UI test for both builds: the shared iPhone 17 simulator launched the app past
onboarding even on a fresh install with `-resetOnboarding`. On a newly created simulator both builds passed the whole
gate. It was the simulator, not the code.

## Decision

- All eleven Qwen roles run on `qwen4-35b-a3b-oq6e-mtp`. One resident model instead of three removes the swaps
  between router, writer and coder.
- A role at "medium" thinking sends Qwen4's "high" (the level tested); "low" stays "low"; "off" sends the chat
  template's `enable_thinking: false`, which the model card says equals `reasoning_effort: off`.
- Thinking-off calls use the card's non-thinking sampling (temperature 0.7, top_p 0.8, top_k 20, presence penalty
  1.5), as Qwen3.6 did.
- Qwen3.8, its DFlash draft, Qwen3.6 and the 4-bit Qwen4 are retired. After the end-to-end test through Tony
  (2026-12-05: a current-rate question answered by Qwen4 6-bit, reviewed by Gemma, revised with official sources)
  their registry entries and weights were removed (~100 GB). Open WebUI's default model is the 6-bit too.
- The reviewer stays Gemma: a different family from the author (ADR-0007, ADR-0033).

## Consequences

- If tickets get slower or fail more, or reviews find more defects, the old model comes back by restoring its
  registry entry from git; `law install` downloads it again at the pinned revision.
- Speed: router and summarizer calls were already on a 3B-active model, so they get a bit faster; writer, reasoner
  and researcher work runs 2-7x faster than on Qwen3.8.
