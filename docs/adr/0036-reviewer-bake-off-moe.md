# ADR-0036: Reviewer bake-off 2026-12-05: Gemma 4 26B-A4B and Nemotron 3.5 Lightning lose; Gemma 4 31B stays

Date: 2026-12-05. Status: accepted. Roles unchanged (reviewer and QA judge: Gemma 4 31B).

## Context

After Qwen4 6-bit took every Qwen role (ADR-0035) the owner approved a second reviewer bake-off with two smaller
mixture-of-experts models that fit beside it: Gemma 4 26B-A4B (`mlx-community/gemma-4-26b-a4b-it-8bit`; no QAT 8-bit
MLX build exists) and NVIDIA Nemotron 3.5 Lightning 30B-A3B (`mlx-community/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-8bit`,
another family than the Qwen author, as ADR-0007 asks).

## Tests

The two gates ADR-0033 kept for any reviewer candidate, with only the model swapped:

1. `scripts/judge_calibration.py`: 20 flawed and 10 good code answers, three runs. Switch rule: catch at least 10
   points higher, false-fail not higher, agreement not lower, time at most 1.5x.
2. `scripts/book_review_calibration.py`: LAW's review stage on chapter 7 with eight planted errors, two runs.

## Results

| Reviewer | Code: catch % | Code: false-fail % | Code: agreement % | Code: median s | Book: planted caught | Book: score | Book: median min |
|---|---|---|---|---|---|---|---|
| Gemma 4 31B 8-bit (current, ADR-0033) | 65.0 | 16.7 | 93.3 | 33.4 | 0/8 | — | 11 |
| Gemma 4 26B-A4B 8-bit | 55.0 | 10.0 | 100.0 | 3.7 | 0/8 | 2 and 1 | 3 |
| Nemotron 3.5 Lightning 30B-A3B 8-bit | 50.0 | 10.5 | 90.0 | 107.9 | 0.5/8 | 5 and 5 | 6 |

Raw results: `~/LAW/outputs/judge/judge-20261205-*` and `book-20261205-*`.

Nemotron's code run was not clean: 32 of 90 verdicts were refused by oMLX (409, the 48 GB model budget while the
HabitSpend coder kept Qwen4 loaded). Its catch rate is over the 57 verdicts that came back; 50% is far from the 75%
needed, and on the book it passed the chapter (5/5) with no issues raised while missing 7.5 of 8 planted errors.

## Decision

- Gemma 4 31B stays the reviewer and QA judge: neither candidate meets the switch rule. Gemma 26B-A4B is 9x faster
  and the most consistent, but catches fewer flaws; quality comes first.
- Both candidates are removed from the registry and their weights deleted (A/B losers, ~57 GB).
- ADR-0033's finding stands: whole-chapter review is weak for every model tested; a better book review is a stage
  design question, not a model swap.
