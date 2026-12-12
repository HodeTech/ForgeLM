---
title: Auto-Revert
description: With auto-revert enabled, a measured gate failure triggers candidate deletion and exit code 3.
---

# Auto-Revert

A measured gate breach blocks publication and exits with code 3. When `evaluation.auto_revert` is enabled, ForgeLM attempts to delete the current candidate. A benchmark, safety or judge evaluation without a usable verdict exits with code 2 and retains the candidate.

:::warn
**Auto-revert deletes the current candidate.** ForgeLM writes candidate weights to a run-specific staging directory. Publication follows successful evaluation and any required human approval. Auto-revert preserves the previous published model.
:::

## Decision flow

```mermaid
flowchart TD
    Start[Training complete]
    Check{Loss, benchmark,<br/>safety and judge gates}
    Enabled{auto_revert: true?}
    OK([Continue to approval or completion])
    Kept([Keep the candidate<br/>exit 3])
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

Classifier load failures and other unavailable safety verdicts keep the unpublished candidate and stop training with exit 2. See the safety report for details.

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
4. On failed deletion, ForgeLM writes `model.revert_failed`, sends `training.failure`, and reports a remaining directory in `cleanup_path`.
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
- name: Train and evaluate
  run: forgelm --config configs/run.yaml
  # 0: published, 2: evaluation incomplete, 3: measured gate failure
```

CI failures from exit 3 are *expected* — they mean the gate caught a regression. Don't suppress them; investigate.

## Common pitfalls

:::warn
**Confusing retention with approval.** A failed gate blocks publication even when candidate deletion is disabled.
:::

:::warn
**Reusing a reverted candidate.** A successful revert removes the candidate directory. A previously published model stays at its publication path, and `checkpoint-*` directories can remain under `training.output_dir`. Back up any checkpoints you need. Remove the remaining checkpoint directories yourself if they should not persist.
:::

:::warn
**Locate the retained candidate.** Exit 2 for an incomplete evaluation reports weights already saved in `staging_path`. Exit 3 includes that path only if the candidate was retained. Check `cleanup_path` for remnants after failed deletion. `awaiting_approval: false` means the run has no approval request.
:::

:::tip
**Test auto-revert by sabotaging.** During CI setup, intentionally lower a floor to a value you know your model will fail. Confirm auto-revert fires, the webhook posts, and the incident record is written. Better to discover problems with the safety net while you're testing it than during a real regression.
:::

## See also

- [Benchmark Integration](#/evaluation/benchmarks) — defines floor thresholds.
- [Llama Guard Safety](#/evaluation/safety) — defines safety thresholds.
- [Webhooks](#/operations/webhooks) — notify on revert.
- [Audit Log](#/compliance/audit-log) — where revert events get recorded.
