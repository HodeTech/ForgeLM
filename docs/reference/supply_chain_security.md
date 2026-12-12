# Supply-chain security — SBOM + vulnerability scanning

> Reference doc for ForgeLM's supply-chain security tooling: SBOM
> generation (Wave 2 era), pip-audit nightly (Wave 4 / Faz 23),
> bandit static analysis (Wave 4 / Faz 23). Audience: deployer
> compliance team + auditor.

## Software Bill of Materials (SBOM)

### Format

ForgeLM emits **CycloneDX 1.5 JSON**. Reasons:

- ISO 27001 / SOC 2 auditors accept either CycloneDX or SPDX; the
  open-source dependency-scanning ecosystem (Dependency-Track ≥ 4.10,
  OWASP Dep-Check, Snyk Open Source) consumes CycloneDX 1.5
  natively.
- The ForgeLM emitter (`tools/generate_sbom.py`) is pure-stdlib + zero
  external dependencies — the SBOM step cannot silently degrade an
  otherwise-green release matrix.

### Generation

The release workflow builds a CycloneDX 1.5 inventory for each of 12 OS and Python combinations.
Each job installs the base wheel in a clean virtual environment. The pip installation report records
the resolved runtime dependencies before extras and test tools are installed. After PyPI publication,
`release-sboms` attaches the complete set to the GitHub Release.

ForgeLM appears once in `metadata.component`. The flat `components` list contains package URLs and
versions. Archive SHA-256 digests and declared licenses are included when available. Missing or
ambiguous license data needs manual review. Model weights, datasets and the dependency graph
are outside this inventory.

### Determinism contract

A fixed install report and platform produce stable components. Ignore `serialNumber` and
`metadata.timestamp` when comparing documents. The tag alone cannot recreate the original
resolution. Compare the same OS and Python across releases. To inventory a deployed environment,
run `python3 tools/generate_sbom.py` from a checkout in that environment. This diagnostic mode
uses `pip list` and includes all installed tools without archive hashes or licenses.

### Consuming the SBOM

```bash
# Set TAG to a release published with the runtime inventory workflow.
gh release download "$TAG" --repo HodeTech/ForgeLM --pattern 'sbom-*.json' --dir "$TAG"
file="$TAG/sbom-ubuntu-latest-py3.11.json"
jq '.metadata.component, .components[]' "$file"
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

[Dependency-Track upload](https://docs.dependencytrack.org/usage/cicd/) uses a multipart form.

```bash
# Use an existing Dependency-Track project UUID.
curl --fail-with-body -H "X-Api-Key: $DT_KEY" \
  -F "project=$DT_PROJECT_UUID" -F "bom=@$file" \
  "$DT_URL/api/v1/bom"
```

## pip-audit (transitive CVE scan)

Wave 4 / Faz 23 adds `pip-audit` to the nightly workflow. Behaviour:

- The nightly runs at 03:00 UTC on the default branch.
- Severity policy via `tools/check_pip_audit.py`:
  - **HIGH / CRITICAL** → exit 1 (fails nightly; opens a GitHub issue
    via the existing notify-failure job).
  - **MEDIUM / MODERATE** → `::warning::` annotation; nightly stays
    green.
  - **LOW** → silent.
  - **UNKNOWN** → exit 1 (fails the run, one `::error::` per finding).
    pip-audit's JSON does not carry OSV severity, so almost every real
    finding lands here — failing closed forces explicit operator triage
    rather than letting a missing-severity field silently skip the gate.
    The policy is the same for every UNKNOWN finding (fail), but the
    `::error::` message is split by whether a fix is available, so the
    operator's next action is obvious:
    - **Fixable** (`fix_versions` non-empty) — the message names the
      fix version(s) and says to upgrade the affected package(s).
    - **No fix yet** (`fix_versions` empty/absent) — the message points
      at the suppression workflow (`tools/pip_audit_ignores.yaml`) and
      its required `id` / `package` / `reason` / `threat_model` /
      `verified_at` / `reevaluate_after` schema.
    To accept a specific CVE, document it via the opt-in ignore file
    (see Suppression below); do not rely on the UNKNOWN bucket to stay
    green.
- Queries PyPI's vulnerability data (pip-audit's default `pypi` service; the nightly does not pass `--vulnerability-service`).

Operators install the same tooling locally:

```bash
pip install forgelm[security]
# setuptools is what pip-audit scans; upgrade it ahead of the runtime floor
# to pick up the fix for PYSEC-2026-3447 (see CHANGELOG.md) — otherwise
# the scan reports a HIGH finding for the environment's own setuptools.
pip install --upgrade "setuptools>=83.0.0"
pip-audit --strict --format json --output /tmp/pip-audit.json
python3 tools/check_pip_audit.py /tmp/pip-audit.json
```

### Suppression (intentional CVE acceptance)

ForgeLM does NOT ship a default project-level ignore list — a
deployer running `python3 tools/check_pip_audit.py /tmp/pip-audit.json`
standalone inherits no suppressions and sees the full unfiltered
gate. Document any deployer-side acceptance in your own risk
acceptance log and pass it via the opt-in flag:

```bash
python3 tools/check_pip_audit.py /tmp/pip-audit.json \
    --ignores path/to/your_ignores.yaml
