---
title: Air-Gap Operation
description: Train and evaluate without internet — pre-cache everything, run in isolated networks.
---

# Air-Gap Operation

Before disconnecting, cache the resources needed by the run and select local alternatives for services that require a network connection.

## What needs to be online (one-time)

Before going air-gapped, pre-cache:

| Resource | Where to cache |
|---|---|
| Base model | `$HF_HUB_CACHE` |
| Tokeniser | (same — bundled with model) |
| Llama Guard | `$HF_HUB_CACHE` |
| `lm-evaluation-harness` task datasets | `$HF_DATASETS_CACHE` |
| Python packages (`forgelm` + extras) | local pip wheel cache |

Pre-cache from a connected machine:

```shell
$ export HF_HUB_CACHE="$(pwd)/airgap-bundle/huggingface/hub"
$ export HF_DATASETS_CACHE="$(pwd)/airgap-bundle/huggingface/datasets"
$ forgelm cache-models \
    --model "Qwen/Qwen2.5-7B-Instruct" \
    --safety "meta-llama/Llama-Guard-3-8B" \
    --output "$HF_HUB_CACHE"

$ forgelm cache-tasks \
    --tasks hellaswag,arc_easy,truthfulqa,mmlu \
    --output "$HF_DATASETS_CACHE"
```

Copy local training files separately. For a Hub dataset, run
`python3 -c 'from datasets import load_dataset; load_dataset("org/corpus")'` with your dataset ID in the same connected shell.
`cache-tasks` prepares only the selected evaluation tasks. Transfer `airgap-bundle/` to the offline host,
preserving subdirectories and symlinks. Run the following commands from its parent directory.

## On the air-gapped host

Set these variables before starting Python so Hugging Face clients use the local cache from the first import.

```shell
$ export HF_HOME="$(pwd)/airgap-bundle/huggingface"
$ export HF_HUB_CACHE="$HF_HOME/hub"
$ export HF_DATASETS_CACHE="$HF_HOME/datasets"
$ export TRANSFORMERS_OFFLINE=1
$ export HF_HUB_OFFLINE=1
$ export HF_DATASETS_OFFLINE=1
$ export HF_HUB_DISABLE_TELEMETRY=1

$ forgelm --config configs/run.yaml --offline
```

Training with `--offline` or `model.offline: true` skips webhook delivery and rejects enabled API judges, API teachers, W&B and MLflow with exit code `1`. The root setting applies to every pipeline stage. The CLI sets Hugging Face offline flags. Pre-cache every dependency and enforce network isolation on the host, including for custom code.

When only a stage is offline, it uses its effective tracker and judge settings. Synthetic generation runs separately at the root, so an online root’s API teacher is omitted from offline stages.

## `--offline` scope and disconnected-run preparation

| Subsystem | Flag effect or required operator preparation |
|---|---|
| HuggingFace Hub downloads | `--offline` sets the HF offline flags; pre-cache the required artifacts. |
| W&B / MLflow | Select `training.report_to: none` or `tensorboard`. Even a local MLflow URI is rejected. |
| Judges / teachers | Omit `judge_api_key_env` and use a local judge. Select a `local` or `file` teacher. |
| Webhook | No delivery, even with `allow_private_destinations: true`. |
| pip install (during runtime) | Install required dependencies before disconnecting; `--offline` does not control pip. |
| Telemetry | The CLI defaults `HF_HUB_DISABLE_TELEMETRY` to `1` and respects explicit values. Library callers must set it before importing Hugging Face packages. Other clients have their own settings. |

## Local synthetic data

If you need synthetic data generation in air-gap, use a local teacher:

```yaml
synthetic:
  enabled: true
  teacher_model: "Qwen/Qwen2.5-72B-Instruct"  # HF Hub id — must be cached
  teacher_backend: "local"
  seed_prompts: ["Explain how to return an order."]
```

Set `teacher_model` and `teacher_backend` directly under `synthetic`. Cache the model before disconnecting.

## Local LLM-as-judge

