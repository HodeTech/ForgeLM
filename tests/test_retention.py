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
