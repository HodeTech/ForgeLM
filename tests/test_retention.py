"""Training and report decisions for the same retention policy."""

import json
import os
import time

import pytest

from forgelm._retention import _retention_preflight
from forgelm.compliance import AuditLogger
from forgelm.config import ForgeConfig
from forgelm.trainer import ForgeTrainer


def _config(minimal_config, output, mode):
    return ForgeConfig(**minimal_config(training={"output_dir": str(output)}, retention={"enforce": mode}))


@pytest.mark.parametrize("mode", ["log_only", "warn_on_excess", "block_on_excess"])
@pytest.mark.parametrize("overdue", [True, False])
def test_preflight_records_each_decision_without_deletion(tmp_path, minimal_config, caplog, mode, overdue):
    cfg = _config(minimal_config, tmp_path, mode)
    report = tmp_path / "data_audit_report.json"
    report.write_text("{}")
    if overdue:
        old = time.time() - 100 * 86400
        os.utime(report, (old, old))
    audit = AuditLogger(str(tmp_path))
    result = _retention_preflight(cfg, audit)
    blocked = overdue and mode == "block_on_excess"
    assert (result is not None) == blocked
    assert ("retention.enforce=warn_on_excess count=1" in caplog.text) == (overdue and mode == "warn_on_excess")
    if mode == "warn_on_excess" and overdue:
        assert "forgelm purge --check-policy --config CONFIG --output-dir OUTPUT_DIR" in caplog.text
    decision = json.loads((tmp_path / "audit_log.jsonl").read_text().splitlines()[0])
    assert decision["count"] == int(overdue)
    assert decision["enforce"] == mode and decision["blocked"] == blocked
    assert report.read_text() == "{}"


def test_library_rechecks_at_train_even_after_initialization(tmp_path, minimal_config):
    cfg = _config(minimal_config, tmp_path, "block_on_excess")
    trainer = ForgeTrainer(None, None, cfg, {})
    staging = tmp_path / "final_model.staging.earlier"
    staging.mkdir()
    old = time.time() - 10 * 86400
    os.utime(staging, (old, old))
    result = trainer.train()
    assert not result.success and not result.published and not result.reverted
    assert result.run_id == trainer.audit.run_id and result.config_hash and staging.is_dir()
    assert "block_on_excess" in result.error


def test_unreadable_staging_listing_cannot_pass_blocking_policy(tmp_path, minimal_config, monkeypatch):
    cfg = _config(minimal_config, tmp_path, "block_on_excess")

    def denied(path):
        raise PermissionError("cannot list staging")

    monkeypatch.setattr(os, "listdir", denied)
    with pytest.raises(PermissionError, match="cannot list staging"):
        _retention_preflight(cfg)


def test_missing_staging_target_does_not_hide_an_overdue_directory(tmp_path, minimal_config):
    cfg = _config(minimal_config, tmp_path, "block_on_excess")
    (tmp_path / "final_model.staging.gone").symlink_to(tmp_path / "absent", target_is_directory=True)
    assert _retention_preflight(cfg) is None
    old = tmp_path / "final_model.staging.old"
    old.mkdir()
    os.utime(old, (1, 1))
    assert _retention_preflight(cfg) is not None


@pytest.mark.parametrize("device", [None, "mps", "cuda"])
def test_launch_initializes_collectives_before_scanning(tmp_path, minimal_config, monkeypatch, device):
    from unittest.mock import MagicMock

    import accelerate
    import torch

    cfg = _config(minimal_config, tmp_path, "block_on_excess")
    init = MagicMock()
    monkeypatch.setattr(accelerate, "PartialState", init)
    monkeypatch.setattr(torch.distributed, "is_torchelastic_launched", lambda: True)
    monkeypatch.setattr(torch.accelerator, "is_available", lambda: device is not None)
    monkeypatch.setattr(torch.accelerator, "current_accelerator", lambda: torch.device(device))
    assert _retention_preflight(cfg) is None
    init.assert_called_once_with(cpu=device != "cuda")


