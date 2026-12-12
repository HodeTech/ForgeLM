# Human Approval Gate Guide (`forgelm approve` / `reject` / `approvals`)

> **EU AI Act Article 14** requires high-risk AI systems to permit
> effective human oversight throughout their lifecycle. ForgeLM
> implements this as a config-driven gate that pauses model promotion
> until a human reviewer signs an `approve` or `reject` decision into
> the tamper-evident audit chain.

This guide is the deployer-facing walkthrough: what the gate looks like end-to-end, how to wire CI around it, and how to verify the gate's audit evidence. The shorter [`docs/usermanuals/en/compliance/human-oversight.md`](../usermanuals/en/compliance/human-oversight.md) is the operator quick-reference; this guide is the deeper companion that pairs with [`iso_soc2_deployer_guide.md`](iso_soc2_deployer_guide.md).

## What the gate does (and does not)

**Does:**

- Pauses the pipeline after evaluation succeeds, before model promotion (`final_model.staging/` exists; `final_model/` does not).
- Exits with code 4 (`EXIT_AWAITING_APPROVAL`) so a CI job recognises the pause without treating it as a failure.
- Emits `human_approval.required` to `audit_log.jsonl` carrying the `run_id`, the staged metrics, and the staging path.
- Records the human's terminal decision (`granted` / `rejected`) on the same chain via `forgelm approve` or `forgelm reject` — including the approver identity and an optional reviewer comment.
- Fires a webhook (`notify_awaiting_approval`) when the gate opens, so the reviewer is paged.

**Does not:**

- Promote the model on its own. Without a `granted` event the model never moves out of `final_model.staging/`.
- Verify the reviewer is human. ForgeLM trusts whatever string `FORGELM_OPERATOR` is set to; it is the deployer's IdP / SSO substrate that authenticates the human (see §6 below).
- Enforce segregation of duties. The trainer's `FORGELM_OPERATOR` and the approver's `FORGELM_OPERATOR` MUST differ (ISO 27001:2022 A.5.3, SOC 2 CC1.5), but ForgeLM only records both. The audit chain lets the deployer detect violations after the fact (§6).

## End-to-end flow

```mermaid
sequenceDiagram
    participant CI as CI runner
    participant Train as forgelm (training)
    participant Audit as audit_log.jsonl
    participant Hook as Webhook
    participant Reviewer as Human reviewer
    participant Disk as final_model.staging/

    CI->>Train: forgelm --config run.yaml
    Train->>Train: SFT + eval pass
    Train->>Disk: write final_model.staging.<run_id>/
    Train->>Audit: append human_approval.required
    Train->>Hook: notify_awaiting_approval
    Train->>CI: exit 4 (EXIT_AWAITING_APPROVAL)
    Hook-->>Reviewer: page the on-call
    Reviewer->>Reviewer: forgelm approvals --show <run_id>
    Reviewer->>Train: forgelm approve <run_id> --output-dir … --comment "…"
    Train->>Disk: rename .staging/ → final_model/
    Train->>Audit: append human_approval.granted
    Train->>Hook: notify_success
```

The same shape for rejection: `forgelm reject` records `human_approval.rejected` and fires `notify_failure`; the staging directory is preserved on disk for forensic review and is cleaned up later via `forgelm purge --run-id <id> --kind staging`.

## 1. Enable the gate

```yaml
evaluation:
  require_human_approval: true
```

The gate opens after evaluation permits publication. A measured threshold breach stops training with exit 3. An incomplete benchmark, safety or judge verdict stops training with exit 2. Missing validation loss records `passed: null` and allows the remaining gates to run.

## 2. Configure the trainer's CI runner

Set `OUTPUT_DIR` to the value of `training.output_dir` in the run configuration, such as `./outputs/run42`. Use this directory for the commands below.

The CI runner that runs `forgelm` MUST set `FORGELM_OPERATOR` to a machine-readable identity (per [`../qms/access_control.md`](../qms/access_control.md) §3.2):

```yaml
# .github/workflows/train.yml
env:
  FORGELM_OPERATOR: gha:${{ github.repository }}:${{ github.workflow }}:run-${{ github.run_id }}
  FORGELM_AUDIT_SECRET: ${{ secrets.FORGELM_AUDIT_SECRET }}
steps:
  - id: train
    shell: bash
    run: |
      code=0
      forgelm --config run.yaml || code=$?
      printf 'exit_code=%s\n' "$code" >> "$GITHUB_OUTPUT"
      if [ "$code" -ne 0 ] && [ "$code" -ne 4 ]; then
        exit "$code"
      fi
  - if: ${{ steps.train.outputs.exit_code == '4' }}
    run: echo "::notice::Run paused awaiting human approval"
```

