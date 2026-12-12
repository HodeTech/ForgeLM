---
name: cut-release
description: Use this skill when preparing a ForgeLM release. Walks through version bump, changelog finalization, tag, publish, and post-release sync per docs/standards/release.md. Triggered by requests like "cut v0.4.0", "release ForgeLM", "prepare the next version".
---

# Skill: Cut a ForgeLM Release

Follows [docs/standards/release.md](../../../docs/standards/release.md). This is a maintainer-scope ritual — only invoke when explicitly releasing.

## When to use

- User says "release vX.Y.Z" or "cut a release"
- Phase completion warrants a version bump
- A critical fix needs a patch release

Do **not** use for:
- Routine PR merges (those go to `[Unreleased]` in CHANGELOG; release happens separately)
- Documentation-only changes (no version bump)

## First: decide if we should release

Checklist before even starting:

- [ ] Is there meaningful new content since last release? If only internal refactors, skip and defer.
- [ ] Is CI green on `development`, including this week's nightly? If not, fix first.
- [ ] Is it Tuesday through Thursday? Never release on Friday (weekend support pain).
- [ ] Do we have at least one rc tested if this is a minor release?

If any is "no," propose waiting rather than pushing ahead.

## Decide the version

From [release.md](../../../docs/standards/release.md):

| Change type | `__version__` bump | `__api_version__` bump |
|---|---|---|
| Breaking (removed flag, renamed YAML field, changed exit code) | MAJOR | — (see below) |
| New feature (new trainer, new CLI subcommand, new config field) | MINOR | — (see below) |
| Bug fixes, docs, internal refactor | PATCH | none |
| Stable library symbol added to `forgelm.__all__` (e.g. new `verify_*` function) | MINOR | MINOR |
| Stable library symbol removed or signature changed | MAJOR | MAJOR |

`__version__` (single source of truth: the `version =` line in [`pyproject.toml`](../../../pyproject.toml)) tracks the *CLI / YAML / behavioural* contract. `__api_version__` (single source of truth: [`forgelm/_version.py`](../../../forgelm/_version.py)) tracks the *Python library* contract — operators who pin against it for feature detection rely on this signal. The two version numbers are decoupled by design: a release that adds a new training paradigm bumps `__version__` MINOR while leaving `__api_version__` untouched (no new public symbol), and a release that adds a new lazy-import target bumps both.

Library consumers should compare `__api_version__` via `packaging.version.Version` rather than string `>=`, because lexicographic comparison breaks for two-digit minor / patch components (e.g. `"1.10.0" < "1.2.0"` as strings):

```python
from packaging.version import Version
import forgelm

assert Version(forgelm.__api_version__) >= Version("1.0.0")
```

## Pre-release checklist

Run before tagging:

### 1. Sync development

```bash
git checkout development
git pull --ff-only
git status  # must be clean
```

Steps 2–5 run on `development`; `main` changes only through the release pull request in step 6.

### 2. Finalize CHANGELOG

Open [`CHANGELOG.md`](../../../CHANGELOG.md). Move items from `[Unreleased]` to a new version section:

```markdown
## [Unreleased]

## [0.4.0] — 2026-07-15

### Added
- **Inference module** (`forgelm.inference`) — ...

### Changed
- ...

### Fixed
- ...

### Breaking
- `forgelm generate` removed; use `forgelm chat` instead.
```

Rules:
- Date is today, ISO format.
- Only categories: Added / Changed / Deprecated / Removed / Fixed / Security / Breaking.
- Every entry is user-facing — dev-only refactors don't belong here.

### 3. Bump version

Edit the `version =` line in [`pyproject.toml`](../../../pyproject.toml):

```toml
version = "0.4.0"    # was "0.3.1rc1" or "0.4.0rc1"
```

If pre-release → release: drop `rcN` suffix. If new rc: `0.4.0rc1` → `0.4.0rc2`.

### 3.5. Bump `__api_version__` if applicable

**Question to answer:** did this release add, remove, or change the signature of a *stable-tier* library symbol (anything in `forgelm.__all__`)?

- [ ] **No** → leave [`forgelm/_version.py`](../../../forgelm/_version.py) `__api_version__` untouched. Most releases sit here (CLI features, YAML knobs, internal refactors).
- [ ] **Yes, added** → bump `__api_version__` MINOR. Library consumers can then pin `assert Version(forgelm.__api_version__) >= Version("X.Y.0")` (using `packaging.version.Version` — see top-of-skill block) for feature detection.
- [ ] **Yes, removed or signature changed** → bump `__api_version__` MAJOR. The next 0.x release MUST telegraph the break in CHANGELOG's "Breaking" section.

