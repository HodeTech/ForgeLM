---
title: Experiment Tracking
description: W&B, MLflow, and TensorBoard integration via the report_to setting.
---

# Experiment Tracking

Set `training.report_to` to one of `tensorboard` (default), `wandb`, `mlflow` or `none`.

## Quick example

```yaml
training:
  trainer_type: "sft"
  report_to: "wandb"                     # single value: tensorboard | wandb | mlflow | none
  run_name: "customer-support-v1.2.0"    # optional; auto-generated when None
```

Trainer callbacks report metrics at logging and evaluation intervals. Check the backend for the metric names and cadence.

## Supported backends

### Weights & Biases (W&B)

```yaml
training:
  report_to: "wandb"
```

Configuration via environment variables (no nested YAML block):

- `WANDB_API_KEY` — auth token (or run `wandb login` once on the training host).
- `WANDB_PROJECT` — project name.
- `WANDB_ENTITY` — team / org slug.
- `WANDB_LOG_MODEL` — use `checkpoint` for checkpoint uploads or `end` for the final model.

Install `pip install 'forgelm[tracking]'`. With online training enabled, `WANDB_MODE=offline` keeps W&B logs local for later sync.

### MLflow

```yaml
training:
  report_to: "mlflow"
```

Configuration via environment variables:

- `MLFLOW_TRACKING_URI` — server URL (e.g. `http://mlflow.internal:5000`).
- `MLFLOW_EXPERIMENT_NAME` — experiment name.
- `MLFLOW_TRACKING_USERNAME` / `MLFLOW_TRACKING_PASSWORD` (or `MLFLOW_TRACKING_TOKEN`).

Install `pip install 'forgelm[tracking-mlflow]'`. Set the tracking URI explicitly, for example `sqlite:///mlflow.db` for a local database or the URL of a tracking server. [MLflow 3.7 and later](https://mlflow.org/docs/latest/self-hosting/) default to SQLite for new stores. ForgeLM does not manage the database or run an MLflow server.

[MLflow usage tracking](https://mlflow.org/docs/latest/community/usage-tracking/) has its own controls from 3.2 onward. Set `MLFLOW_DISABLE_TELEMETRY=true` or `DO_NOT_TRACK=true` before starting the client and server. The Hugging Face setting only covers Hugging Face clients.

### TensorBoard

```yaml
training:
  report_to: "tensorboard"
```

TensorBoard ships as a core dependency and writes local logs.

### Disconnected training

Training with `--offline` or `model.offline: true` skips webhook delivery and rejects enabled API judges, API teachers, W&B and MLflow with exit code `1`. The root setting applies to every pipeline stage. Select `none` or `tensorboard` even if a tracker is configured for local storage.

## Run naming

```yaml
training:
  run_name: "customer-support-v1-2"     # plain string; null = auto-generated
```

`training.run_name` is the only ForgeLM-side run-naming knob. There is no `training.tags:` list and no `training.notes:` field — set tags / notes / artifact-upload / artifact-type via the **backend's own environment variables** before invoking the trainer:

```bash
# W&B
export WANDB_TAGS="dpo,qlora,tr,v1.2"
export WANDB_NOTES="Increased dpo_beta from 0.1 to 0.15"
export WANDB_LOG_MODEL="checkpoint"   # or "end" — controls artifact upload

# MLflow
export MLFLOW_TAGS='{"trainer":"dpo","quantization":"qlora"}'
```

## Artifact management

ForgeLM does **not** expose a `training.wandb:` or `training.mlflow:` sub-block. Artifact upload is configured via backend environment variables (`WANDB_LOG_MODEL`, `MLFLOW_TRACKING_URI` + per-run logging APIs in your launch wrapper) — the same convention HF Transformers' `Trainer` follows.

For very large checkpoints, prefer model registries (HuggingFace Hub) over W&B/MLflow artifact stores. Their free tiers cap at smallish sizes.

## Comparing runs

Compare runs by name in W&B, MLflow or TensorBoard. Keep evaluation results separately for any metrics the trainer callback does not export.

## Common pitfalls

:::warn
Supply W&B and MLflow credentials through the client environment. Keep them out of YAML.
:::

:::warn
An unreachable tracker can interrupt training. Check connectivity before the run.
:::

:::tip
`training.report_to` accepts one destination. Use the selected backend to forward metrics to other services.
:::

## See also

- [Configuration Reference](#/reference/configuration) — full `report_to` and per-backend settings.
- [JSON Output Mode](#/operations/cicd) — for piping logs into your own tracking.
