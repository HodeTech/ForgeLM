"""Packaging regression tests (Phase 10.5 / wheel-install net).

Editable installs hide ``package_data`` mistakes because
``Path(__file__).parent`` resolves quickstart templates from the source
checkout regardless of what setuptools actually copied. These tests
exercise the *importlib.resources* path — which mirrors what a real
``pip install forgelm-X.Y.Z-py3-none-any.whl`` exposes — and assert that
the YAML/JSONL/Markdown assets advertised by :mod:`forgelm.quickstart`
are reachable as package resources.

A missing assertion here means the wheel will silently ship without a
template asset; the corresponding nightly job (``wheel-install-smoke``)
catches the same class of regression end-to-end.
"""

from __future__ import annotations

import importlib.resources as ir
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

import forgelm.templates
from forgelm.quickstart import TEMPLATES


def test_templates_dir_is_a_real_python_package() -> None:
    """``forgelm.templates`` must be an importable subpackage.

    Without an ``__init__.py``, ``importlib.resources`` would fall back to
    namespace-package semantics that do not surface bundled data files
    after a wheel install.
    """

    init_file = getattr(forgelm.templates, "__file__", None)
    assert init_file is not None, (
        "forgelm.templates has no __file__ attribute — it became a namespace "
        "package. Wheels would not bundle the templates' data files. "
        "Restore forgelm/templates/__init__.py."
    )
    init_path = Path(init_file)
    assert init_path.is_file(), (
        f"forgelm.templates.__init__.py missing at {init_path}; templates would not be importable from a wheel install."
    )
    assert init_path.name == "__init__.py"


def test_each_template_directory_is_discoverable_via_importlib_resources() -> None:
    """Every registered template's bundled assets must resolve via importlib.resources."""

    root = ir.files("forgelm.templates")
    for name, template in TEMPLATES.items():
        config_resource = root / name / "config.yaml"
        assert config_resource.is_file(), (
            f"Template '{name}' missing config.yaml as a package resource — package_data globs likely fail to ship it."
        )
        if template.bundled_dataset:
            dataset_resource = root / name / "data.jsonl"
            assert dataset_resource.is_file(), (
                f"Template '{name}' advertises bundled_dataset=True but data.jsonl is not packaged as a resource."
            )


def test_top_level_licenses_md_is_packaged() -> None:
    """The top-level LICENSES.md inside forgelm/templates/ must ship in the wheel."""

    licenses_resource = ir.files("forgelm.templates") / "LICENSES.md"
    assert licenses_resource.is_file(), (
        "forgelm/templates/LICENSES.md is not packaged — top-level *.md "
        "glob in [tool.setuptools.package-data] may be missing."
    )


def test_domain_expert_readme_is_packaged() -> None:
    """The domain-expert README explains the BYOD flow and must travel with the wheel."""

    readme_resource = ir.files("forgelm.templates") / "domain-expert" / "README.md"
    assert readme_resource.is_file(), (
        "forgelm/templates/domain-expert/README.md is not packaged — subdirectory */*.md glob may be missing."
    )


def test_pyproject_package_data_globs_cover_every_extension() -> None:
    """Guard against accidental removal of the package_data globs.

    We assert (a) the ``forgelm.templates`` key exists and (b) the four
    glob patterns we rely on are all present. Any future edit that drops
    one of these patterns will trip this test before it ships a broken
    wheel.
    """

    try:
        import tomllib  # type: ignore[import-not-found]
    except ModuleNotFoundError:  # pragma: no cover — Python <3.11 fallback
        try:
            import tomli as tomllib  # type: ignore[import-not-found, no-redef]
        except ModuleNotFoundError:
            pytest.skip("Neither tomllib (3.11+) nor tomli is available; package_data glob assertion skipped.")

    pyproject_path = Path(__file__).resolve().parent.parent / "pyproject.toml"
    assert pyproject_path.is_file(), f"pyproject.toml not found at {pyproject_path}"

    with pyproject_path.open("rb") as fh:
        pyproject = tomllib.load(fh)

    package_data = pyproject.get("tool", {}).get("setuptools", {}).get("package-data", {})
    assert "*.json" in package_data["forgelm.deepspeed_presets"]
    assert "forgelm.templates" in package_data, (
        "[tool.setuptools.package-data] is missing the 'forgelm.templates' key; "
        "wheel installs would not bundle quickstart assets."
    )

    globs = package_data["forgelm.templates"]
    required_patterns = {"*.md", "*/*.yaml", "*/*.jsonl", "*/*.md"}
    missing = required_patterns - set(globs)
    assert not missing, (
        f"package_data['forgelm.templates'] is missing required glob(s): {sorted(missing)}. Present: {sorted(globs)}."
    )