The canonical bump rule lives at the top of [`forgelm/_version.py`](../../../forgelm/_version.py); the matching policy paragraph is in [`docs/standards/release.md`](../../../docs/standards/release.md). `__version__` and `__api_version__` are intentionally decoupled — see the table at the top of this skill.

### 4. Docs alignment

- [ ] If a new CLI flag was added: [`docs/reference/usage.md`](../../../docs/reference/usage.md) + `-tr.md` reflect it
- [ ] If a new config field was added: [`docs/reference/configuration.md`](../../../docs/reference/configuration.md) + `-tr.md` reflect it
- [ ] If a new guide was written: [`docs/guides/`](../../../docs/guides/) has it
- [ ] [`config_template.yaml`](../../../config_template.yaml) exercises all new fields (CI dry-run uses it)
- [ ] [`README.md`](../../../README.md) feature list still accurate
- [ ] **Run `python3 tools/update_site_version.py`** so the 15+ version literals across `site/*.html` (JSON-LD `softwareVersion`, hero badge, `pip install` snippets) and `site/js/translations.js` (`home.hero.badge` × 6 locales) re-derive from CHANGELOG's latest released header. The companion `--check` guard runs in the repo gauntlet so the next PR fails if you forget.

### 4.5. Write the release record — before the tag

The public roadmap is a release artifact, not a post-release chore:

- [ ] Add a `## vX.Y.Z — "Title" (YYYY-MM-DD)` section to [`docs/roadmap/releases.md`](../../../docs/roadmap/releases.md). Give it a body — a `**Status:**` line at minimum. A bare heading is not a record, and a `(Planned)` section never counts as one.
- [ ] Refresh the `**Released:**` headline in [`docs/roadmap.md`](../../../docs/roadmap.md) **and** the `**Yayınlandı:**` headline in its Turkish mirror [`docs/roadmap-tr.md`](../../../docs/roadmap-tr.md).
- [ ] Date the `releases.md` heading with the same date as the CHANGELOG section from step 2 — the guard cross-checks them.
- [ ] Verify: `python3 tools/check_release_record_sync.py --strict`

> **Why this step lives here, and must stay here.** These edits used to sit in
> the post-release "Close the phase" step below. They were skipped for two
> consecutive releases (v0.8.0 and v0.9.0), leaving the public roadmap
> announcing v0.7.0 while PyPI already had v0.9.0 — and `docs/roadmap-tr.md`,
> the copy nobody re-reads, four minors back at v0.5.0.
> `tools/check_release_record_sync.py --strict` (CI `validate` job) now fails
> the build on exactly that drift, but a guard cannot rescue a record written
> after the tag: the tag is what fires `publish.yml`, so a post-tag record only
> turns the guard red on the *next* PR — by which point the release has already
> shipped to PyPI alongside a stale roadmap. Written here, the record rides in
> the same `chore: release` commit as the CHANGELOG section and the version
> bump, the guard is satisfiable before the tag exists, and a reviewer sees all
> three edits together. **Do not move this back to post-release.**

### 5. Local verification

```bash
ruff check . && ruff format --check .
pytest tests/ -v
pytest --cov=forgelm --cov-fail-under=40
python3 -m forgelm --config config_template.yaml --dry-run

# Fresh install smoke:
python -m pip install -e .
python3 -m forgelm --version   # should print the new version
```

All four must pass. The `--cov-fail-under=40` value tracks the canonical
floor in [`pyproject.toml`](../../../pyproject.toml) under
`[tool.pytest.ini_options].addopts`; if you change it here without
updating pyproject (or vice versa) you will hit a CI failure mid-release.

### 6. Commit + tag

```bash
git add -A
git commit -m "chore: release v0.4.0"
git push origin development

# Release PR development -> main; merge it with a merge commit once its required checks pass
gh pr create --base main --head development --title "Release v0.4.0" --body "Release v0.4.0"
gh pr merge <number> --merge

# Tag the merge commit on main and push only the tag
git checkout main && git pull --ff-only
git tag -s v0.4.0 -m "v0.4.0 — Post-Training Completion"
git push origin v0.4.0
```

GPG-signed tag (`-s`) is required for trusted PyPI publishing. Only repository admins can create `v*` tags (the
*Release tags (v\*)* ruleset), and the publish job waits for a maintainer to approve the `pypi` environment
deployment.

## Automated publish

[`publish.yml`](../../../.github/workflows/publish.yml) runs on tag push matching `v*`:

1. Build wheel + sdist
2. Verify with twine
3. Record each base wheel installation and smoke-test it before adding extras and running tests (3 OS × 4 Python versions).
4. Publish to PyPI (OIDC trusted publishing), once a maintainer approves the `pypi` environment deployment
5. `release-sboms` attaches all 12 inventories after PyPI publication. It creates a release if
   the tag has none, or reuses the existing release by ID, preserving notes and draft status.

