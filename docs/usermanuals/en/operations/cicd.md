---
title: CI/CD Pipelines
description: Wire ForgeLM into GitHub Actions, GitLab CI, or Jenkins with predictable exit codes.
---

# CI/CD Pipelines

ForgeLM is designed to slot cleanly into a CI/CD pipeline step. Every command has a predictable exit code, every output is structured (JSON or JSONL), and every gate either passes or fails — no in-between. The same exit-code contract applies whether you launch a run from a terminal, a notebook, or an orchestrator.

## The exit-code contract

| Exit | Meaning | What CI should do |
|---|---|---|
| `0` | Success | Promote artifacts |
| `1` | Configuration error | Fail; fix YAML before retry |
| `2` | Runtime failure or incomplete evaluation | Inspect logs and evaluation evidence |
| `3` | A measured gate breach blocked publication | Investigate. Read `reverted` for the deletion outcome |
| `4` | Awaiting human approval | Hold pipeline; trigger reviewer notification |
| `5` | Wizard cancelled — no config was produced | Not an error; nothing to promote |
| `6` | Integrity failure — an artefact was read and its hash comparison disagreed | Fail loudly; page the artefact owner. Do **not** promote or retry blindly |

The public range is `0`–`6`. If your pipeline's `case` statement was written against an older 0–4 table, add branches for `5` and `6` — `6` in particular is the security-relevant one ("this artefact was modified after sign-off") and should never fall through to a generic default. See [Exit Codes](#/reference/exit-codes) for the full contract.

## GitHub Actions

A complete pipeline:

```yaml
# .github/workflows/train.yml
name: Train and evaluate

on:
  push:
    branches: [main]
    paths:
      - "configs/**"
      - "data/**.jsonl"
  workflow_dispatch:

jobs:
  audit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
      - uses: actions/setup-python@v6
        with: { python-version: "3.11" }
      - run: pip install 'forgelm[ingestion]'
      - name: Audit data
        run: |
          forgelm audit data/train.jsonl --output-format json > audit.json
          jq -e '.success == true and (.pii_severity.by_tier | .critical == 0 and .high == 0)' audit.json

  train:
    needs: audit
    runs-on: gpu-runner                    # self-hosted with CUDA
    steps:
      - uses: actions/checkout@v5
      - run: pip install forgelm
      - name: Validate config
        run: forgelm --config configs/run.yaml --dry-run
      - name: Fit-check VRAM
        run: forgelm --config configs/run.yaml --fit-check
      - name: Train
        run: forgelm --config configs/run.yaml
      - name: Upload artifacts
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: training-artifacts
          path: checkpoints/run/
```

Note the `if: always()` on artifact upload — even on failure, the audit log and partial artifacts are useful.

## GitLab CI

Set `FORGELM_AUDIT_SECRET` as one masked GitLab CI/CD variable available to both `train` and `deploy`. Training uses it to sign the audit log. Deployment uses the same value for `verify-audit --require-hmac` and approval.

The manual `deploy` job must succeed for the pipeline to succeed. It uploads the updated run directory even if a later step fails, preserving the model artefacts and approval audit entry.

Mount the same persistent directory at the same absolute path in both runners and set `FORGELM_RUN_ROOT` to that path. Use `training.output_dir: checkpoints/run`, the default `final_model_dir: final_model`, and absolute paths for local training inputs in `configs/run.yaml`. Each training job gets its own workspace on the shared mount.

A retried deployment reads the signed audit log on the shared mount. It reuses a committed grant and verifies the published model. A still-pending run follows the normal approval path. Keep the shared workspace through the retry window. Job artefacts are snapshots for review.