def _load_optional_dependencies() -> dict:
    try:
        import tomllib  # type: ignore[import-not-found]
    except ModuleNotFoundError:  # pragma: no cover — Python 3.10 fallback
        try:
            import tomli as tomllib  # type: ignore[import-not-found, no-redef]
        except ModuleNotFoundError:
            pytest.skip("Neither tomllib (3.11+) nor tomli is available; pyproject extras assertion skipped.")
    pyproject_path = Path(__file__).resolve().parent.parent / "pyproject.toml"
    with pyproject_path.open("rb") as fh:
        pyproject = tomllib.load(fh)
    return pyproject.get("project", {}).get("optional-dependencies", {})


def test_no_extra_declares_unimported_mergekit() -> None:
    """F-P3-FABLE-20: mergekit was declared in the ``merging`` extra but never
    imported anywhere — a heavy, env-conflicting dependency for zero benefit
    (merging is native peft+torch). It must not reappear in any extra."""
    extras = _load_optional_dependencies()
    for extra, deps in extras.items():
        for dep in deps:
            assert "mergekit" not in dep.lower(), (
                f"extra '{extra}' declares mergekit ({dep!r}); model merging is native — no mergekit dep."
            )


def test_merging_extra_is_a_noop() -> None:
    """The ``merging`` extra is retained for `pip install forgelm[merging]`
    backward-compat but installs nothing (merging needs no extra packages)."""
    extras = _load_optional_dependencies()
    assert extras.get("merging", None) == [], (
        f"the 'merging' extra should be an empty no-op; got {extras.get('merging')!r}"
    )


# ---------------------------------------------------------------------------
# [build-system].requires setuptools security floor (PYSEC-2026-3447).
#
# The nightly supply-chain gate (tools/check_pip_audit.py, run via
# .github/workflows/nightly.yml) failed closed for days starting 2026-07-15
# on setuptools PYSEC-2026-3447, fixed in setuptools 83.0.0. The fix raised
# [build-system].requires' setuptools floor to ">=83.0.0" so a build-from-
# source can never provision a vulnerable build toolchain. Nothing besides
# this test stops a routine hygiene PR from silently lowering that floor
# again — machine-check it so the regression fails CI immediately instead
# of waiting for the nightly to go red.
# ---------------------------------------------------------------------------

# The PYSEC-2026-3447 fix floor. Do not lower without re-verifying the
# advisory is resolved by an earlier setuptools release.
_SETUPTOOLS_SECURITY_FLOOR = Version("83.0.0")

# Operators that establish a lower bound on the admissible versions. `~=X.Y`
# and `==X.Y.*` both floor at their own version, so they count; `<`, `<=`,
# `!=` and `===` do not bound below and are ignored when deriving the floor.
_LOWER_BOUND_OPERATORS = frozenset({">=", ">", "==", "~="})


def _load_build_system_requires() -> list:
    try:
        import tomllib  # type: ignore[import-not-found]
    except ModuleNotFoundError:  # pragma: no cover — Python 3.10 fallback
        try:
            import tomli as tomllib  # type: ignore[import-not-found, no-redef]
        except ModuleNotFoundError:
            pytest.skip("Neither tomllib (3.11+) nor tomli is available; build-system requires assertion skipped.")
    pyproject_path = Path(__file__).resolve().parent.parent / "pyproject.toml"
    with pyproject_path.open("rb") as fh:
        pyproject = tomllib.load(fh)
    return pyproject.get("build-system", {}).get("requires", [])


