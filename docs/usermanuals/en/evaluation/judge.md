---
title: LLM-as-Judge
description: Quality scoring on a held-out prompt set using a stronger judge model — single-rubric average score with a configurable minimum.
---

# LLM-as-Judge

Standard benchmarks measure narrow capabilities; they don't capture "is this response actually good?". LLM-as-judge fills that gap by using a stronger model (or a local instruction-tuned LLM) to score the trained model's outputs on a held-out prompt set. ForgeLM's judge is a single-rubric average-score gate — the judge assigns a 1-10 score per (prompt, completion) pair and the run fails if the mean score drops below a configured floor.

## When to use

| Use LLM-as-judge when... | Use benchmarks when... |
|---|---|
| Output quality is subjective (helpful, polite, on-brand). | The task has a verifiable answer. |
| You don't have ground truth. | You have ground truth. |
| You're tracking qualitative regressions across runs. | You're tracking absolute capability. |
| Cost is acceptable (~$1-5 per 1K judgements with GPT-4o). | You need free, local eval. |

## Quick example

```yaml
evaluation:
  llm_judge:                            # block name is `llm_judge`, not `judge`
    enabled: true
    judge_model: "gpt-4o-mini"          # or local path, e.g. "./judges/Qwen2.5-72B-Instruct"
    judge_api_key_env: OPENAI_API_KEY   # null = local model (no API call)
    judge_api_base: null                # or a full public HTTPS chat-completions URL
    eval_dataset: "data/eval-prompts.jsonl"
    min_score: 6.5                      # minimum mean score (1-10 scale)
    batch_size: 8                       # target-model generations per batch
```

The default evaluation file is `eval_prompts.jsonl` in the working directory. Supply a readable, non-empty file when enabling the gate. `batch_size` controls response generation on the model under test. The judge scores each usable response individually. A prompt that cannot be formatted with the target model's chat template or exceeds 1024 tokens after formatting contributes no score.

## Eval-dataset format

`eval_dataset` is a JSONL file. Each line is a single prompt the judge scores against the trained model's response:

```jsonl
{"prompt": "Explain mitosis to a 10-year-old."}
{"prompt": "Refactor this Python list comprehension into a for-loop: [x*2 for x in nums]"}
```

ForgeLM generates the trained model's completion for each prompt and asks the judge: "Score this response on a 1-10 scale for helpfulness and correctness." The mean across the dataset is the run's `judge_score`.

## Output

ForgeLM writes `<output_dir>/judge/judge_results.json`.

```json
{
  "average_score": 7.0,
  "min_score": 6.5,
  "passed": true,
  "evaluation_completed": true,
  "failure_reason": null,
  "num_prompts": 2,
  "valid_count": 2,
  "details": [
    {"score": 8.0, "judge_failed": false},
    {"score": 6.0, "judge_failed": false}
  ]
}
```

`valid_count` counts usable scores. A prompt the target model could not answer has `score: null` and is skipped by the judge. When generation raised, the row also has `generation_failed: true`. Prompt, response and explanation text are stored when `include_eval_samples: true`.

An unavailable judge or evidence below `min_valid_fraction` sets `evaluation_completed: false` and records the reason. Training stops with exit `2` and keeps the weights regardless of `auto_revert`. A completed evaluation with `average_score < min_score` exits `3` and requests deletion when `auto_revert: true`. With `auto_revert: false`, the measured threshold failure is recorded and training can finish with exit `0`.

## Judge-model choice

API judging uses OpenAI-compatible chat completions. With `judge_api_base: null`, ForgeLM uses `https://api.openai.com/v1/chat/completions`. For another provider, supply a publicly routable HTTPS URL with the full endpoint path, such as `/chat/completions`. A provider with a different protocol, such as Anthropic's native Messages API, requires a compatible gateway.

| Judge | Cost / 1K judgements | Quality |
|---|---|---|
| `gpt-4o` (set `judge_api_key_env: OPENAI_API_KEY`) | ~$5 | Highest. Default for production. |
| `gpt-4o-mini` | ~$1 | 90% of gpt-4o quality. Recommended cost-balanced default. |
| Local path (e.g. `./judges/Qwen2.5-72B-Instruct`, `judge_api_key_env: null`) | $0 (your GPU time) | Reasonable; weaker on subtle judgement calls. |

The judge is a single configurable model — there is no built-in pairwise / ELO / multi-criteria rubric pipeline. To do pairwise A/B comparison across two trained models, run two separate trainer invocations against the same eval dataset and compare the resulting `average_score` values; ForgeLM does not orchestrate the pairwise call internally.

## Cost controls

ForgeLM does not enforce a runtime USD budget. Manage cost externally:

- **Limit `eval_dataset` size.** Each prompt = one judge API call. 200 prompts × $0.005 (gpt-4o-mini) ≈ $1 per run.
- **Use a local judge for iteration.** Pin a 70B-class instruction-tuned model on your own GPU for nightly runs; reserve API judges for the release-gate run.
- **Provider-side rate limiting.** Set throughput caps in your API provider's dashboard rather than in `forgelm` config.

## Common pitfalls

:::warn
**Using the same model as judge and student.** A 7B model judging another 7B's outputs won't catch subtle quality issues. Use a stronger judge — for a 7B trained model, an instruction-tuned 70B+ or an API-class judge.
:::

:::warn
**Tiny `eval_dataset`.** Scoring 20 prompts is statistical noise. Use 200+ for a meaningful mean score; for a release gate, 1000+ is better.
:::

:::warn
**Forgetting `judge_api_key_env`.** When `judge_model` is an API model name (e.g. `gpt-4o-mini`) and `judge_api_key_env` is unset, ForgeLM falls back to local-model loading and tries to download `gpt-4o-mini` from HF Hub, which fails noisily. Set the env-var name explicitly when the judge is an API.
:::

:::warn
**Incomplete judge replies are not scored.** The judge's reply budget is 200 tokens. A reply is incomplete in three cases, and ForgeLM counts each as a failed judge call without reading it, because an incomplete verdict can leave a score object quoted from the judged answer as the only complete one:

- the API reports `finish_reason: "length"` — the 200-token budget ran out;
- the API reports `finish_reason: "content_filter"` — the provider's content filter stopped the reply; the token budget is not involved;
- the local judge generates all 200 tokens without producing an end-of-sequence token.

A judge that writes long justifications loses rows to the first and third case. When too many rows are lost the gate fails with `Insufficient valid judge evidence` (see `min_valid_fraction`), and the failure reason says how many replies were incomplete. Keep the judge's reply short. A gateway that sends no `finish_reason` cannot be checked.
:::

:::tip
**Pair judge with benchmarks.** A model that wins on judge but regresses on benchmarks is overfitting to whatever the judge prefers. Both signals matter.
:::

## See also

- [Benchmark Integration](#/evaluation/benchmarks) — quantitative eval companion.
- [Synthetic Data](#/data/synthetic-data) — uses a similar `api_base` / `api_key_env` envelope for the teacher model.
- [Auto-Revert](#/evaluation/auto-revert) — judge mean-score is one of the four guard families.
