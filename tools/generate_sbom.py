#!/usr/bin/env python3
"""Emit a CycloneDX 1.5 SBOM from a pip install report or the active environment.

Release jobs pass the report from a clean wheel installation before test tools
and extras are installed. Only package identity, declared licenses and SHA-256
digests leave that report. A bare invocation still inventories the active
environment via pip list for local diagnostics. Both modes use only the stdlib.

Output schema reference: https://cyclonedx.org/docs/1.5/json/

Usage:
    python tools/generate_sbom.py --install-report report.json > sbom.json
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import platform
import re
import subprocess
import sys
import uuid
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from urllib.parse import quote


def _installed_packages() -> list[dict[str, str]]:
    """Return ``pip list --format=json`` output as a list of dicts."""
    try:
        result = subprocess.run(  # NOSONAR python:S4823; nosec B603,B607 — all args are literals / controlled
            [sys.executable, "-m", "pip", "list", "--format=json", "--disable-pip-version-check"],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        detail = f" — stderr: {stderr}" if stderr else ""
        raise RuntimeError(f"pip list failed: {exc}{detail}") from exc
    except subprocess.TimeoutExpired as exc:
        stdout = (exc.stdout or "").strip()
        stderr = (exc.stderr or "").strip()
        raise RuntimeError(f"pip list timed out: {exc}; stdout={stdout!r}; stderr={stderr!r}") from exc
    except FileNotFoundError as exc:
        raise RuntimeError(f"pip list failed: {exc}") from exc
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"pip list returned invalid JSON: {exc}") from exc
    if not isinstance(payload, list) or not all(isinstance(p, dict) for p in payload):
        raise RuntimeError(
            f"pip list returned unexpected payload shape (expected list of dicts, "
            f"got {type(payload).__name__}): {payload!r:.200}"
        )
    return payload


def _purl(name: str, ver: str) -> str:
    """Build a Package URL (purl) for a PyPI package.

    Package name is normalized per PEP 503 (runs of [-_.] → '-', lowercased)
    so ``My.Package`` and ``my-package`` produce identical purls.
    """
    # PEP 503 canonical form: collapse any run of [-_.] to a single dash,
    # then lowercase — equivalent to packaging.utils.canonicalize_name().
    normalized = re.sub(r"[-_.]+", "-", name).lower()
    return f"pkg:pypi/{normalized}@{quote(ver, safe='')}"


def _component(pkg: dict[str, str]) -> dict[str, Any]:
    name = pkg.get("name", "")
    ver = pkg.get("version", "")
    if any(not isinstance(value, str) or not value.strip() for value in (name, ver)):
        raise ValueError("Package entry is missing required 'name' or 'version' field")
    return {
        "type": "library",
        "name": name,
        "version": ver,
        "purl": _purl(name, ver),
        "bom-ref": _purl(name, ver),
    }


def _forgelm_version() -> str:
    try:
        return version("forgelm")
    except PackageNotFoundError:
        return "0.0.0+dev"


def _declared_license(metadata: dict[str, Any]) -> dict[str, Any] | None:
    """Use declared SPDX expressions first. Never guess SPDX IDs from free text."""
    expression = metadata.get("license_expression")
    if isinstance(expression, str) and expression.strip() and expression.strip().upper() != "UNKNOWN":
        return {"expression": expression.strip()}
    label = metadata.get("license")
    if isinstance(label, str) and 0 < len(label.strip()) <= 128 and len(label.strip().splitlines()) == 1:
        if label.strip().upper() != "UNKNOWN":
            return {"license": {"name": label.strip()}}
    classifiers = metadata.get("classifier", [])
    if isinstance(classifiers, list):
        names = {
            item.rsplit(" :: ", 1)[-1].strip()
            for item in classifiers
            if isinstance(item, str) and item.startswith("License :: ") and item.count(" :: ") >= 2
        }
        if len(names) == 1 and "" not in names:
            return {"license": {"name": names.pop()}}
    return None


def _report_components(path: Path) -> list[dict[str, Any]]:
    """Read pip's version 1 installation report, excluding URLs and local paths."""
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot read pip install report: {exc}") from exc
    if not isinstance(report, dict) or report.get("version") != "1" or not isinstance(report.get("install"), list):
        raise ValueError("expected a version 1 pip install report with an install list")
    components = []
    for entry in report["install"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("metadata"), dict):
            raise ValueError("missing package metadata in pip install report")
        metadata = entry["metadata"]
        component = _component(metadata)
        declared = _declared_license(metadata)
        if declared:
            component["licenses"] = [declared]
        archive = entry
        for key in ("download_info", "archive_info", "hashes"):
            archive = archive.get(key, {})
            if not isinstance(archive, dict):
                raise ValueError(f"invalid {key} in pip install report")
        if "sha256" in archive:
            digest = archive["sha256"]
            if (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(c not in "0123456789abcdefABCDEF" for c in digest)
            ):
                raise ValueError("invalid archive SHA-256 in pip install report")
            component["hashes"] = [{"alg": "SHA-256", "content": digest.lower()}]
        components.append(component)
    return components


