# ADR-0033: Reviewer bake-off 2026-11-30: Gemma 4 31B stays; whole-book review is the weak point, not the model

Date: 2026-11-30. Status: accepted. Roles unchanged (reviewer and QA: Gemma 4 31B; editor: Inkling 2 Mini,
ADR-0030).

## Context

On the Digital Bank tech-chapter trial (chapter 7, 37,800 words, longer than Gemma's 28K context) the rubric
reviewer was the weakest stage: it re-read the chapter for hours, returned garbled summaries and once no score. The
owner asked whether another free, open model can replace it, DeepSeek included.

## Candidates

- **DeepSeek V4.1-Flash**: 763B parameters, about 340 GB even at 2.5 bits. It cannot run on this 64 GB Mac.
- **Muse Glimmer 30B**: skipped by the owner; it lost the 2026-11-24 judge A/B (ADR-0007).
- **Qwen** models: excluded. They write and code the work under review (ADR-0007, different family).
- **Raon-1 mini** (KRAFTON, Apache-2.0, 30B-A4B MoE, 262K context, NVFP4): tested. It needed oMLX 0.8.4.
- **Inkling 2 Mini** (the editor) and **Gemma 4 31B** (current): tested.

## Tests

1. `scripts/book_review_calibration.py`: LAW's own review stage on one copy of chapter 7 with eight planted errors
   (`trained/evals/book-review-calibration.yaml`), only the reviewer model swapped, two runs each.
2. `scripts/judge_calibration.py`: the code-answer set (20 flawed, 10 good answers), three runs each, under the
   ADR-0007 switch rule (catch +10 points, false-fail not higher, agreement not lower, time at most 1.5x).

## Results

| Reviewer | Book: planted caught (mean of 2) | Book: median min | Code: catch % | Code: false-fail % | Code: agreement % | Code: median s |
|---|---|---|---|---|---|---|
| Gemma 4 31B 8-bit | 0/8 (one run gave up, one empty summary) | 11 | 65.0 | 16.7 | 93.3 | 33.4 |
| Raon-1 mini | 0/8 | 15 | 61.7 | 50.0 | 80.0 | 76.8 |
| Inkling 2 Mini | 1/8 (0 and 2) | 51 | (partial, ADR-0030: 88 catch, 67 false-fail) | | | |

Raw results: `~/LAW/outputs/judge/book-20261130-*.json`, `judge-20261130-050544-raon-1-mini.json`.

## Decision

- Gemma 4 31B stays the reviewer and QA judge. No candidate passes the switch rule; Raon fails it on every measure.
- Raon-1 mini is removed from the registry and its files deleted (A/B loser). oMLX stays at 0.8.4 (pinned), which
  serves every registered model.
- No model is a reliable reviewer of a whole long chapter: all of them caught at most 2 of 8 planted errors, while
  the section-by-section editor caught 7 of 7 (ADR-0030). Better book review is a stage design question (review by
  section, or check the editor's findings), not a model swap. It is not changed here without its own measured test.

## Consequences

- The two calibration scripts stay as the gate for any future reviewer candidate.
- A larger Mac or a smaller strong model would reopen DeepSeek-class candidates.
