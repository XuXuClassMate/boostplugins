# Benchmarks & methodology

Companion to the scorecard in the [README](README.md#does-it-actually-help). This page
documents **how** the numbers were produced, **how much** they can be trusted, and what we
tried that did **not** help — so you can reproduce and extend the measurements rather than
take them on faith.

> One-line summary: the gains are real on one small local model, but the measurement has
> ~1–3 pp of run-to-run noise, so we only promote a change to the defaults when a paired
> test clears that bar.

## Setup

- **Model:** a single model — `gemma-4-e4b`-class, 4-bit MLX, served by LM Studio on Apple
  Silicon (16 GB M1). One model task at a time.
- **Proxy:** boostplugins' own OpenAI-compatible proxy; the client appends `@<strategy>` to
  the model name (`@code`, `@math`, `@check`, …). "Plain" is the same model with no plugin.
- **Harness:** a paired A/B runner — plain vs. boosted on the **same** items, same
  decoding settings. Code is graded with **EvalPlus**'s hidden test sets (HumanEval+,
  MBPP+); other tasks use task-specific graders. Significance is **McNemar's paired test**
  on the per-item win/loss table.
- **Scope:** these are "what this harness did for one small local model." Your results will
  vary by model and benchmark — treat the scorecard as illustrative, not a universal claim.

## Scorecard

| Capability | Benchmark | Plain | Boosted | Δ |
|---|---|---:|---:|---:|
| code | HumanEval+ (164) | 79.3% | 86.6% `@code` | **+7.3pp** |
| code | MBPP+ (377) | 67.9% | 74.8% `@code-quick` | **+6.9pp** |
| code | LiveCodeBench (175) | 36.0% | 35.4% | ~flat |
| check | IFEval prompt-level (120) | 80.0% | 86.7% `@check` | **+6.7pp** |
| check | IFEval instruction-level | 85.3% | 89.5% | **+4.2pp** |
| math | MATH500 (200) | 26.5% | 33.5–36.5% `@math` | **+7–10pp** |
| math | GSM8K (200) | 92.5% | 92.5% | saturated |

The `code` gains are the most robust (significant on HumanEval+/MBPP+ under McNemar).
`check` is a single paired run (not yet significance-tested). `math` gains are real but not
yet significant at n=200. GSM8K was already saturated.

## How much to trust these numbers (run-to-run noise)

The single most important caveat. On this hardware the HumanEval+/MBPP+ graders run each
candidate solution under a wall-clock + CPU timeout. When the machine is busy (several eval
workers in parallel) **a correct-but-slow solution can time out and be scored as a
failure**. That injects run-to-run noise with nothing else changed.

Concretely, repeated `@code` runs on HumanEval+ (164 tasks, same model, same settings)
landed at **85.4%** and **86.6%** — a ~1 pp spread from scheduling alone, and tracing shows
individual tasks flipping pass/fail between runs purely on timeout. A `k=8` candidate
variant scored **87.8%** vs **85.4%** for the default `k=5`, but McNemar gave **p = 0.22 —
not significant** (only 6 discordant items out of 164).

**Takeaway:** on a 164-task benchmark at this noise level, a difference under ~3 pp is not
distinguishable from noise. To measure a small change reliably, cut the noise first — grade
with **a single worker** and a generous per-test timeout — and prefer the larger **MBPP+
(377)** for statistical power.

## Where the remaining `code` failures come from

We traced every candidate the `code` pipeline generated on the HumanEval+ tasks it missed
in one `k=5` run, and graded each candidate against EvalPlus's hidden tests. Of the 24
misses (23 with usable traces):

- **14 — generation.** No candidate the model produced was correct. The base model could
  not solve the task; no amount of test-generation, selection, or repair recovers these.
- **5 — selection.** A correct candidate existed but a wrong one was chosen. Notably, two
  of these trace to the **benchmark's own buggy docstring examples** — HumanEval/47
  `median` states the example result is `15.0` where the real median is `8.0`, and
  HumanEval/148 `bf` writes `("Venus")` where it means the 1-tuple `("Venus",)`. The
  pipeline trusts the problem's stated examples, so EvalPlus (which corrects them) marks it
  wrong; "fixing" selection to win these would just overfit to EvalPlus. The remainder are
  noisy model-written tests, or a degenerate case where test-generation produced nothing to
  discriminate on.
- **4 — eval noise.** Passed on a re-run (the timeout artifact above).

**Conclusion.** For this base model, the `code` pipeline is already close to the ceiling of
what *inference-time orchestration* can extract on HumanEval+. The remaining loss is mostly
the model not solving the problem, plus benchmark noise and bugs — not a pipeline
deficiency. Additional headroom comes from a stronger base model or fine-tuning, not from
more orchestration.

## What we tried that did NOT help (reported for honesty)

| Lever | Result | Default |
|---|---|---|
| Self-consistency `sc5` | net-neutral/negative on this model | off |
| Extended-constraint `check` variant | −0.8 pp on IFEval | off |
| Math self-consistency `@math_sc` | −0.5 pp on MATH500, ~3.3× slower | off |
| More code candidates `k=8` vs `k=5` | +2.4 pp point estimate on HumanEval+ but **p = 0.22 (not significant)** and ~2× cost | stays `k=5`; `@code8` is an explicit opt-in |

We report what we measured, including the nulls.

## Reproduce

Rough recipe (adapt paths and model name to your setup):

```bash
# 1) serve a local model on :1234 (LM Studio / vLLM / llama.cpp server)
# 2) run the boostplugins proxy against it
boostplugins                      # 127.0.0.1:1235 -> 127.0.0.1:1234
# 3) point your eval harness at the proxy and compare, on the SAME items:
#      model "<name>@code"   (boosted)
#      model "<name>"        (plain)
#    grade code with EvalPlus; compare the paired win/loss table with McNemar.
```

For low-noise measurement, grade with a single worker and a generous per-test timeout;
otherwise expect the ~1–3 pp variance described above.

---

*中文读者:方法学与噪声说明见本文件;总体实测结论见 [README.zh-CN](README.zh-CN.md) 的
「真的有用吗」章节。Built by **XuXuClassMate**, together with Claude.*
