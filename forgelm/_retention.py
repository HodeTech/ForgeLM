"""GDPR Article 5(1)(e) retention reporting and read-only training preflight."""

from __future__ import annotations

import json
import logging
import os
import stat
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .results import TrainResult

logger = logging.getLogger("forgelm._retention")

# ``training.final_model_dir`` default.  A run writes its model to ``<output_dir>/<final_model_dir>`` and, while
# ``require_human_approval`` holds it back, to the sibling ``<final_model_dir>.staging.<run_id>``.
_DEFAULT_FINAL_MODEL_DIR = "final_model"


def _training_trees(config_loaded: Optional[Any]) -> List[Tuple[str, str]]:
    """``(output_dir, final_model_dir)`` of every training run the loaded config describes."""
    stages = getattr(getattr(config_loaded, "pipeline", None), "stages", None) or []
    blocks = [getattr(config_loaded, "training", None), *(getattr(stage, "training", None) for stage in stages)]
    return [(block.output_dir, block.final_model_dir) for block in blocks if block is not None]


def _final_model_names(config_loaded: Optional[Any]) -> List[str]:
    """Model directory names a run may have left a staging sibling for: the config's, then the default."""
    names = [model_dir for _output_dir, model_dir in _training_trees(config_loaded)]
    return list(dict.fromkeys(os.path.normpath(name) for name in [*names, _DEFAULT_FINAL_MODEL_DIR]))


def _pipeline_roots(config: Any) -> Tuple[str, ...]:
    """Keep stage output roots distinct from similarly named staging siblings."""
    pipeline = getattr(config, "pipeline", None)
    if not pipeline:
        return getattr(config, "_pipeline_output_dirs", ())
    return (pipeline.output_dir, *((stage.training or config.training).output_dir for stage in pipeline.stages))


def _retention_preflight(config: Any, audit: Optional[Any] = None) -> Optional[TrainResult]:
    """Stop an overdue run before CLI data loading and recheck at the library training boundary.

    Without a trainer, only an early veto is recorded. Otherwise the trainer owns
    the decision, so a successful run has one audit event even when called via CLI.
    """
    policy = getattr(config, "retention", None)
    if policy is None or (audit is None and policy.enforce != "block_on_excess"):
        return None
    from ._model_publication import _PublicationWorkers

    workers = _PublicationWorkers.from_launcher(config)
    return workers.on_primary(lambda: _check_on_primary(config, policy, audit))


def _check_on_primary(config: Any, policy: Any, audit: Optional[Any]) -> Optional[TrainResult]:
    """Scan, audit and decide once. The caller broadcasts both decisions and errors."""
    from .compliance import AuditLogger, compute_config_hash

    output_dir = config.training.output_dir
    violations = _scan_retention_violations(
        policy, output_dir, _final_model_names(config), pipeline_roots=_pipeline_roots(config)
    )
    blocked = bool(violations) and policy.enforce == "block_on_excess"
    if audit is None:
        if not blocked:
            return None
        audit = AuditLogger(output_dir)
    # Staging names and paths may identify people. Keep the audit summary aggregate.
    counts = Counter(v["artefact_kind"].partition("[")[0] for v in violations)
    audit.log_event(
        "data.retention_checked", enforce=policy.enforce, count=len(violations), by_kind=dict(counts), blocked=blocked
    )
    if violations and policy.enforce == "warn_on_excess":
        logger.warning(
            "retention.enforce=warn_on_excess count=%d by_kind=%s. Review with forgelm purge --check-policy --config CONFIG --output-dir OUTPUT_DIR.",
            len(violations),
            dict(counts),
        )
    if not blocked:
        return None
    reason = (
        f"retention.enforce=block_on_excess stopped training for {len(violations)} overdue artefact(s). "
        "Review with forgelm purge --check-policy --config CONFIG --output-dir OUTPUT_DIR."
    )
    logger.error(reason)
    audit.log_event("pipeline.failed", error=reason)
    return TrainResult(
        success=False,
        retention_blocked=True,
        error=reason,
        run_id=audit.run_id,
        config_hash=compute_config_hash(config),
    )