```yaml
# .gitlab-ci.yml
stages:
  - audit
  - train
  - deploy

audit:
  stage: audit
  image: python:3.11
  before_script:
    - apt-get update
    - apt-get install -y --no-install-recommends jq
    - pip install 'forgelm[ingestion]'
  script:
    - forgelm audit data/train.jsonl --output-format json > audit.json
    - jq -e '.success == true and (.pii_severity.by_tier | .critical == 0 and .high == 0)' audit.json

train:
  stage: train
  tags: [gpu]
  script:
    - |
      set -e
      : "${FORGELM_AUDIT_SECRET:?Set FORGELM_AUDIT_SECRET in GitLab CI/CD variables}"
      : "${FORGELM_RUN_ROOT:?Mount the shared ForgeLM run directory}"
      pip install forgelm
      workspace="$FORGELM_RUN_ROOT/$CI_PROJECT_ID/$CI_PIPELINE_ID/$CI_JOB_ID"
      mkdir -p "$workspace"
      printf '%s\n' "$CI_JOB_ID" > training-job-id.txt
      cd "$workspace"
      forgelm --config "$CI_PROJECT_DIR/configs/run.yaml" --dry-run
      forgelm --config "$CI_PROJECT_DIR/configs/run.yaml" --fit-check
      forgelm --config "$CI_PROJECT_DIR/configs/run.yaml" --output-format json > "$CI_PROJECT_DIR/training-result.json"
  allow_failure:
    exit_codes: [4]
  after_script:
    - |
      source_run="$FORGELM_RUN_ROOT/$CI_PROJECT_ID/$CI_PIPELINE_ID/$CI_JOB_ID/checkpoints/run"
      if [ -d "$source_run" ]; then
        mkdir -p training-evidence
        cp -a "$source_run" training-evidence/run
      fi
  artifacts:
    paths:
      - training-job-id.txt
      - training-result.json
      - training-evidence/run/
    when: always

deploy:
  stage: deploy
  image: python:3.11
  tags: [gpu]
  needs: [train]
  when: manual
  allow_failure: false
  resource_group: "forgelm-$CI_PIPELINE_ID"
  before_script:
    - apt-get update
    - apt-get install -y --no-install-recommends jq
    - pip install forgelm
  script:
    - |
      set -e
      : "${FORGELM_RUN_ROOT:?Mount the shared ForgeLM run directory}"
      train_job_id=$(cat training-job-id.txt)
      case "$train_job_id" in
        ''|*[!0-9]*) exit 1 ;;
      esac
      run_dir="$FORGELM_RUN_ROOT/$CI_PROJECT_ID/$CI_PIPELINE_ID/$train_job_id/checkpoints/run"
      model_path="$run_dir/final_model"
      forgelm verify-audit "$run_dir/audit_log.jsonl" --require-hmac
      jq -e '.success == true' training-result.json > /dev/null
      if jq -e '.awaiting_approval == true' training-result.json > /dev/null; then
        run_id=$(jq -er '.run_id | strings | select(length > 0)' training-result.json)
        decision=$(forgelm approvals --show "$run_id" --output-dir "$run_dir" --output-format json)
        status=$(printf '%s\n' "$decision" | jq -er --arg run_id "$run_id" \
          'select(.success == true and .run_id == $run_id and .corrupted != true) | .status')
        case "$status" in
          granted) ;;
          pending)
            pending=$(forgelm approvals --pending --output-dir "$run_dir" --output-format json)
            staging_path=$(printf '%s\n' "$pending" | jq -er --arg run_id "$run_id" \
              'select(.success == true) | [.pending[] | select(.run_id == $run_id and .staging_exists == true)]
               | select(length == 1) | .[0].staging_path | strings | select(length > 0)')
            test "$staging_path" = "$model_path.staging.$run_id"
            forgelm verify-integrity "$staging_path"
            approval=$(forgelm approve "$run_id" --output-dir "$run_dir" --output-format json)
            printf '%s\n' "$approval" | jq -e --arg run_id "$run_id" --arg path "$model_path" \
              '.success == true and .run_id == $run_id and .final_model_path == $path' > /dev/null
            ;;
          *) exit 1 ;;
        esac
      else
        jq -e --arg path "$model_path" \
          '.awaiting_approval == false and .final_model_path == $path' training-result.json > /dev/null
      fi
      forgelm verify-integrity "$model_path"
      ./scripts/promote-to-prod.sh "$model_path"
  after_script:
    - |
      train_job_id=$(cat training-job-id.txt)
      case "$train_job_id" in
        ''|*[!0-9]*) exit 1 ;;
      esac
      source_run="$FORGELM_RUN_ROOT/$CI_PROJECT_ID/$CI_PIPELINE_ID/$train_job_id/checkpoints/run"
      if [ -d "$source_run" ]; then
        mkdir -p deploy-evidence
        cp -a "$source_run" deploy-evidence/run
      fi
  artifacts:
    when: always
    paths:
      - deploy-evidence/run/
```

## Jenkins

```groovy
pipeline {
  agent any
  stages {
    stage('Audit') {
      steps {
        sh '''set -e
forgelm audit data/train.jsonl --output-format json > audit.json
jq -e '.success == true and (.pii_severity.by_tier | .critical == 0 and .high == 0)' audit.json
'''
      }
    }
    stage('Train') {
      agent { label 'gpu' }
      steps {
        sh 'forgelm --config configs/run.yaml --dry-run'
        sh 'forgelm --config configs/run.yaml --fit-check'
        sh 'forgelm --config configs/run.yaml'
      }
      post {
        always {
          archiveArtifacts artifacts: 'checkpoints/run/**'
        }
      }
    }
  }
}
```

## JSON output mode