Check the 12 assets and the notes. If the release is still a draft, review and publish that
draft when ready. For an attachment failure retry only `release-sboms` with the original
artifacts. Investigate conflicting files or duplicate releases before retrying. Never replace
completed evidence or repeat the PyPI upload to repair an attachment.

**Wait ~5-10 minutes**, then verify:

```bash
pip install forgelm==0.4.0 --force-reinstall
forgelm --version
```

> **The bare console script is deliberate here, and only here.** Everywhere
> else the gauntlet uses `python3 -m forgelm` so it exercises the checkout.
> This step verifies the *published artefact*: a console script resolves
> `site-packages`, which is exactly what a user gets. Running `python3 -m
> forgelm` from a checkout directory would import the source tree and prove
> nothing about PyPI.

If the install fails or returns the wrong version, investigate the workflow run. Common issues: tag mismatch with pyproject, build artifact missing, PyPI trust not configured.

## Post-release

### 1. Announce

Use this template (the maintainer keeps a longer canonical version in
local working memory; the spirit is the same):

```
📦 ForgeLM v0.4.0 released!

Highlights:
- Inference module + chat CLI
- GGUF export
- VRAM fit advisor

Full changelog: https://github.com/HodeTech/ForgeLM/blob/main/CHANGELOG.md
Upgrade: pip install --upgrade forgelm
```

Post to (ordered by priority):
- Discord `#announcements`
- Twitter/X
- LinkedIn
- (Optional) Dev.to blog post for major features

### 2. Reset to next pre-release

```bash
# Bring development up to main first (fast-forward; merge main into development if it has moved on)
git checkout development && git pull --ff-only && git merge --ff-only origin/main
# Edit pyproject.toml: version = "0.4.1rc1"
# Edit CHANGELOG.md: add new ## [Unreleased] at top
git commit -am "chore: bump to 0.4.1rc1 (next dev cycle)"
git push origin development
```

### 3. Update marketing roadmap metrics

The maintainer keeps a marketing roadmap in local working memory
(gitignored).  Add a metrics row for the release month there as part
of the release-day checklist; nothing on the public surface needs to
change.

### 4. Close the phase (if applicable)

If this release completes a phase, update [`docs/roadmap.md`](../../../docs/roadmap.md):
- Move phase from "Planned" row to archived
- Append detail to [`docs/roadmap/completed-phases.md`](../../../docs/roadmap/completed-phases.md)

> **The release record is *not* part of this step — it belongs to pre-release
> step 4.5.** The [`docs/roadmap/releases.md`](../../../docs/roadmap/releases.md)
> section and the `**Released:**` / `**Yayınlandı:**` roadmap headlines were
> deliberately moved out of here so that
> `tools/check_release_record_sync.py --strict` can gate them *before* the tag
> exists rather than reporting the omission on the next PR, after PyPI has
> shipped. What remains here is phase archiving, which genuinely has no
> pre-tag deadline. If `python3 tools/check_release_record_sync.py --strict`
> fails at this point, step 4.5 was skipped: fix it now, and do not "simplify"
> the checklist by folding it back in.

## Hotfix release variant

If a critical bug is found post-release:

```bash
git checkout -b hotfix/0.4.1 v0.4.0
# fix + test
# update CHANGELOG with [0.4.1] section
# bump pyproject.toml to 0.4.1
git commit -m "fix: <bug>"
git push origin hotfix/0.4.1

# Create PR to main, review, merge
# Then tag from main HEAD:
git checkout main && git pull --ff-only
git tag -s v0.4.1 -m "v0.4.1 — hotfix for <bug>"
git push origin v0.4.1

# Bring development up to main so the fix is not lost on the next release
git checkout development && git pull --ff-only && git merge origin/main && git push origin development
```

Follow up in announcements with "⚠️ Security/Stability fix — please upgrade" if warranted.

## Pitfalls

- **Releasing with `[Unreleased]` items that don't belong.** Before bumping, read every line in `[Unreleased]` and decide: does this ship? If not, move to a later section or remove.
- **Tagging before pushing commit.** The tag references a commit — if you tag locally and forget to push the commit, CI builds the wrong code.
- **Force-pushing a tag.** Tags are immutable from a user's perspective. If you need to correct a tag, delete locally + remote, push new — but PyPI publishes are one-way. If you've already published, the only fix is a new version.
- **Skipping the rc phase on breaking releases.** At least one rc should be tested for minor versions that add substantial features. Patch releases can skip rc.
- **Not updating `[Unreleased]` after release.** Next PR author will wonder where to add their entry.

## Related skills

- `review-pr` — for the PRs that feed the release
- `sync-bilingual-docs` — for doc alignment in step 4
