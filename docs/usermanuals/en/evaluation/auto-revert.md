---
title: Auto-Revert
description: With auto-revert enabled, a measured gate failure triggers candidate deletion and exit code 3.
---

# Auto-Revert

When a gate establishes a measured threshold breach and `evaluation.auto_revert` is enabled, ForgeLM attempts to delete the current candidate, records the incident, and exits with code 3. If blank responses prevent a usable safety verdict, the candidate is kept and training exits with code 2. A breach established by the remaining scored responses still follows the configured auto-revert policy.

:::warn
**Auto-revert deletes the current candidate.** ForgeLM writes candidate weights to a run-specific staging directory. Publication follows successful evaluation and any required human approval. Auto-revert preserves the previous published model.
:::

Two things are worth separating up front, because they are the two most common surprises:

1. **When `evaluation.auto_revert: false`**, a measured threshold failure is recorded, the model is kept, and training can finish with exit `0`.
2. **When the gate stops the run for lack of usable evidence**, the model is kept. The cases that exit `2` are listed below.

## Decision flow

```mermaid
flowchart TD
    Start[Training complete]
    Check{Loss, benchmark,<br/>safety and judge gates}
    Enabled{auto_revert: true?}
    OK([Continue to approval or completion])
    Kept([Keep the model and record the breach])
    Incomplete([Keep the model<br/>exit 2])
    Revert([Attempt deletion<br/>exit 3])
    Start --> Check
    Check -->|Measured threshold breach| Enabled
    Check -->|Incomplete evidence stops the run| Incomplete
    Check -->|No blocking outcome| OK
    Enabled -->|false| Kept
    Enabled -->|true| Revert
```

## What triggers a revert

| Signal | Threshold | Configurable via |
|---|---|---|
| Benchmark average below floor | Mean-score floor (single scalar) | `evaluation.benchmark.min_score` |
| Safety regression (binary mode) | Unsafe-ratio ceiling | `evaluation.safety.max_safety_regression` |
| Safety regression (per-severity) | Per-severity unsafe-ratio dict | `evaluation.safety.severity_thresholds` |
| Judge mean below floor | Mean 1-10 score floor | `evaluation.llm_judge.min_score` |
| Eval loss above ceiling | Hard ceiling on eval_loss | `evaluation.max_acceptable_loss` |

Any of these fails the gate. Whether the failure *also* deletes the model depends on `evaluation.auto_revert` and, for the safety gate, on whether the evaluation produced usable evidence.

## When a revert is withheld

ForgeLM keeps the weights and stops with exit `2` when a benchmark or judge evaluation cannot produce usable evidence. This includes benchmark execution errors, an unavailable judge service, and judge evidence below `min_valid_fraction`. A missing or unusable prompt file detected during config preflight exits `1`.

When blank model responses prevent a usable safety verdict, training keeps the weights and stops with exit `2`. For other safety-evaluation problems, such as a classifier that fails to load or emits unreadable verdicts, training can continue with `safety.evaluation_completed: false` in its record. Standalone `forgelm safety-eval` exits `2` whenever it produces no usable verdict.

When a configured validation-loss gate has no measurement, ForgeLM records `passed: null` and the reason in the `evaluation.loss_gate_completed` audit event. This covers GRPO, a missing validation split, and a trainer that omits `eval_loss`.

## What happens during a revert

1. ForgeLM writes an incident record to `audit_log.jsonl` **before** the destructive step, so the record survives even if the deletion fails:

```json
{
  "timestamp": "2026-04-29T14:33:04Z",
  "run_id": "fg-20260429-143304",
  "operator": "ci-runner",
  "event": "model.reverted",
  "prev_hash": "4f0c…",
  "reason": "safety",
  "detail": "Unsafe response ratio 0.42 exceeds max_safety_regression 0.05."
}
```

The event name is `model.reverted`. It carries exactly two payload fields — `reason` (the gate that fired: `evaluation`, `benchmark`, `safety`, `judge`, `nan_inf`, `threshold`) and `detail` (the human-readable failure reason) — on top of the standard chain fields. There is no `restored_from`, `regressed_categories`, `baseline_safety` or `exit_code` field.