def _scan_retention_violations(
    retention,
    output_dir: str,
    model_names: Sequence[str] = (_DEFAULT_FINAL_MODEL_DIR,),
    *,
    pipeline_roots: Sequence[str] = (),
) -> List[Dict[str, Any]]:
    """Walk ``output_dir`` and report artefacts past their retention horizon.

    *model_names* are the ``training.final_model_dir`` values whose staging siblings
    are reported (see :func:`_final_model_names`).  ``checkpoint-*`` directories are
    deliberately not walked: no ``retention:`` horizon covers them.

    The log's first event dates only the log. An empty log holds no
    records to retain. A staging directory with a known run uses that
    run's first event. All other artefacts use their own mtime.
    """
    violations: List[Dict[str, Any]] = []
    now = time.time()
    model_names = list(dict.fromkeys(os.path.normpath(name) for name in model_names))
    roots = {os.path.normcase(os.path.abspath(root)) for root in pipeline_roots}
    audit_log_path = os.path.join(output_dir, "audit_log.jsonl")
    audit_ages = {}

    # 4-tuples: (kind, path, horizon_days, run_id_or_None).  The
    # discovery helpers tag entries with the owning run_id so the
    # per-artefact age lookup hits the right audit timestamp.
    horizons: List[Tuple[str, str, int, Optional[str]]] = [
        ("audit_log", audit_log_path, retention.audit_log_retention_days, None),
        *(
            ("staging_dir", os.path.join(output_dir, f"{name}.staging"), retention.staging_ttl_days, None)
            for name in model_names
        ),
        (
            "compliance_bundle",
            os.path.join(output_dir, "compliance"),
            retention.ephemeral_artefact_retention_days,
            None,
        ),
        (
            "data_audit_report",
            os.path.join(output_dir, "data_audit_report.json"),
            retention.ephemeral_artefact_retention_days,
            None,
        ),
    ]
    horizons.extend(_discover_per_run_staging_horizons(output_dir, retention.staging_ttl_days, model_names))
    horizons.extend(_discover_raw_documents_horizons(output_dir, retention.raw_documents_retention_days))
    if retention.audit_log_retention_days or any(run_id for _, _, _, run_id in horizons):
        audit_ages = _build_audit_age_lookup(audit_log_path, now)
    for kind, path, horizon_days, run_id in horizons:
        if horizon_days == 0 or not _exists(path):
            continue
        try:
            if kind.startswith("staging_dir") and os.path.normcase(os.path.abspath(path)) in roots:
                continue
            if kind == "audit_log":
                if None not in audit_ages:
                    continue
                age_seconds, age_source = audit_ages[None], "audit"
            else:
                age_seconds, age_source = _resolve_artefact_age(path, audit_ages, run_id, now)
        except FileNotFoundError:
            continue  # concurrently promoted or removed
        age_days = age_seconds / 86400.0
        if age_days > horizon_days:
            violations.append(
                {
                    "artefact_kind": kind,
                    "path": path,
                    "age_days": round(age_days, 1),
                    "horizon_days": horizon_days,
                    "age_source": age_source,
                }
            )
    return violations


def _parse_iso_timestamp_to_posix(ts: str) -> Optional[float]:
    """Parse an ISO-8601 timestamp string to POSIX seconds; ``None`` on failure.

    Extracted from :func:`_age_from_audit_log` so the parsing branches
    do not stack inside the file-walk loop.  Accepts both the ``Z``
    suffix shape AuditLogger emits and the ``+00:00`` form Python 3.10's
    ``datetime.fromisoformat`` requires.  Naive timestamps are treated
    as UTC (matches AuditLogger emission policy; defensive against
    external producers that drop the offset).
    """
    from datetime import datetime, timezone

    try:
        when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


