---
title: Supply Chain
description: Operator surface for ForgeLM's SBOM + pip-audit + bandit pipeline — what runs nightly, what runs per-tag, where to fetch artefacts.
---

# Supply Chain

Use the release SBOM for the base wheel and the nightly checks for dependency and source scans.

## What runs when

| Trigger | Tool | Result | Failure policy |
|---|---|---|---|
| Release tag (`v*`) | `tools/generate_sbom.py` | One GitHub Release asset per matrix cell | Missing reports fail generation or attachment |
| Nightly 03:00 UTC | `pip-audit` (via `tools/check_pip_audit.py`) | PyPI vulnerability-data scan against installed deps | HIGH/CRITICAL or UNKNOWN severity → exit 1 + GitHub issue; MEDIUM → `::warning::`; LOW → silent |
| Nightly 03:00 UTC + CI | `bandit` (via `tools/check_bandit.py`) | Static security scan of `forgelm/` (excludes `tests/`) | HIGH → exit 1; MEDIUM → `::warning::`; LOW → silent |

## Where to get the SBOM

The release workflow builds a CycloneDX 1.5 inventory for each of 12 OS and Python combinations.
Each job installs the base wheel in a clean virtual environment. The pip installation report records
the resolved runtime dependencies before extras and test tools are installed. After PyPI publication,
`release-sboms` attaches the complete set to the GitHub Release.

ForgeLM appears once in `metadata.component`. The flat `components` list contains package URLs and
versions. Archive SHA-256 digests and declared licenses are included when available. Missing or
ambiguous license data needs manual review. Model weights, datasets and the dependency graph
are outside this inventory.

```bash
# Set TAG to a release published with the runtime inventory workflow.
gh release download "$TAG" --repo HodeTech/ForgeLM --pattern 'sbom-*.json' --dir "$TAG"
file="$TAG/sbom-ubuntu-latest-py3.11.json"
jq '.metadata.component, .components[]' "$file"
```

[Dependency-Track upload](https://docs.dependencytrack.org/usage/cicd/) uses a multipart form.

```bash
# Use an existing Dependency-Track project UUID.
curl --fail-with-body -H "X-Api-Key: $DT_KEY" \
  -F "project=$DT_PROJECT_UUID" -F "bom=@$file" \
  "$DT_URL/api/v1/bom"
```

Before `v0.5.5` the release workflow produced no SBOM.
Tags from `v0.5.5` through `v0.11.1` used temporary Actions artifacts with the runner's full package list,
including test tools. These can only be downloaded while retained (normally 90 days). If an artifact
has expired, record the evidence gap. A fresh install can resolve different versions.

```bash
# For v0.5.5 through v0.11.1, find the successful run and set RUN_ID to its databaseId.
gh run list --repo HodeTech/ForgeLM --workflow publish.yml --branch "$TAG" --status success --json databaseId,createdAt
gh run download "$RUN_ID" --repo HodeTech/ForgeLM --name sbom-ubuntu-latest-py3.11 --dir "$TAG"
```

A fixed install report and platform produce stable components. Ignore `serialNumber` and
`metadata.timestamp` when comparing documents. The tag alone cannot recreate the original
resolution. Compare the same OS and Python across releases. To inventory a deployed environment,
run `python3 tools/generate_sbom.py` from a checkout in that environment. This diagnostic mode
uses `pip list` and includes all installed tools without archive hashes or licenses.

## Mirror the nightly check locally

Before pushing a PR, run the same check ForgeLM's nightly enforces:

```bash
pip install 'forgelm[security]'
pip-audit --strict --format json --output /tmp/pip-audit.json
python3 tools/check_pip_audit.py /tmp/pip-audit.json
```

Exit 0 means the same severity policy ForgeLM CI applies passed. Exit 1 means a HIGH/CRITICAL vulnerability, or a finding whose severity pip-audit does not report (UNKNOWN, which is most of them), needs addressing before the nightly fires.

## Mirror the bandit check locally

```bash
pip install 'forgelm[security]'
bandit -r forgelm/ -f json -o /tmp/bandit.json
python3 tools/check_bandit.py /tmp/bandit.json
```

`tests/` is excluded because test fixtures legitimately use insecure patterns (`assert`, dummy secrets). Production code under `forgelm/` is the scope.

## When a CVE is acknowledged but not yet fixable

If upstream has not yet released the fix and you've documented the CVE in your deployer-side risk acceptance log, write a YAML ignore file and pass it to `check_pip_audit.py` via the opt-in `--ignores` flag:

```yaml
# your_ignores.yaml
ignores:
  - id: CVE-2026-XXXX
    package: some-pkg
    reason: brief one-line summary
    threat_model: why your deployment's surface does not expose the affected API
    verified_at: '2026-05-21'
    reevaluate_after: each quarter, or when upstream ships the fix
```

```bash
pip-audit --strict --format json --output /tmp/pip-audit.json
python3 tools/check_pip_audit.py /tmp/pip-audit.json --ignores your_ignores.yaml
```

Missing any required field (`id`, `package`, `reason`, `threat_model`, `verified_at`, `reevaluate_after`) — or giving one a malformed value (empty string, a non-`YYYY-MM-DD` `verified_at`, or an `aliases` that is not a list of strings) — causes the gate to fail closed, so undocumented suppressions cannot land silently. Every match is logged as a `::notice::` annotation in the run summary.

ForgeLM does **not** ship a default project-level ignore list. The project's own nightly carries a checked-in `tools/pip_audit_ignores.yaml` (for project-internal triage), but `check_pip_audit.py` reads no ignores at all without `--ignores`, so deployers running the tool standalone inherit nothing. Every deployer-side suppression is documented in your own risk acceptance log and quarterly-reviewed.

## Where to read more

- The full reference (severity policy, suppression syntax, related ISO/SOC 2 controls):
  [`supply_chain_security.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/reference/supply_chain_security.md) (GitHub source).
- The deployer audit cookbook (Q4 walks the SBOM, Q5 walks access controls, Q7 walks incident response):
  [`iso_soc2_deployer_guide.md`](https://github.com/HodeTech/ForgeLM/blob/main/docs/guides/iso_soc2_deployer_guide.md) (GitHub source).
- The SBOM emitter source (pure stdlib, zero deps):
  [`tools/generate_sbom.py`](https://github.com/HodeTech/ForgeLM/blob/main/tools/generate_sbom.py) (GitHub source).

## See also

- [ISO 27001 / SOC 2 Deployer](#/operations/iso-soc2-deployer) — the audit-floor cookbook entry.
- [CI/CD Pipelines](#/operations/cicd) — where the nightly + per-PR checks land.
- [Air-gap Pre-cache](#/operations/air-gap) — pre-caching deps for SBOM determinism.