def test_setuptools_security_floor_meets_pysec_2026_3447() -> None:
    """[build-system].requires must pin setuptools>=83.0.0 (PYSEC-2026-3447).

    setuptools 83.0.0 is the first release carrying the fix for
    PYSEC-2026-3447 — the CVE that took ForgeLM's nightly pip-audit gate
    red for days (2026-07-15 onward) until the floor was raised. This is a
    security floor, not a feature floor: a hygiene PR that bumps or
    reformats [build-system].requires must not silently drop below it.

    Parsing goes through ``packaging`` rather than a hand-rolled regex so
    the assertion tracks what pip would actually resolve: ``setuptools >=
    83.0.0``, ``setuptools[core]>=83.0.0,<84``, ``setuptools ~= 83.0`` and
    ``setuptools==83.1.0`` are all semantically fine and must pass, while a
    regex over the raw string rejects most of them for cosmetic reasons.
    """
    requires = _load_build_system_requires()
    parsed = [Requirement(entry) for entry in requires]
    setuptools_reqs = [r for r in parsed if canonicalize_name(r.name) == "setuptools"]
    assert setuptools_reqs, (
        "[build-system].requires has no 'setuptools' entry; PYSEC-2026-3447 "
        "(fixed in setuptools 83.0.0) requires an explicit lower-bound pin."
    )
    assert len(setuptools_reqs) == 1, (
        f"expected exactly one setuptools requirement in [build-system].requires, found {requires!r}"
    )
    requirement = setuptools_reqs[0]
    specifier_set = requirement.specifier

    lower_bounds = [
        Version(spec.version.rstrip(".*")) for spec in specifier_set if spec.operator in _LOWER_BOUND_OPERATORS
    ]
    assert lower_bounds, (
        f"[build-system].requires setuptools entry {str(requirement)!r} has no lower bound; "
        f"PYSEC-2026-3447 (fixed in setuptools {_SETUPTOOLS_SECURITY_FLOOR}) requires an explicit "
        "floor, not just an upper bound or an unpinned dependency."
    )
    effective_floor = max(lower_bounds)
    assert effective_floor >= _SETUPTOOLS_SECURITY_FLOOR, (
        f"[build-system].requires setuptools entry {str(requirement)!r} floors at {effective_floor}, "
        f"which is below the PYSEC-2026-3447 fix floor of setuptools>={_SETUPTOOLS_SECURITY_FLOOR}. "
        "Do not lower this floor without re-verifying the advisory is resolved by an earlier release."
    )
    # The property the floor exists to guarantee, asserted directly: no
    # pre-fix setuptools may satisfy the pin. Catches an exotic specifier
    # whose effective floor the operator modelling above reads too kindly.
    vulnerable = Version("82.999.999")
    assert not specifier_set.contains(vulnerable, prereleases=True), (
        f"[build-system].requires setuptools entry {str(requirement)!r} still admits {vulnerable}, "
        f"which predates the PYSEC-2026-3447 fix in setuptools {_SETUPTOOLS_SECURITY_FLOOR}."
    )


def test_dependabot_config_uses_only_values_the_pip_ecosystem_accepts() -> None:
    """GitHub rejects the whole ``dependabot.yml`` for one bad value, and Dependabot then opens nothing.

    ``versioning-strategy: widen`` is valid for npm and Composer but not for ``pip``; the file shipped with it and
    the "Dependabot" check on every pull request that touched the file said so while the weekly run silently never
    happened.  The accepted values are listed in GitHub's error message.
    """
    import yaml

    config = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    )
    accepted = {"auto", "increase", "increase-if-necessary", "lockfile-only"}
    for update in config["updates"]:
        if update["package-ecosystem"] != "pip":
            continue
        strategy = update.get("versioning-strategy")
        assert strategy is None or strategy in accepted, (
            f"versioning-strategy {strategy!r} is not accepted for the pip ecosystem ({sorted(accepted)})"
        )
    assert any(u["package-ecosystem"] == "pip" for u in config["updates"]), "the pip update block is gone"


def _load_runtime_dependencies() -> list:
    try:
        import tomllib  # type: ignore[import-not-found]
    except ModuleNotFoundError:  # pragma: no cover — Python 3.10 fallback
        try:
            import tomli as tomllib  # type: ignore[import-not-found, no-redef]
        except ModuleNotFoundError:
            pytest.skip("Neither tomllib (3.11+) nor tomli is available; runtime dependency assertion skipped.")
    pyproject_path = Path(__file__).resolve().parent.parent / "pyproject.toml"
    with pyproject_path.open("rb") as fh:
        pyproject = tomllib.load(fh)
    return pyproject.get("project", {}).get("dependencies", [])


# transformers 5.10.1 is the first installable release past three advisories that reach ForgeLM's own load and
# save path from a Hub repo: CVE-2026-4372 (5.3.0), CVE-2026-5241 (a LightGlue config.json overrides
# trust_remote_code; 5.5.0) and CVE-2026-9856 (a chat_template name used as a file name by save_pretrained;
# 5.10.0, which PyPI yanked). A floor of ">=5.3.0" was documented as "the CVE fix floor" and was not.
_TRANSFORMERS_SECURITY_FLOOR = Version("5.10.1")