def _discover_per_run_staging_horizons(
    output_dir: str, horizon_days: int, model_names: Sequence[str] = (_DEFAULT_FINAL_MODEL_DIR,)
) -> List[Tuple[str, str, int, Optional[str]]]:
    """Enumerate ``<model_name>.staging.<run_id>/`` directories next to each model
    directory so the retention scan reports each one separately.

    Returns ``[]`` when the horizon is disabled (``horizon_days == 0``)
    or the output directory does not exist. Other I/O errors propagate.

    Wave 2b Round-5 review F-W2B-PURGE: each tuple now carries the
    ``run_id`` extracted from the directory name so the caller can
    age each staging dir against *that run's* first audit event
    instead of the merged-log genesis.
    """
    if horizon_days == 0:
        return []
    discovered: List[Tuple[str, str, int, Optional[str]]] = []
    for name in model_names:
        parent, base_name = os.path.split(os.path.join(output_dir, name))
        prefix = f"{base_name}.staging."
        try:
            entries = os.listdir(parent)
        except FileNotFoundError:
            continue
        for entry in entries:
            if not entry.startswith(prefix):
                continue
            full = os.path.join(parent, entry)
            try:
                mode = os.stat(full).st_mode
            except FileNotFoundError:
                continue  # dangling link or concurrently promoted directory
            if stat.S_ISDIR(mode):
                run_id = entry[len(prefix) :]
                discovered.append((f"staging_dir[{run_id}]", full, horizon_days, run_id))
    return discovered


def _discover_raw_documents_horizons(output_dir: str, horizon_days: int) -> List[Tuple[str, str, int, Optional[str]]]:
    """Locate shared raw-document directories supplied by the operator."""
    if horizon_days == 0:
        return []
    discovered: List[Tuple[str, str, int, Optional[str]]] = []
    for candidate in ("raw_documents", "ingestion_output"):
        path = os.path.join(output_dir, candidate)
        if _exists(path):
            discovered.append((f"raw_documents[{candidate}]", path, horizon_days, None))
    return discovered


def _build_audit_age_lookup(audit_log_path: str, now: float) -> Dict[Optional[str], float]:
    """Return the first valid age per run and the log genesis age under the None key."""
    out: Dict[Optional[str], float] = {}
    try:
        with open(audit_log_path, "r", encoding="utf-8") as fh:
            for raw in fh:
                _absorb_audit_line(raw, now, out)
    except FileNotFoundError:
        return out
    return out


def _absorb_audit_line(raw: str, now: float, out: Dict[Optional[str], float]) -> None:
    """Parse one audit-log line; record genesis + per-run ages into ``out``.

    Skips blank, non-JSON, non-dict, and missing-timestamp lines.  Only
    the *first* timestamp per run_id (and the *first* timestamp overall
    for the genesis slot) is recorded — append-only invariant means
    earlier writes anchor the age.
    """
    line = raw.strip()
    if not line:
        return
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return
    if not isinstance(event, dict):
        return
    ts = event.get("timestamp")
    if not isinstance(ts, str):
        return
    posix = _parse_iso_timestamp_to_posix(ts)
    if posix is None:
        return
    age = now - posix
    if None not in out:
        out[None] = age
    run_id = event.get("run_id")
    if isinstance(run_id, str) and run_id and run_id not in out:
        out[run_id] = age


def _resolve_artefact_age(
    path: str,
    audit_ages: Dict[Optional[str], float],
    run_id: Optional[str],
    now: float,
) -> Tuple[float, str]:
    """Prefer the owning run. A new audit log must never reset an older artefact's age."""
    if run_id is not None and run_id in audit_ages:
        return audit_ages[run_id], "audit"
    return now - os.path.getmtime(path), "mtime"


def _exists(path: str) -> bool:
    """Only absence is a clean negative. Permission and other scan errors must surface."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    return True