The train step writes the original code to `steps.train.outputs.exit_code`. CI accepts codes 0 and 4. Deployment requires exit 0 or a recorded approval and published model for this run.

## 3. Page the reviewer

Two complementary mechanisms:

**Webhook (push).** Set `webhook.url_env: SLACK_WEBHOOK_URL` in the run config. The trainer fires `notify_awaiting_approval` with the run id and metrics summary; Slack/Teams routes it to your on-call rotation. See [`../qms/access_control.md`](../qms/access_control.md) §7 for webhook secret hygiene.

**Discovery (pull).** A scheduled CI job runs:

```bash
set -euo pipefail
: "${OUTPUT_DIR:?Set OUTPUT_DIR to the reviewed training run directory}"
forgelm approvals --pending --output-dir "$OUTPUT_DIR" --output-format json |
  jq -r '.pending[] | select((.age_seconds | type) == "number" and .age_seconds > 86400) |
         "::warning::\(.run_id) pending >24h"'
```

Use both: the webhook catches the moment the gate opens; the polling check catches the moment a notification was missed.

## 4. The reviewer's flow

The reviewer pulls the audit context first, then signs the decision:

```bash
# 1. Read the request — operator, metrics, staging path.
forgelm approvals --show fg-abc123def456 --output-dir "$OUTPUT_DIR"

# 2. (Optional) inspect the staged model files.
ls -la "$OUTPUT_DIR/final_model.staging.fg-abc123def456/"

# 3. Sign the decision under the reviewer's own identity.
FORGELM_OPERATOR="alice@acme.example" \
    forgelm approve fg-abc123def456 \
        --output-dir "$OUTPUT_DIR" \
        --comment "Reviewed eval report; S5 max 0.04 acceptable. Ticket #4711."
```

`approve` and `reject` take a **positional `run_id`** (NOT `--run-id`). The `--comment` text is recorded in the chain — auditors will read it.

A reviewer who decides to reject:

```bash
FORGELM_OPERATOR="alice@acme.example" \
    forgelm reject fg-abc123def456 \
        --output-dir "$OUTPUT_DIR" \
        --comment "Bias regression on eval/balanced-bias above 0.08; ticket #4712."
```

`reject` does NOT delete the staging directory. The artefacts stay on disk for forensic review; the operator cleans them up later via `forgelm purge --run-id <id> --kind staging` (see [`gdpr_erasure.md`](gdpr_erasure.md)).

## 5. What the audit chain shows

When compliance files are exported, the trainer writes `compliance.artifacts_exported` before requesting approval. `human_approval.required` identifies the staged candidate. `approve` records promotion in `human_approval.granted` and returns `final_model_path` in its JSON output. Approval refuses an existing publication directory.

```jsonl
{"event":"compliance.artifacts_exported","run_id":"fg-abc123def456","operator":"ci-runner","output_dir":"outputs/run42/final_model.staging.fg-abc123def456/compliance","files":["compliance_report.json"],"governance_ok":true}
{"event":"human_approval.required","run_id":"fg-abc123def456","operator":"ci-runner","gate":"final_model","reason":"require_human_approval=true","staging_path":"outputs/run42/final_model.staging.fg-abc123def456","metrics":{"eval_loss":0.42}}
{"event":"human_approval.granted","run_id":"fg-abc123def456","operator":"reviewer","gate":"final_model","approver":"reviewer","comment":"Reviewed eval report","promote_strategy":"rename"}
```

Each line carries a `prev_hash` linking it to the previous one (SHA-256), and an `_hmac` when `FORGELM_AUDIT_SECRET` is set. `forgelm verify-audit "$OUTPUT_DIR/audit_log.jsonl" --require-hmac` validates the full chain — a re-signed line with a forged operator id breaks verification.

## 6. Segregation of duties (Article 14 + ISO A.5.3 + SOC 2 CC1.5)

The approver's `FORGELM_OPERATOR` MUST differ from the trainer's. ForgeLM does not enforce this — it is a deployer-side IdP control — but the audit chain records both, so a violation is detectable post-hoc.

The canonical detection cookbook lives in [`../qms/access_control.md`](../qms/access_control.md) §6. Reproduced here for convenience:

```bash
# 1. Verify the chain integrity first (positional log_path; no
#    --output-dir / --json flags exist on this subcommand by design).
forgelm verify-audit "$OUTPUT_DIR/audit_log.jsonl" --require-hmac

# 2. Single-pass jq: slurp the audit log, project trainers + approvals,
#    join in-memory.  Output: TSV rows of every approval where the
#    approver matches the run's trainer (segregation violation).
jq -rs '
    (map(select(.event == "training.started"))) as $trainers |
    map(select(.event == "human_approval.granted"))[] |
    . as $a |
    $trainers[] |
    select(.run_id == $a.run_id and .operator == $a.operator) |
    [.run_id, .operator] | @tsv
' "$OUTPUT_DIR/audit_log.jsonl"
```

Any rows printed are violations. A clean run prints nothing. The `jq -rs` form keeps operator identifiers out of any shared `/tmp/` file (which would land 0644 / world-readable on a multi-tenant host and leak the e-mail addresses some deployers set as `FORGELM_OPERATOR`).

## 7. Timeout policy

Approval timeouts are an operator policy. Schedule the polling check below to alert on requests pending for more than 24 hours.

```bash
# CI cron — escalate if any approval has been pending >24h.
set -euo pipefail
: "${OUTPUT_DIR:?Set OUTPUT_DIR to the reviewed training run directory}"
stale=$(forgelm approvals --pending --output-dir "$OUTPUT_DIR" --output-format json |
        jq '[.pending[] | select((.age_seconds | type) == "number" and .age_seconds > 86400)] | length')
if [ "$stale" -gt 0 ]; then
    printf '::warning::ForgeLM approvals overdue: %s\n' "$stale"
fi
```

Missing or unparseable timestamps produce a null age. Clock skew can produce a negative age. This check counts numeric ages greater than 86,400 seconds.

## 8. Verifying the gate's evidence

Auditors and self-reviewers walk the gate's evidence in three steps:

```bash
# 1. Chain integrity (HMAC-strict).
forgelm verify-audit "$OUTPUT_DIR/audit_log.jsonl" --require-hmac

# 2. Approval pairing — every required event has a matching terminal decision.
jq -rs '
    (map(select(.event == "human_approval.required")) | map(.run_id)) as $req |
    (map(select(.event | startswith("human_approval.")) | select(.event != "human_approval.required")) | map(.run_id)) as $dec |
    ($req - $dec) as $unmatched |
    if ($unmatched | length) == 0 then "OK: every required event has a decision."
    else "PENDING:\n" + ($unmatched | join("\n")) end
' "$OUTPUT_DIR/audit_log.jsonl"

# 3. Segregation of duties (the §6 cookbook).
```

## Common pitfalls

:::warn
**Deploying a run that exited 4.** The candidate is awaiting review. Accept exit 4 as shown above, then verify the recorded approval and published model for that run before deploying it.
:::

:::warn
**Using `--run-id` for `approve` / `reject`.** Both subcommands take a **positional** `run_id`. `--run-id` is the trainer-side flag (and the `forgelm purge --run-id` flag); approve / reject did not adopt it. Wave 4 round-1 corrected this drift in the deployer docs and `qms/access_control.md` §6 — mirror those examples.
:::

:::warn
**Sharing `FORGELM_OPERATOR` between trainer and approver.** The audit chain records both, so the violation is detectable, but it is still a violation. CI runners use a machine-readable identity (`gha:…:run-42`); reviewers use their own identity (e-mail or LDAP user). The §6 cookbook flags any overlap.
:::

:::tip
**Pre-stage the reviewer credentials.** The reviewer needs `FORGELM_OPERATOR` set when they invoke `approve` / `reject`. Bake this into the reviewer's shell profile or your IdP's environment-injection layer; do not rely on the reviewer remembering to `export` it manually.
:::

## See also

- [`../usermanuals/en/compliance/human-oversight.md`](../usermanuals/en/compliance/human-oversight.md) — the operator quick-reference companion.
- [`../usermanuals/en/compliance/human-approval-gate.md`](../usermanuals/en/compliance/human-approval-gate.md) — the deployer-facing user-manual page paired with this guide.
- [`../reference/approve_subcommand.md`](../reference/approve_subcommand.md) — per-flag, per-event reference for `approve` / `reject`.
- [`../reference/approvals_subcommand.md`](../reference/approvals_subcommand.md) — per-flag, per-event reference for `approvals`.
- [`../qms/access_control.md`](../qms/access_control.md) §6 — canonical segregation-of-duties cookbook.
- [`iso_soc2_deployer_guide.md`](iso_soc2_deployer_guide.md) §"Q5" — the auditor walkthrough that consumes the gate's evidence.
- [`gdpr_erasure.md`](gdpr_erasure.md) — sister flow for GDPR Article 15 + 17.