def test_transformers_floor_is_past_cve_2026_5241_and_cve_2026_9856() -> None:
    """``transformers`` must not admit a release that predates the chat_template / trust_remote_code fixes."""
    found = [
        Requirement(spec)
        for spec in _load_runtime_dependencies()
        if canonicalize_name(Requirement(spec).name) == "transformers"
    ]
    assert len(found) == 1, f"expected exactly one transformers requirement in [project].dependencies, found {found!r}"
    specifier_set = found[0].specifier
    lower_bounds = [
        Version(spec.version.rstrip(".*")) for spec in specifier_set if spec.operator in _LOWER_BOUND_OPERATORS
    ]
    assert lower_bounds, f"transformers entry {str(found[0])!r} has no lower bound"
    assert max(lower_bounds) >= _TRANSFORMERS_SECURITY_FLOOR, (
        f"transformers entry {str(found[0])!r} floors at {max(lower_bounds)}, below {_TRANSFORMERS_SECURITY_FLOOR}, "
        "the first installable release past CVE-2026-5241 and CVE-2026-9856. Do not lower it without re-verifying "
        "both advisories against the release you lower it to."
    )
    for vulnerable in ("5.3.0", "5.4.0", "5.9.0", "5.10.0"):
        assert not specifier_set.contains(Version(vulnerable), prereleases=True), (
            f"transformers entry {str(found[0])!r} still admits {vulnerable}"
        )


def test_nightly_floor_job_pins_the_runtime_dependency_minimums() -> None:
    """Every ``name==X`` the nightly minimum-versions job installs is the ``>=X`` floor in pyproject.

    The job installs with ``--no-deps`` afterwards, so it can only test the documented minimum if its list is the
    same list. It is a second hand-kept copy of every floor, and it kept saying ``transformers==5.3.0`` after the
    floor was meant to be a security floor.
    """
    import re

    nightly = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "nightly.yml").read_text(
        encoding="utf-8"
    )
    step = nightly.split("Install minimum dependency versions", 1)[1].split("- name:", 1)[0]
    pins = {
        canonicalize_name(name): version for name, version in re.findall(r'"([A-Za-z0-9_.-]+)==([0-9][^"]*)"', step)
    }
    assert pins, "the nightly minimum-versions step no longer installs `name==version` pins — update this test"

    floors = {}
    for spec in _load_runtime_dependencies():
        req = Requirement(spec)
        lowers = [s.version for s in req.specifier if s.operator == ">="]
        if lowers:
            floors[canonicalize_name(req.name)] = lowers[0]

    for name, version in pins.items():
        assert name in floors, f"the nightly floor job pins {name}=={version}, which is not a runtime dependency"
        assert version == floors[name], (
            f"the nightly floor job pins {name}=={version} but pyproject.toml declares {name}>={floors[name]}; "
            "the job would test a minimum nobody documents"
        )
    assert {"torch", "transformers", "huggingface-hub", "peft", "trl"} <= set(pins)
    assert Version(pins["torch"]) >= Version("2.7.0"), "Transformers and PEFT require torch.float8_e8m0fnu"


def _lint_job_pins() -> dict[str, Requirement]:
    """Requirements the ci.yml lint job installs directly.

    The lint job deliberately does NOT ``pip install -e ".[dev]"`` — it exists
    to report in seconds without provisioning torch — so its tool versions are
    a second copy of a constraint that also lives in ``[dev]``. Two hand-kept
    copies of one literal is the drift shape this repository has already had
    rot three times, so they are compared rather than trusted.
    """
    import re

    ci = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
    for line in ci.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("run: pip install ") and "ruff" in stripped:
            specs = re.findall(r"'([^']+)'|\b([a-zA-Z0-9_.\[\]-]+[<>=!~][^\s']+)", stripped)
            reqs = [Requirement(a or b) for a, b in specs]
            return {canonicalize_name(r.name): r for r in reqs}
    raise AssertionError("ci.yml's lint job no longer has a `run: pip install …` step installing ruff")