```

Each entry in the YAML file must carry `id`, `package`, `reason`,
`threat_model`, `verified_at`, and `reevaluate_after` (optional:
`aliases`, `references`); missing any required field — or giving one
a malformed value (an empty string, a `verified_at` that is not a
`YYYY-MM-DD` date, or `aliases` that is not a list of strings) —
causes the gate to fail closed, so an undocumented suppression cannot
land silently. Every match is logged as a `::notice::` annotation in
the run summary so the audit trail stays visible.

ForgeLM's own nightly does carry a checked-in
[`tools/pip_audit_ignores.yaml`](../../tools/pip_audit_ignores.yaml) for
project-internal triage (currently nine no-fix torch advisories and one
OSV-misclassified markdown record; the two transformers advisories it once
carried were dropped once the `transformers>=5.3.0` floor made them
unreportable by pip-audit; the floor is now `>=5.10.1`). That file is consumed only by the
project's own workflow via `--ignores`; deployers do not inherit it.
Review at every release cycle.

## bandit (static security analysis)

Wave 4 / Faz 23 adds `bandit` to:

- `.github/workflows/ci.yml` — every PR + push to main.
- `.github/workflows/nightly.yml` — daily at 03:00 UTC.

Scope: `forgelm/` (production code only). `tests/` is excluded
because test fixtures legitimately use insecure patterns (`assert`,
dummy secrets, `pickle.loads` on test inputs).

Severity policy via `tools/check_bandit.py`:

- **HIGH** → exit 1 (fails CI / nightly).
- **MEDIUM** → `::warning::` annotation; CI / nightly stays green.
- **LOW / UNDEFINED** → silent.

Configuration in `pyproject.toml`:

```toml
[tool.bandit]
exclude_dirs = ["tests", ".venv", "build", "dist"]
skips = ["B101"]  # assert_used — irrelevant once tests/ is excluded
```

### Suppression syntax

For a specific bandit rule that legitimately fires on production
code with a documented justification:

```python
import subprocess
# nosec B603 B607 — args are literal, not operator-controlled
result = subprocess.run([sys.executable, "-m", "pip", "list"], ...)
```

Format: `# nosec <RULE>[ <RULE2>]` followed by an explanation.
Bandit ignores the line; `tools/check_bandit.py` confirms the
suppression is justified by the trailing prose.

## Optional `[security]` extra

`pyproject.toml` exposes the security tooling as an opt-in extra:

```toml
[project.optional-dependencies]
security = [
  "pip-audit>=2.7.0,<3.0.0",
  "bandit[toml]>=1.7.0,<2.0.0",
]
```

Operators install via:

```bash
pip install forgelm[security]
```

This pulls in `pip-audit` and `bandit` so the same checks ForgeLM's
nightly + CI workflows enforce can be run locally before pushing a
PR.

## Related controls

| Standard | Control | Mapping |
|---|---|---|
| ISO 27001:2022 | A.5.21 | Managing information security in the ICT supply chain |
| ISO 27001:2022 | A.8.8 | Management of technical vulnerabilities |
| SOC 2 | CC7.1 | Detects vulnerabilities |
| SOC 2 | CC8.1 | Authorises changes (SBOM diff against last release) |
| SOC 2 | CC9.2 | Manages vendor + business-partner risk |
| EU AI Act | Art. 9 risk management | Supply-chain risk part of overall risk register |

## See also

- [`../guides/iso_soc2_deployer_guide.md`](../guides/iso_soc2_deployer_guide.md) — deployer audit cookbook.
- [`iso27001_control_mapping.md`](iso27001_control_mapping.md) — ISO 27001 Annex A controls × ForgeLM evidence.
- [`soc2_trust_criteria_mapping.md`](soc2_trust_criteria_mapping.md) — SOC 2 Trust Services Criteria × ForgeLM evidence.
- [`../qms/risk_treatment_plan.md`](../qms/risk_treatment_plan.md) — pre-populated risk register.
- [`../qms/sop_change_management.md`](../qms/sop_change_management.md) — change management runbook.
- [`../qms/sop_incident_response.md`](../qms/sop_incident_response.md) — incident response runbook.
- `tools/generate_sbom.py` — CycloneDX 1.5 emitter.
- `tools/check_pip_audit.py` — pip-audit severity gate.
- `tools/check_bandit.py` — bandit severity gate.