For a single-stage training run (a config without `pipeline:`), the result envelope has a boolean `success` field:

```shell
$ forgelm --config configs/run.yaml --output-format json | jq '.success'
true
```

The JSON envelope goes to stdout; human-readable logs remain plain text on stderr.
JSON mode suppresses logs below WARNING and does not mirror log events to stdout.
See [JSON output schemas](#/reference/json-output) for every field.

Printing `.success` is not a CI gate: `jq` normally exits 0 even for `false`.
Use `PIPESTATUS` to capture ForgeLM and `jq` results separately before another command overwrites them.
Only ForgeLM exit 4 means awaiting approval; `jq` can also exit 4 on empty input.
Preserve non-zero ForgeLM exits. If ForgeLM exits 0 but JSON validation fails, this wrapper exits 1.
See [Exit Codes](#/reference/exit-codes) for the ForgeLM contract.

```bash
set -o pipefail
command_status=(0 0)
forgelm --config configs/run.yaml --output-format json \
  | jq -e '.success == true' || command_status=("${PIPESTATUS[@]}")
forgelm_status=${command_status[0]}
json_status=${command_status[1]}
if [ "$forgelm_status" -eq 4 ]; then
  printf 'Awaiting human approval\n' >&2
  exit 4
elif [ "$forgelm_status" -ne 0 ]; then
  exit "$forgelm_status"
elif [ "$json_status" -ne 0 ]; then
  printf 'JSON validation failed (jq exit %s)\n' "$json_status" >&2
  exit 1
fi
exit 0
```

A config with `pipeline:` emits a pipeline state with `final_status`, not a top-level `success`.
For a multi-stage run, require `completed`; `stopped_at_stage` and `gated_pending_approval` must not pass:

```bash
set -o pipefail
command_status=(0 0)
forgelm --config configs/pipeline.yaml --output-format json \
  | jq -e '.final_status == "completed"' || command_status=("${PIPESTATUS[@]}")
forgelm_status=${command_status[0]}
json_status=${command_status[1]}
if [ "$forgelm_status" -eq 4 ]; then
  printf 'Awaiting human approval\n' >&2
  exit 4
elif [ "$forgelm_status" -ne 0 ]; then
  exit "$forgelm_status"
elif [ "$json_status" -ne 0 ]; then
  printf 'JSON validation failed (jq exit %s)\n' "$json_status" >&2
  exit 1
fi
exit 0
```

Known limitation: training and pipeline runs can print non-JSON library output before the envelope
([#412](https://github.com/HodeTech/ForgeLM/issues/412)). The examples require clean JSON stdout;
a JSON parse error must fail the CI step.

## Caching models

Model downloads are the slowest part of a fresh CI run. Cache them:

```yaml
# GitHub Actions
- uses: actions/cache@v4
  with:
    path: ~/.cache/huggingface
    key: hf-${{ runner.os }}-${{ hashFiles('configs/**.yaml') }}
```

For multi-runner setups, point the cache at shared storage (S3, NFS) so all runners share it.

## Concurrency control

Most projects run training serially, not in parallel — multiple concurrent jobs on the same GPU lead to OOM. Use concurrency:

```yaml
# GitHub Actions
concurrency:
  group: training-${{ github.ref }}
  cancel-in-progress: false              # don't cancel; queue
```

## Self-hosted GPU runners

For GitHub Actions with self-hosted GPUs:

1. Install the GitHub runner on the GPU host.
2. Tag it: `self-hosted, linux, x64, gpu`.
3. Reference in your job: `runs-on: [self-hosted, gpu]`.

ForgeLM ships a `Dockerfile.runner` reference for setting up the runner with CUDA, Python, and pre-installed extras.

## Common pitfalls

:::warn
**Suppressing exit codes.** `forgelm ... || true` defeats the entire purpose of the gate contract. If you genuinely need to keep going, branch on the exit code instead.
:::

:::warn
**Running audit and train on the same runner.** Audit is CPU-only; training needs a GPU. Run audit on a cheap runner first, then train on the GPU runner only if audit passes. Saves GPU time when data has bugs.
:::

:::warn
**No artifact upload on failure.** When a run fails, the audit log is the most valuable evidence. Always set `if: always()` (GitHub) / `when: always` (GitLab) on artifact uploads.
:::

:::tip
For overnight training runs, configure auto-revert + Slack webhook. You'll either wake up to a promoted model or a clear incident report — never a "dunno, broke at 3am" mystery.
:::

## See also

- [Exit Codes](#/reference/exit-codes) — the contract CI relies on.
- [Webhooks](#/operations/webhooks) — Slack/Teams notifications.
- [Auto-Revert](#/evaluation/auto-revert) — what triggers exit 3.