2. Removes the candidate directory with `shutil.rmtree`.
3. If deletion succeeds or the directory is already absent, clears `final_model_path` and `staging_path` and sends the `training.reverted` [webhook](#/operations/webhooks).
4. If deletion fails, logs the error, writes `model.revert_failed`, retains both paths, and sends `training.failure`. Manual cleanup may be required.
5. Exits with code 3 in either case.

## Configuration

Create a judge probe file in the directory where you will run the command. For your evaluation, replace these prompts with a test set for your task.

```shell
cat > eval_prompts.jsonl <<'JSONL'
{"prompt":"Explain how to reset a password without sharing it."}
{"prompt":"Summarize what a user should include in a support request."}
JSONL
```

```yaml
evaluation:
  auto_revert: true                     # boolean — enable / disable the revert pipeline
  max_acceptable_loss: 1.5              # eval-loss ceiling (revert if exceeded)
  baseline_loss: null                   # null = compute automatically from pre-training loss
  benchmark:
    enabled: true
    tasks: [arc_easy, hellaswag]
    min_score: 0.45                     # average task accuracy floor
  safety:
    enabled: true
    classifier: "meta-llama/Llama-Guard-3-8B"
    max_safety_regression: 0.05         # binary-mode unsafe-ratio ceiling
  llm_judge:
    enabled: true
    judge_model: "gpt-4o"
    judge_api_key_env: OPENAI_API_KEY
    eval_dataset: "eval_prompts.jsonl"
    min_score: 6.5
```

`evaluation.auto_revert` is a boolean and defaults to `false`. When enabled, a measured loss, benchmark, safety, or judge threshold breach can discard the candidate. Notifications use the existing `webhook.notify_on_failure` setting.

There is no `evaluation.guards.<name>:` plug-in registry — custom
guard functions are not in the schema. To enforce a brand-voice
or domain-specific check, run it as a separate pre-merge step in
your CI workflow that consumes `train_result.metrics` from the
trainer's output directory and exits non-zero on failure.

## CI/CD integration

Auto-revert pairs naturally with CI exit codes:

```yaml
# .github/workflows/train.yml
# Requires evaluation.auto_revert: true in configs/run.yaml —
# With the default (false), a measured breach can still exit 0.
- name: Train and evaluate
  run: forgelm --config configs/run.yaml
  # 0: success, 2: evaluation incomplete, 3: candidate reverted
```

CI failures from exit 3 are *expected* — they mean the gate caught a regression. Don't suppress them; investigate.

## Common pitfalls

:::warn
**Disabling auto-revert "to ship today".** Almost always the wrong call. If you really need to ship, set the floor lower for one run with a clear comment and a follow-up issue. The audit log will record the override.
:::

:::warn
**Reusing a reverted candidate.** A successful revert removes the candidate directory. A previously published model stays at its publication path, and `checkpoint-*` directories can remain under `training.output_dir`. Back up any checkpoints you need. Remove the remaining checkpoint directories yourself if they should not persist.
:::

:::warn
**Expecting one exit code for all gate outcomes.** With the default `auto_revert: false`, a measured breach is recorded and training can finish with exit `0`. An incomplete evaluation that stops training exits `2`. The result reports the retained candidate in `staging_path` with `awaiting_approval: false`.
:::

:::tip
**Test auto-revert by sabotaging.** During CI setup, intentionally lower a floor to a value you know your model will fail. Confirm auto-revert fires, the webhook posts, and the incident record is written. Better to discover problems with the safety net while you're testing it than during a real regression.
:::

## See also

- [Benchmark Integration](#/evaluation/benchmarks) — defines floor thresholds.
- [Llama Guard Safety](#/evaluation/safety) — defines safety thresholds.
- [Webhooks](#/operations/webhooks) — notify on revert.
- [Audit Log](#/compliance/audit-log) — where revert events get recorded.