def test_audit_history_does_not_age_unrelated_files(tmp_path, minimal_config):
    from forgelm._retention import _scan_retention_violations

    cfg = _config(minimal_config, tmp_path, "block_on_excess")
    log = tmp_path / "audit_log.jsonl"
    log.write_text('{"run_id":"fg-older","timestamp":"2001-01-01T00:00:00Z"}\n')
    cfg.retention.audit_log_retention_days = 0
    for name in (
        "compliance",
        "ingestion_output",
        "raw_documents",
        "final_model.staging",
        "final_model.staging.fg-new",
    ):
        (tmp_path / name).mkdir()
    report = tmp_path / "data_audit_report.json"
    report.write_text("{}")
    assert _retention_preflight(cfg) is None
    (tmp_path / "final_model.staging.fg-older").mkdir()
    for _ in range(2):
        result = _retention_preflight(cfg)
        assert result.retention_blocked
        assert [
            (v["artefact_kind"], v["age_source"]) for v in _scan_retention_violations(cfg.retention, str(tmp_path))
        ] == [("staging_dir[fg-older]", "audit")]


def test_empty_log_has_no_records_to_expire_and_first_write_does_not_change_decision(tmp_path, minimal_config):
    from forgelm._retention import _scan_retention_violations

    cfg = _config(minimal_config, tmp_path, "block_on_excess")
    cfg.retention.audit_log_retention_days = 1
    log = tmp_path / "audit_log.jsonl"
    log.touch()
    os.utime(log, (1, 1))
    assert _scan_retention_violations(cfg.retention, str(tmp_path)) == []
    assert _retention_preflight(cfg) is None
    trainer = ForgeTrainer(None, None, cfg, {})
    assert _retention_preflight(cfg, trainer.audit) is None
    assert _retention_preflight(cfg) is None
    assert _scan_retention_violations(cfg.retention, str(tmp_path)) == []


def test_overdue_log_stays_overdue_after_repeated_library_blocks(tmp_path, minimal_config):
    cfg = _config(minimal_config, tmp_path, "block_on_excess")
    cfg.retention.audit_log_retention_days = 1
    (tmp_path / "audit_log.jsonl").write_text('{"timestamp":"2001-01-01T00:00:00Z"}\n')
    for _ in range(2):
        result = ForgeTrainer(None, None, cfg, {}).train()
        assert result.retention_blocked and result.metrics == {} and not result.success


def test_disabled_horizons_skip_unreadable_audit_log(tmp_path, minimal_config):
    from forgelm._retention import _scan_retention_violations

    cfg = _config(minimal_config, tmp_path, "block_on_excess")
    (tmp_path / "audit_log.jsonl").write_bytes(b"\xff")
    cfg.retention.audit_log_retention_days = cfg.retention.staging_ttl_days = 0
    cfg.retention.ephemeral_artefact_retention_days = cfg.retention.raw_documents_retention_days = 0
    assert _scan_retention_violations(cfg.retention, str(tmp_path)) == []
    cfg.retention.audit_log_retention_days = 1
    with pytest.raises(UnicodeDecodeError):
        _scan_retention_violations(cfg.retention, str(tmp_path))


def test_normalized_staging_and_nested_pipeline_output_are_distinct(tmp_path, minimal_config):
    from forgelm._retention import _final_model_names, _pipeline_roots, _scan_retention_violations
    from forgelm.config import merge_pipeline_stage_config

    nested = tmp_path / "final_model.staging.nested"
    nested.mkdir()
    os.utime(nested, (1, 1))
    cfg = ForgeConfig(
        **minimal_config(
            training={"output_dir": str(tmp_path), "final_model_dir": "./final_model"},
            retention={"enforce": "block_on_excess"},
            pipeline={
                "stages": [
                    {"name": "first"},
                    {"name": "next", "training": {"trainer_type": "sft", "output_dir": str(nested)}},
                ]
            },
        )
    )
    stage = merge_pipeline_stage_config(cfg, cfg.pipeline.stages[0])
    assert not stage.pipeline
    assert _retention_preflight(stage) is None
    assert _retention_preflight(cfg) is None
    for name in ("final_model.staging.fg-test", "final_model.staging"):
        folder = tmp_path / name
        folder.mkdir()
        os.utime(folder, (1, 1))
    for settings in (cfg, stage):
        items = _scan_retention_violations(
            settings.retention, str(tmp_path), _final_model_names(settings), pipeline_roots=_pipeline_roots(settings)
        )
        assert [v["artefact_kind"] for v in items] == ["staging_dir", "staging_dir[fg-test]"]