def build_sbom(install_report: Path | None = None) -> dict[str, Any]:
    """Describe ForgeLM once as the root and sort dependencies by canonical purl."""
    now = _dt.datetime.now(tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    packages = _report_components(install_report) if install_report else [_component(p) for p in _installed_packages()]
    by_name = {}
    for package in packages:
        key = package["purl"].split("@", 1)[0]
        if key in by_name:
            raise ValueError(f"duplicate distribution in package inventory: {key}")
        by_name[key] = package
    root = by_name.pop("pkg:pypi/forgelm", None)
    if root is None:
        if install_report:
            raise ValueError("pip install report must include the ForgeLM wheel")
        root = _component({"name": "forgelm", "version": _forgelm_version()})
    root["type"] = "application"
    components = sorted(by_name.values(), key=lambda c: c["bom-ref"])
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "timestamp": now,
            # CycloneDX 1.5 introduces the object-shaped ``tools`` payload
            # (``{"components": [...]}``).  The plain-array form is the
            # 1.4-and-earlier shape, kept readable by 1.5 consumers but flagged
            # as deprecated.  Emit the 1.5-native form so downstream tooling
            # (Dependency-Track ≥4.10 etc.) does not log a deprecation warning.
            "tools": {
                "components": [
                    {
                        "type": "application",
                        "author": "ForgeLM",
                        "name": "generate_sbom.py",
                        "version": "1.0.0",
                    }
                ]
            },
            "component": root,
            "properties": [
                {"name": "python:version", "value": platform.python_version()},
                {"name": "python:implementation", "value": platform.python_implementation()},
                {"name": "platform:system", "value": platform.system()},
                {"name": "platform:release", "value": platform.release()},
                {"name": "platform:machine", "value": platform.machine()},
            ],
        },
        "components": components,
    }


_EXIT_SUCCESS = 0
_EXIT_CONFIG_ERROR = 1  # invalid input / missing data
_EXIT_RUNTIME_ERROR = 2  # subprocess / I/O / JSON parse failure


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install-report", type=Path, help="pip --report from a clean wheel installation")
    args = parser.parse_args()
    try:
        sbom = build_sbom(args.install_report)
    except ValueError as exc:
        print(f"error: invalid input — {exc}", file=sys.stderr)
        return _EXIT_CONFIG_ERROR
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return _EXIT_RUNTIME_ERROR
    # ``BrokenPipeError`` (an ``OSError`` subclass) fires when the consumer of
    # our stdout closes the pipe early — e.g. ``generate_sbom.py | head``.
    # Without an explicit catch, Python turns that into an uncaught exception
    # at interpreter shutdown and exits non-zero, breaking the documented
    # exit-code contract for downstream automation.  Other ``OSError``
    # variants (ENOSPC on a redirect target, write-after-close on a teed pipe)
    # land in the same bucket — operator-actionable I/O failure → runtime err.
    try:
        # Keep redirected output portable across Windows runner code pages.
        json.dump(sbom, sys.stdout, indent=2, sort_keys=False, ensure_ascii=True, allow_nan=False)
        sys.stdout.write("\n")
    except OSError as exc:
        # ``stderr`` is the right channel here: stdout is the SBOM payload and
        # we just established it is unwritable.
        print(f"error: failed to write SBOM to stdout — {exc}", file=sys.stderr)
        return _EXIT_RUNTIME_ERROR
    return _EXIT_SUCCESS


if __name__ == "__main__":
    raise SystemExit(main())
