# Release Standard

> **Scope:** Cutting a new ForgeLM version — tagging, changelog, PyPI publish, post-release sync.
> **Enforced by:** [`.github/workflows/publish.yml`](../../.github/workflows/publish.yml) + manual release ritual.

## Versioning

**Semantic versioning 2.0 (MAJOR.MINOR.PATCH).**

Current version lives in [`pyproject.toml`](../../pyproject.toml)'s `version =` line (single source of truth). `forgelm.__version__` is a thin `importlib.metadata` wrapper over it — see [§Version in code](#version-in-code).

| Bump | Trigger |
|---|---|
| **MAJOR** (`1.0.0` → `2.0.0`) | Any breaking change: removed CLI flag, changed YAML schema with removed/renamed fields, changed exit code meaning, changed JSON output key names, changed module public API |
| **MINOR** (`0.3.0` → `0.4.0`) | New feature: new trainer type, new CLI command, new YAML field (additive), new compliance artifact, new extra |
| **PATCH** (`0.3.0` → `0.3.1`) | Bug fixes, docs, dependency version tweaks, internal refactor with no user-visible change |

### Pre-releases

The project is pre-1.0 (see `pyproject.toml`'s `version =` line for the current value); release-candidate suffixes (`rc1`, `rc2`, …) are used during the rc window.

- `0.4.0rc1`, `0.4.0rc2`, ... — for PyPI distribution while collecting feedback
- `0.4.0` — final release after rcN is stable

Pre-1.0 rule: every minor bump is potentially breaking. Users are warned in README. Post-1.0, SemVer is strict.

### `__api_version__` (Python library surface)

Library consumers — code that does `import forgelm` and pins against the public Python API listed in `forgelm.__all__` — read [`forgelm/_version.py`](../../forgelm/_version.py)'s `__api_version__` constant rather than the CLI version. The two are intentionally decoupled: a release that adds a new training paradigm bumps `__version__` MINOR while leaving `__api_version__` alone (no new public symbol), and a release that adds a new lazy-import target bumps both.

| `__api_version__` bump | Trigger |
|---|---|
| **MAJOR** | Stable library symbol removed, or its signature changed in a non-additive way (renamed param, removed param, narrowed return type). |
| **MINOR** | Stable library symbol added to `forgelm.__all__` (e.g. a new `verify_*` function or a new dataclass return type). |
| **PATCH** / none | CLI feature, YAML knob, internal refactor, or dependency tweak with no Python-API surface change. Most releases sit here. |

The `cut-release` skill enforces this contract via a checklist Step 3.5 ("Bump `__api_version__` if applicable") that runs after the `pyproject.toml` `__version__` bump. The canonical bump rule lives at the top of `forgelm/_version.py`.

Library consumers should parse `__api_version__` via `packaging.version.Version` (string `>=` comparison breaks for two-digit minor/patch components — e.g. `"1.10.0" < "1.2.0"` as strings):

```python
from packaging.version import Version
import forgelm

assert Version(forgelm.__api_version__) >= Version("1.1.0")  # feature detection
```

Bumping `__api_version__` MAJOR pre-1.0 still requires an explicit "Breaking" CHANGELOG entry per the cadence below.

## CHANGELOG

Maintained at [`CHANGELOG.md`](../../CHANGELOG.md), format from "Keep a Changelog":

```markdown
# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- ...

### Fixed
- ...

## [0.4.0] — 2026-07-15

### Added
- **Inference module** (`forgelm.inference`) — load, generate, logit stats, adaptive sampling. ([#42](https://github.com/...))
- **Chat CLI** — `forgelm chat <model_dir>` for terminal REPL with streaming.

### Changed
- Webhook timeout increased from 10s to 30s by default.

### Fixed
- Race condition in audit log hash chaining when two runs share an output dir.

### Breaking
- `forgelm generate` CLI subcommand removed; use `forgelm chat` instead.

## [0.3.1] — 2026-04-05

### Fixed
- ...
```

**Rules:**

1. **Every PR** adds an entry under `[Unreleased]` in the appropriate category.
2. **Categories are fixed:** Added / Changed / Deprecated / Removed / Fixed / Security / Breaking. No others.
3. **Breaking** section is a call-out even though SemVer also communicates it; be explicit.
4. **Link to PR or issue** only when the reader benefits (complex feature, contested decision). Not required for routine items.
5. **Write for users**, not for contributors. "Added inference module" is user-facing. "Refactored `trainer.py`" is not — don't include it.
6. **Audience doesn't care about version bumps of dev deps** (ruff, pytest). Don't add.

## Deprecation cadence

When a CLI flag, YAML field, JSON output key, or public function is removed,
it must first be deprecated for **at least one minor release** before the
removal lands. The cadence is non-negotiable so users running locked
versions in CI/CD pipelines get a release cycle to migrate.

Rules:

1. **Minimum overlap.** A deprecated surface stays present for at least one
   intervening minor (`v0.5.0` deprecate → `v0.6.0` still present →
   `v0.7.0` removable). Patch releases never remove anything.
2. **`DeprecationWarning` is mandatory** at the moment of deprecation —
   raised via `warnings.warn(..., DeprecationWarning, stacklevel=2)`. CLI
   flags additionally print a one-line stderr notice.
3. **Removal version stated up-front.** The deprecation message, the
   `--help` text, and the CHANGELOG `### Deprecated` entry must all name
   the version that will remove the surface.
4. **Tracking issue mandatory.** Every deprecation links to a GitHub issue
   that the removal PR closes. The link goes in the CHANGELOG entry.
5. **`### Removed` section required** in the CHANGELOG of the version that
   actually drops the surface, cross-referencing the deprecation entry.

**Worked example — `--data-audit` flag:** introduced in pre-Phase-11,
superseded by the `forgelm audit` subcommand in Phase 12. Deprecated in
v0.5.0 (`forgelm/cli/_dispatch.py:165-172` raises `DeprecationWarning`
and the surrounding handler at `_dispatch.py:154-205` writes an
append-only `cli.legacy_flag_invoked` audit-log event naming v0.8.0 as
the removal target; the Phase 15 CLI split moved this from the original
single-file `cli.py:1424-1428` location). The flag remains present and
functional through v0.6.x–v0.7.x — the original v0.7.0 removal was pushed
one minor out at the v0.7.0 cut to preserve the full one-minor warning
window — then is removed in v0.8.0 with a matching `### Removed` CHANGELOG
entry.

## Release checklist

Done manually by the maintainer (or a bot when automated):

### Before the release

1. [ ] All PRs targeted for this release are merged to `development`.
2. [ ] CI is green on `development`, including this week's nightly runs (the nightly builds the default branch).
3. [ ] Move all `[Unreleased]` items into a new version section in `CHANGELOG.md` with today's date.
4. [ ] Bump `version` in `pyproject.toml` (e.g., `0.3.1rc1` → `0.4.0`).
5. [ ] If breaking changes: update README's "compatibility" section.
6. [ ] If new config fields: ensure `config_template.yaml` is current + TR mirrors match.
7. [ ] Write the release record — **before** the tag, not after:
   - Add a `## vX.Y.Z — "Title" (YYYY-MM-DD)` section to [`docs/roadmap/releases.md`](../roadmap/releases.md). It needs a body (a `**Status:**` line at minimum); a bare heading is not a record and a `(Planned)` section never counts as one.
   - Refresh the `**Released:**` headline in [`docs/roadmap.md`](../roadmap.md) **and** the `**Yayınlandı:**` headline in its Turkish mirror [`docs/roadmap-tr.md`](../roadmap-tr.md).
   - Verify with `python3 tools/check_release_record_sync.py --strict`.
8. [ ] Commit on `development`: `chore: release v0.4.0` — single commit, no squash needed.
9. [ ] Open the release pull request `development` → `main` and merge it with a merge commit once its required checks pass (`main` does not require a linear history, so the release keeps the commits `development` already has).
10. [ ] Tag the merge commit on `main` (GPG-signed) and push only the tag: `git checkout main && git pull --ff-only && git tag -s v0.4.0 -m "v0.4.0 — Post-Training Completion" && git push origin v0.4.0`. Only repository admins can create `v*` tags (the *Release tags (v\*)* ruleset), and `publish.yml`'s publish job waits for a maintainer to approve the `pypi` environment deployment.
11. [ ] Bring `development` up to `main` (see [Branching](#branching)).

**Why step 7 sits before the tag, and must stay there.** It used to be a
post-release chore, and it was skipped for two consecutive releases (v0.8.0 and
v0.9.0): `CHANGELOG.md` recorded both as shipped while the public roadmap still
announced v0.7.0 and `docs/roadmap-tr.md` — the copy nobody re-reads — sat four
minors back at v0.5.0. `tools/check_release_record_sync.py --strict` now gates
it in CI, but a guard cannot save a record written after the tag: the tag is
what triggers `publish.yml`, so by the time the guard turns red on the *next*
PR, PyPI has already shipped alongside a stale roadmap. Written here, the
record is part of the same reviewable `chore: release` commit as the CHANGELOG
section and the version bump, and the guard is satisfiable — and satisfied —
while the release can still be corrected.

### Automated (by `publish.yml`)

On tag push matching `v*` the workflow chains four jobs (full description
under [Release prep workflow](#release-prep-workflow) below):

1. **`build`** — produce wheel + sdist, verify with `twine check`, upload
   as the `dist` artifact.
2. **`cross-os-tests`** — 3 OS × 4 Python = 12 combos install the packaged
   wheel, generate the CycloneDX SBOM, smoke-test the base environment and run pytest with test dependencies.
3. **`publish`** — OIDC trusted publishing to PyPI; only runs after every
   matrix combo is green.
4. **`release-sboms`** — attach the runtime inventories to the release after PyPI publication.

### After the release

1. [ ] Verify `pip install forgelm==0.4.0` works in a clean venv.
2. [ ] Verify the Docker image builds with the new version.
3. [ ] Announce: Discord `#announcements`, Twitter, LinkedIn — template in the internal content strategy doc, "New Release" section.
4. [ ] Open a new `[Unreleased]` section in `CHANGELOG.md` for the next cycle.
5. [ ] Bump `pyproject.toml` version to next pre-release (`0.4.1rc1`).
6. [ ] Update the internal marketing strategy roadmap metrics row.

## Release prep workflow

The release pipeline is a single GitHub Actions workflow,
[`.github/workflows/publish.yml`](../../.github/workflows/publish.yml). It
fires when a tag matching `v*` is pushed (e.g. `v0.5.0`, `v0.5.1rc1`) and
chains three jobs whose `needs:` dependencies form a strict DAG.

### Trigger

```yaml
on:
  push:
    tags: ['v*']
```

Pushing the tag is the contract — no manual `workflow_dispatch`, no
release-event listener. The same procedure works whether you tag locally
and `git push --tags` or cut the tag from the GitHub Releases UI.

### Job 1 — `build` (`ubuntu-latest`, Python 3.11)

Runs `python -m build` to produce both `dist/*.whl` and `dist/*.tar.gz`,
then `twine check dist/*` to validate metadata, then uploads `dist/` as a
workflow artifact named `dist`. Subsequent jobs download this same
artifact rather than rebuilding, so every matrix combo and the publish
step exercise byte-identical files.

### Job 2 — `cross-os-tests` (matrix: 3 OS × 4 Python = 12 combos)

`needs: build`. Strategy:

```yaml
fail-fast: false
matrix:
  os: [ubuntu-latest, macos-latest, windows-latest]
  python: ['3.10', '3.11', '3.12', '3.13']
```

`fail-fast: false` is deliberate — one Python version blowing up on one
OS must not abort the other 11 combos, otherwise the matrix loses its job
as a breadth probe.

Each combo:

1. Downloads the `dist` artifact.
2. Creates a fresh virtual environment and installs the wheel with
   `python -m pip install --ignore-installed --report install-report.json dist/*.whl`.
3. Checks installed dependencies and emits a CycloneDX 1.5 SBOM from that report using
   `python tools/generate_sbom.py --install-report install-report.json`.
4. Runs `python -I -m forgelm --version` and the template dry-run outside the checkout.
5. Installs the Linux extras from the same wheel where supported, then installs the test tools.
6. Runs `pytest tests/ -q -m 'not fixture_drift and not requires_editable_install'`.
7. Uploads `sbom-<os>-py<version>.json` as an Actions artifact. Each of the 12 cells
   must supply its own file.

All steps that may run on Windows declare `shell: bash` so the same
script fragments work on Linux, macOS, and Windows runners (Windows
defaults to PowerShell otherwise).

### Job 3 — `publish` (`ubuntu-latest`, environment: `pypi`)

`needs: cross-os-tests`. Downloads the `dist` artifact and hands it to
[`pypa/gh-action-pypi-publish@release/v1`](https://github.com/pypa/gh-action-pypi-publish).
Authentication is OIDC trusted publishing — no PyPI API token is stored;
GitHub Actions mints a short-lived token scoped to the `pypi` environment.
The job sets `permissions: { id-token: write, contents: read }`; nothing
else is granted.

The `pypi` GitHub environment is configured in repository settings to
require manual approval for production tags if extra control is wanted;
the workflow itself does not gate beyond the `needs:` chain.

### Job 4 — `release-sboms` (`ubuntu-latest`)

Only this job has `contents: write`. After successful PyPI publication, it collects
all 12 inventories and lists every page of releases, including drafts. Only a successful
lookup with no match creates a new release. A single match is reused by ID. Notes and draft
status are preserved. Verify the assets and publish any remaining draft after review.

Before uploading anything, the job compares every completed inventory by asset ID. A
failed lookup, ambiguous match, conflicting file or unexpected state stops the job.
Retries keep completed evidence and remove only zero-byte `starter` placeholders for
expected names. If delivery fails, retry only the failed job with the original artifacts.
The wheel is already on PyPI.

### Failure semantics

The `needs:` chain is the safety net:

- If `build` fails → neither `cross-os-tests` nor `publish` runs.
- If **any** `cross-os-tests` combo fails (with `fail-fast: false`, the
  other 11 still run so the failure surface is visible) → `publish` does
  not run. Nothing reaches PyPI.
- The tag remains in git either way; re-running the workflow after a fix
  is the recovery path, not deleting + recreating the tag.

This is by design: a release that ships only on Linux/3.11 because the
3.13 wheel was broken would silently degrade users on the un-tested
combos. Packaging hygiene is gated, not advisory.

## Release cadence

Current target:

- **Minor** (`0.N.0`) — every 2-3 months, aligned with phase completion:
  - `v0.4.0` → Phase 10 done (Post-Training Completion)
  - `v0.5.0` → Phases 11 + 12 done (Ingestion + Quickstart)
  - `v0.5.5` → Phase 12.6 closure cycle done (38 fazlar / 5 waves bundled)
  - `v0.6.0` → Phase 15 done (Ingestion Pipeline Reliability)
  - `v0.6.0-pro` → Phase 13 done (Pro CLI; gated release)
  - `v0.7.0` → Phase 14 done (Multi-Stage Pipeline Chains)
- **Patch** (`0.N.M`) — as needed; typically within 1 week of a bug report for critical issues
- **Pre-release** (`rcN`) — at least one rc before every minor, kept on PyPI for 1-2 weeks

**Don't release on Fridays.** If something breaks, weekend support is painful. Tuesday-Thursday only unless it's a critical hotfix.

## v0.5.5 release sequence (Phase 12.6 closure cycle)

> **Historical record.** This is how v0.5.5 was cut, when release commits still landed on `main` directly and the
> nightly ran there. New releases follow the [Release checklist](#release-checklist) above: a release pull request
> `development` → `main`, then the tag.

The closure-cycle bundle is the largest single release in ForgeLM history (38 fazlar / ~52 PRs across 5 integration waves). The release commit follows the same `cut-release` skill flow used for every minor, but the `[0.5.5]` CHANGELOG section is exceptionally long and the cross-OS matrix is mandatory before publish:

1. **`pyproject.toml`** — bump `version = "0.5.1rc1"` → `"0.5.5"` (single source of truth).
2. **`forgelm/_version.py`** — review whether `__api_version__` needs a MINOR bump for the new Library API symbols (`ForgeTrainer`, `run_audit`, `verify_*`, `gdpr_purge`, `reverse_pii_query`, ...) added across Wave 2b + 3. Per the `__api_version__` rules at the top of this standard: yes, every new public symbol added to `forgelm.__all__` since the previous tag is a MINOR bump.
3. **`CHANGELOG.md`** — move all `[Unreleased]` entries into a new `[0.5.5] — YYYY-MM-DD` section. Cross-reference each entry to its faz number (e.g. "Library API — Wave 2b / Faz 19") so reviewers can map back to the [completed-phases.md](../roadmap/completed-phases.md) inventory.
4. **Tag** — `git tag -s v0.5.5 -m "v0.5.5 — Closure Cycle Bundle"`.
5. **Push** — `git push origin main v0.5.5`. The tag push is the contract; `publish.yml` fires automatically.
6. **Wait for the matrix** — verify the 12 base runtime inventories. Dependency scanning runs separately in the nightly workflow.
7. **PyPI publish runs only after every combo is green** — OIDC trusted publishing, no API token in CI.
8. **Check the release** — verify all 12 SBOM assets and edit the generated release notes as needed.

`publish.yml` is **tag-triggered only** (`on: push: tags: ['v*']`) — between releases, the wheel-build / cross-OS install path is exercised daily by nightly's `wheel-install-smoke` job, so the release pipeline does not need (and should not gain) a redundant scheduled trigger. Future maintainers tempted to add `schedule:` to `publish.yml` should extend the nightly smoke instead.

Post-release sequence is identical to other minor releases (verify install, Docker build, announce, open new `[Unreleased]` section, bump to next pre-release).

The [`cut-release` skill](../../.claude/skills/cut-release/SKILL.md) walks the maintainer through the entire sequence step-by-step.

## Branching

One integration branch, one release branch:

- **`development`** is the default branch and the integration branch. Every change lands there first: contributors branch from it and open pull requests against it; maintainers may also commit to it directly. CI runs the full gauntlet on every push and pull request, and the branch requires the same status checks as `main` before a merge.
- **`main`** holds released code only and is always releasable. It changes through a release pull request `development` → `main` (then the tag is cut on `main`, see the [`cut-release` skill](../../.claude/skills/cut-release/SKILL.md)) or through a hotfix (below).
- **Feature branches** are short-lived and normally squash-merged into `development` via pull request.
- **Pull requests targeting `main` require merge commits.** The `Main: preserve branch history` ruleset forbids squash and rebase merges, including releases and hotfixes.
- **After every release or hotfix, bring `main` back into `development` through a synchronization PR and merge it with a merge commit**, so `main` never carries a commit that `development` lacks. `development` permits merge commits for this purpose; its CI and review requirements still apply. A local checkout can fast-forward to the resulting remote branch with `git pull --ff-only`.
- **No long-lived release branches** (`release/v0.4`). If a hotfix is needed for an old version that has diverged, create a branch at that tag and cherry-pick — rare.

Why an integration branch: a release bundles a roadmap wave of fixes that are reviewed and released together, and contributor pull requests need a target that is not the released code.

Do not squash or rebase either direction between the long-lived branches: those
methods replace commit identities and make subsequent promotions compare against
an outdated common ancestor. See [Merging](code-review.md#merging) for the complete
policy. If older releases were squashed, reconcile the existing history in a
reviewed synchronization PR; changing merge settings does not repair ancestry
retroactively, and force-pushing either protected branch is not a repair strategy.

## Hotfixes

When a critical bug is found post-release:

1. [ ] Create a fix branch from the affected tag: `git checkout -b hotfix/0.4.1 v0.4.0`.
2. [ ] Fix + test + update CHANGELOG (add a `[0.4.1]` section).
3. [ ] Open a pull request from the hotfix branch to `main` and merge it once its required checks pass.
4. [ ] Tag the merge commit on `main` as `v0.4.1` and push the tag; publishing then waits for the `pypi` environment approval, as for any release.
5. [ ] Bring `development` up to `main` so the fix is not lost on the next release.
6. [ ] Announce. If the fix closes a vulnerability, publish its security advisory with the release (see [Security releases](#security-releases)).

## What constitutes "breaking"

Often debated. Explicit list:

| Change | Breaking? |
|---|---|
| Removing a CLI flag | Yes |
| Renaming a CLI flag without alias | Yes |
| Adding a CLI flag | No |
| Changing default value of a CLI flag | Yes (unless strictly safer) |
| Removing a YAML field | Yes |
| Renaming a YAML field without alias | Yes |
| Adding a required YAML field | Yes |
| Adding an optional YAML field | No |
| Changing an exit code's meaning | Yes |
| Adding a new exit code | No |
| Changing a JSON output key name | Yes |
| Adding a JSON output key | No |
| Changing module import path | Yes |
| Changing a public function signature | Yes |
| Making a previously supported Python version unsupported | Yes |
| Making a previously optional extra now required | Yes |

When in doubt, treat as breaking. Users bumping minors without reading notes is common.

## Security releases

If a security issue is reported — privately, as [`SECURITY.md`](../../SECURITY.md) asks, so it arrives as a draft
security advisory:

1. Do **not** discuss publicly until fixed.
2. Coordinate with reporter on embargo dates.
3. Release as a patch (or minor if requires new feature).
4. Add `### Security` section in CHANGELOG for that version.
5. Publish the draft advisory the report arrived as — together with the release, not after it, and not as a second
   advisory — referencing the CVE if one is assigned.

## Version in code

Programmatic access to version via:

```python
from importlib.metadata import version
forgelm_version = version("forgelm")
```

Both `forgelm.__version__` (re-exported from `forgelm/_version.py`, which itself reads `importlib.metadata` at install time) and `importlib.metadata.version("forgelm")` work; they return the same string. `pyproject.toml` remains the single source of truth — the dunder is a thin wrapper around the metadata lookup, alongside the decoupled `forgelm.__api_version__` for Library API contract pinning.

## Related

- [CHANGELOG.md](../../CHANGELOG.md) — the changelog itself
- [pyproject.toml](../../pyproject.toml) — version field, build config
- [.github/workflows/publish.yml](../../.github/workflows/publish.yml) — automation
- [code-review.md](code-review.md) — PR flow feeding releases
