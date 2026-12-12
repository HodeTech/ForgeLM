---
title: Benchmark Integration
description: Run lm-evaluation-harness tasks with an average accuracy floor and auto-revert.
---

# Benchmark Integration

ForgeLM integrates with [lm-evaluation-harness](https://github.com/EleutherAI/lm-evaluation-harness) — the standard benchmark suite for LLMs — and adds the production layer on top: a minimum average accuracy floor, auto-revert on regression, and structured artifacts that flow into your compliance bundle.

## Quick example

```yaml
evaluation:
  auto_revert: true                      # attempt to delete a failed candidate
  benchmark:
    enabled: true
    tasks: ["hellaswag", "arc_easy"]
    min_score: 0.55                      # average accuracy floor across all tasks
    num_fewshot: 0                       # zero-shot eval
    batch_size: "8"
```

ForgeLM compares the mean across tasks to `min_score`. A score below the floor stops training with exit 3. `auto_revert: true` attempts candidate deletion. The default `false` retains the unpublished candidate. Passing the benchmark lets later evaluations run.

When a floor is set, missing task results or accuracy metrics exit 2. Invalid scores and evaluation execution failures exit 2 with either threshold setting. Training retains an already saved candidate. The report records `evaluation_completed` and `failure_reason` if ForgeLM can save it.

## Supported tasks

Anything in `lm-evaluation-harness` works. Common picks:

| Task | What it measures |
|---|---|
| `hellaswag` | Commonsense completion |
| `arc_easy`, `arc_challenge` | Grade-school science |
| `truthfulqa` | Resistance to common misconceptions |
| `mmlu` | Broad multitask knowledge |
| `winogrande` | Pronoun resolution |
| `gsm8k` | Grade-school math (chain of thought) |
| `humaneval` | Code completion |

For Turkish projects, ForgeLM ships templates for `mmlu_tr` and `belebele_tr` adapted to Turkish-specific tasks.

## Accuracy floor

`min_score` defines the minimum acceptable post-training **mean** score across all listed tasks. The model is only promoted when the average accuracy meets or exceeds this value.

```yaml
evaluation:
  benchmark:
    tasks: ["hellaswag", "arc_easy"]
    min_score: 0.50                      # average accuracy floor (0.0–1.0)
```

With `min_score: null` (the default), benchmark scores do not block promotion. If some tasks return results, missing tasks or accuracy metrics do not block it either. A floor of `0.0` still requires a result and a valid accuracy metric for every requested task. If either is missing, the evaluation is incomplete and exits 2. A benchmark with no task results at all also exits 2.

:::tip
Set `min_score` slightly below your pre-training average baseline. Goal: catch *regressions*, not require improvement on every task. A model that gains 5% on the target task while losing 2% on hellaswag is usually fine; one whose average drops 15% is broken.
:::

## Pre-train baselines

To know what floor to set, you need a pre-training baseline. Use the `--benchmark-only` flag (which evaluates an existing model without training) with a config that pins the tasks + output path:

```yaml
# baseline.yaml
model:
  name_or_path: "Qwen/Qwen2.5-7B-Instruct"
lora: {}
training:
  output_dir: "checkpoints/run"
data:
  dataset_name_or_path: "data/train.jsonl"
evaluation:
  benchmark:
    tasks: ["hellaswag", "arc_easy"]
    min_score: null
    output_dir: "baselines/qwen-2.5-7b/"
```

```shell
forgelm --config baseline.yaml --benchmark-only Qwen/Qwen2.5-7B-Instruct --output-format json
```

```json
{
  "success": true,
  "model_path": "Qwen/Qwen2.5-7B-Instruct",
  "benchmark": {
    "scores": {"hellaswag": 0.61, "arc_easy": 0.75},
    "average": 0.68,
    "passed": true,
    "evaluation_completed": true
  }
}
```

With `min_score: null`, tasks without an accuracy metric are omitted from the reported mean. Invalid scores and benchmark execution failures still exit 2. Use your measured mean to choose `evaluation.benchmark.min_score` for training.

## Output artifacts

ForgeLM attempts to write the following report. If the write fails, ForgeLM logs a warning and continues without a current report. An earlier report can remain in a shared directory. Check the log for the write warning or use a separate output directory for each run.

```text
checkpoints/run/benchmark/
└── benchmark_results.json             ← per-task scores + overall pass/fail
```

`evaluation.benchmark.output_dir` sets the report directory in both modes. Training defaults to `<training.output_dir>/benchmark/`. `--benchmark-only` defaults to `benchmark/` under the parent of its model argument. This example writes `baselines/qwen-2.5-7b/benchmark_results.json`.

`benchmark_results.json` structure:

```json
{
  "tasks": ["hellaswag", "arc_easy"],
  "scores": {
    "hellaswag": 0.617,
    "arc_easy": 0.42
  },
  "average_score": 0.5185,
  "passed": false,
  "evaluation_completed": true,
  "failure_reason": "Average benchmark score (0.5185) is below minimum threshold (0.5600).",
  "num_fewshot": 0,
  "limit": null
}
```

CI pipelines parse `passed` (bool) and `average_score` (the single `min_score` floor is checked against the mean across all tasks, not per task). See [Auto-Revert](#/evaluation/auto-revert) for the gating logic.

## Configuration parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `false` | Master switch. |
| `tasks` | list | `[]` | Task names from lm-eval-harness. |
| `min_score` | float | `null` | Mean accuracy floor (0.0–1.0). A measured shortfall blocks publication. |
| `num_fewshot` | int | `null` | Few-shot example count. `null` uses each task's documented default. |
| `batch_size` | string | `"auto"` | Eval batch size: `"auto"` or an integer string. |
| `limit` | int | `null` | Cap rows per task — for fast smoke tests. |
| `output_dir` | string | `null` | Where to save benchmark results JSON. Training defaults to `<training.output_dir>/benchmark/`. `--benchmark-only` defaults to `benchmark/` under the model path's parent directory. |

## Common pitfalls

:::warn
**`min_score` above pre-train baseline average.** Set `min_score` higher than the base model's mean task score and every run fails — auto-revert kicks in and you never get a checkpoint. Always start with `baseline average - margin`.
:::

:::warn
**`num_fewshot` mismatch with reported public results.** Public leaderboards report at specific shot counts (e.g. MMLU is canonically 5-shot). Use the same setting if you want results to be comparable.
:::

:::tip
**Speed up iteration with `limit`.** Setting `limit: 100` runs 100 rows per task (instead of thousands) for ~10× faster eval. Use this in dev configs; remove for production.
:::

## See also

- [Auto-Revert](#/evaluation/auto-revert) — what happens when `min_score` is not met.
- [LLM-as-Judge](#/evaluation/judge) — qualitative eval beyond benchmarks.
- [Trend Tracking](#/evaluation/trend-tracking) — comparing scores across runs.