@pytest.mark.parametrize("tool", ["ruff", "mypy"])
def test_lint_job_tool_pins_match_the_dev_extra(tool: str) -> None:
    """The formatter and type-checker that gate CI must be the ones ``[dev]`` installs.

    ``ci.yml`` installed a bare ``pip install ruff`` for a long time. ruff
    0.16.0 then began formatting Python blocks inside Markdown, taking
    ``ruff format --check .`` from 277 files to 562 — 32 of which were
    suddenly "unformatted" on a tree nobody had touched. An unpinned formatter
    in a blocking job means any upstream release can redden CI with no commit
    behind it, and a contributor running the documented gauntlet with a
    different resolution sees a different answer than the gate does.

    Adopting a formatter major should be a reviewed diff, not an ambush.
    """
    dev = {
        canonicalize_name(Requirement(spec).name): Requirement(spec) for spec in _load_optional_dependencies()["dev"]
    }
    ci = _lint_job_pins()
    name = canonicalize_name(tool)

    assert name in dev, f"{tool} is installed by the ci.yml lint job but is not in the [dev] extra"
    assert name in ci, f"{tool} is in the [dev] extra but the ci.yml lint job no longer installs it"
    assert str(dev[name].specifier) == str(ci[name].specifier), (
        f"{tool} is constrained as {str(dev[name].specifier)!r} in [dev] but "
        f"{str(ci[name].specifier)!r} in ci.yml's lint job. The job gates every PR, so a "
        "divergence means CI and contributors run different versions of the same tool."
    )
    assert str(dev[name].specifier).count(",") >= 1, (
        f"{tool} carries no upper bound ({str(dev[name].specifier)!r}). A blocking gate whose tool "
        "is unpinned can go red on an unchanged tree the day upstream ships a release."
    )


def test_the_shadow_check_sees_a_nested_shadow(tmp_path: Path) -> None:
    """Negative control: the recursive scan must flag a shadow below the top level."""
    nested = tmp_path / "forgelm" / "cli" / "subcommands" / "_thing"
    nested.mkdir(parents=True)
    (nested / "__init__.py").write_text("")
    (nested.parent / "_thing.py").write_text("")
    found = [
        d
        for d in (tmp_path / "forgelm").rglob("*")
        if d.is_dir() and (d / "__init__.py").exists() and (d.parent / f"{d.name}.py").exists()
    ]
    assert found == [nested]


def test_bandit_pin_matches_the_dev_and_security_extras() -> None:
    """``bandit`` gates CI in its own job, so its pin is a third hand-kept copy.

    The ruff/mypy parity test covers the lint job only. bandit is installed by a
    different step, and a scanner major can redden a blocking gate with no commit on
    this side — the same ambush the other pins are compared to prevent.
    """
    import re

    ci_text = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    found = re.findall(r"pip install '(bandit\[toml\][^']+)'", ci_text)
    assert found, "ci.yml no longer installs bandit via `pip install 'bandit[toml]…'` — update this test"
    ci_spec = {str(Requirement(spec).specifier) for spec in found}
    extras = _load_optional_dependencies()
    for extra in ("dev", "security"):
        pins = {
            str(Requirement(spec).specifier)
            for spec in extras[extra]
            if canonicalize_name(Requirement(spec).name) == "bandit"
        }
        assert pins, f"[{extra}] no longer lists bandit"
        assert pins == ci_spec, f"bandit is {pins} in [{extra}] but {ci_spec} in ci.yml"


def test_no_module_shadows_a_sub_package() -> None:
    """No ``forgelm/<name>.py`` may sit beside a ``forgelm/<name>/`` package.

    Every ``module.py`` -> ``module/`` split in this project leaves the old
    file one careless command away from returning: a ``git checkout <old-ref>
    -- forgelm/verify.py`` taken to compare against the split, an unpruned
    ``build/`` directory, a bad merge resolution. It happened during Phase 16
    S1 — a stale ``build/lib`` put BOTH ``forgelm/verify.py`` and
    ``forgelm/verify/`` into a locally-built wheel, and separately the old
    module was restored into the checkout and staged.

    Python resolves the package over the module, so nothing crashes and no
    test fails; the shadow is invisible until a wheel ships two copies of the
    same import path and a consumer's resolution order decides which one they
    get. Cheap to assert, silent to miss.
    """
    package_root = Path(__file__).resolve().parents[1] / "forgelm"
    # Recursive: the splits are not all top-level (``cli/subcommands/``, ``safety/``,
    # ``data_audit/``...), and a shadow beside a nested package is the same silent
    # two-copies-in-a-wheel hazard that a top-level one is.
    shadows = sorted(
        f"{directory.parent.relative_to(package_root.parent).as_posix()}/{directory.name}.py "
        f"shadows {directory.relative_to(package_root.parent).as_posix()}/"
        for directory in package_root.rglob("*")
        if directory.is_dir()
        and "__pycache__" not in directory.parts
        and (directory / "__init__.py").exists()
        and (directory.parent / f"{directory.name}.py").exists()
    )
    assert not shadows, (
        f"a module is shadowing a sub-package of the same name: {shadows}. "
        "Delete the leftover module — Python imports the package, so this fails silently until "
        "a built distribution carries both."
    )