```yaml
evaluation:
  llm_judge:
    enabled: true
    judge_model: "Qwen/Qwen2.5-72B-Instruct"
    eval_dataset: "eval_prompts.jsonl"
```

Keep the evaluation prompts and the model on the host. See [LLM-as-Judge](#/evaluation/judge).

## Evaluation in air-gap

`lm-evaluation-harness` typically downloads task definitions and datasets at runtime. Pre-cache them:

```shell
$ forgelm cache-tasks --tasks hellaswag,arc_easy,truthfulqa,mmlu
```

There is no `evaluation.benchmark.tasks_dir` (or any other) YAML field to point at the cache — `forgelm cache-tasks` resolves the same `HF_DATASETS_CACHE` (falling back to `HF_HOME/datasets`) environment variable that `lm-evaluation-harness`'s underlying `datasets` library reads at eval time. Set the environment variables from ["On the air-gapped host"](#on-the-air-gapped-host) above (`HF_HOME`, `HF_DATASETS_OFFLINE=1`) before running `--benchmark-only` and the cache is picked up automatically — no config block needed.

## Verifying air-gap mode

```shell
$ forgelm doctor --offline
forgelm doctor — environment check

  [✓ pass] python.version          Python 3.11.4 (CPython).
  [✓ pass] torch.cuda              torch 2.7.0 with CUDA 12.6.
  [✓ pass] gpu.inventory           1 GPU(s) — GPU0: NVIDIA A100 (80.0 GiB).
  [✓ pass] extras.qlora            Installed (module bitsandbytes, purpose: 4-bit / 8-bit QLoRA training).
  [✓ pass] extras.eval             Installed (module lm_eval, purpose: lm-evaluation-harness benchmark scoring).
  [! warn] extras.tracking         Optional extra missing — install with: pip install 'forgelm[tracking]' (purpose: Weights & Biases experiment tracking).
  [✓ pass] hf_hub.offline_cache    HF cache at /opt/airgap/huggingface/hub: 3.4 GiB across 47 file(s). HF_HUB_OFFLINE=1.
  [✓ pass] disk.workspace          Workspace /opt/airgap — 412.0 GiB free of 500.0 GiB.
  [! warn] operator.identity       FORGELM_OPERATOR not set; audit events will fall back to 'airgap-op@nodeA'. Pin FORGELM_OPERATOR=<id> for CI / pipeline runs.

Summary: 7 pass, 2 warn, 0 fail.
```

If `forgelm doctor --offline` reports anything as `fail`, fix that *before* the air-gapped operator wastes their time. The HF cache scan honours `HF_HUB_CACHE` first, then `HF_HOME/hub`, then the default `~/.cache/huggingface/hub` — point `HF_HUB_CACHE` at your bundled cache to make the scan deterministic.

## Bundle size estimate

For a typical fine-tuning project:

| Resource | Approx size |
|---|---|
| Base model (7B) in safetensors | 14 GB |
| Llama Guard 3 8B | 16 GB |
| Tokeniser + config | <100 MB |
| Eval task definitions + cached datasets | 500 MB - 2 GB |
| Python wheels (forgelm + extras) | 1-2 GB |
| **Total** | **~32-34 GB** |

Plan storage accordingly.

## Common pitfalls

:::warn
**Forgetting to set the environment variables.** Without `HF_HUB_OFFLINE=1`, HuggingFace libraries silently try to phone home and fall back to local cache. The fall-back works fine but you've now made an outbound connection — a compliance violation in some environments.
:::

:::warn
**Using `--offline` without pre-caching.** Training will fail at the first model load. Run `forgelm doctor --offline` before kicking off training to catch missing resources upfront.
:::

:::tip
**Build a CI image with everything pre-cached.** For air-gapped CI, package the pre-cached bundle into a Docker image. Every CI run starts from the cached state. See [Docker](#/operations/docker).
:::

## See also

- [Docker](#/operations/docker) — building images with pre-cached models.
- [Installation](#/getting-started/installation) — base install.
- [LLM-as-Judge](#/evaluation/judge) — local judge models.
