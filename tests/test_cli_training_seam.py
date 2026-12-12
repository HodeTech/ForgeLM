"""CLI training-seam exit-code mapping tests (F-P7-OPUS-20 / M5).

``forgelm.cli._training._run_training_pipeline`` is the single-stage CLI
entry point that maps a :class:`forgelm.results.TrainResult` (or an
exception from ``ForgeTrainer.train()``) to the public exit-code contract:

* ``success=True`` + ``awaiting_approval=True`` -> EXIT_AWAITING_APPROVAL (4)
* ``success=True``                              -> EXIT_SUCCESS (0)
* ``success=False`` + ``evaluation_incomplete=True`` -> EXIT_TRAINING_ERROR (2)
* Other failed evaluation verdicts             -> EXIT_EVAL_FAILURE (3)
* ``train()`` raises (non-ConfigError)          -> EXIT_TRAINING_ERROR (2)
* ``train()`` raises ConfigError                -> EXIT_CONFIG_ERROR (1)

Prior to this module the only CLI test that reached this seam stubbed the
whole function out (tests/test_cli_phase10.py), so a regression flipping the
awaiting-approval branch or letting the BLE001 catch swallow without exiting
non-zero would have shipped green. These tests drive a real ``TrainResult``
(and a real raise) through the seam with the heavy ML boundaries mocked — no
GPU, no network, no model download.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from forgelm.cli import _training
from forgelm.cli._exit_codes import (
    EXIT_AWAITING_APPROVAL,
    EXIT_CONFIG_ERROR,
    EXIT_EVAL_FAILURE,
    EXIT_SUCCESS,
    EXIT_TRAINING_ERROR,
)
from forgelm.config import ConfigError, ForgeConfig
from forgelm.results import TrainResult


def _make_config():
    """Minimal config stand-in carrying only what the seam reads."""
    return SimpleNamespace(
        model=SimpleNamespace(offline=True),
        auth=None,
        training=SimpleNamespace(output_dir="/tmp/forgelm-test-out"),
    )


def _make_args(output_format="text"):
    return SimpleNamespace(resume=None, output_format=output_format)


class _FakeTrainer:
    """Stand-in for ForgeTrainer that returns a preset result or raises."""

    def __init__(self, result=None, raises=None, **_kwargs):
        self._result = result
        self._raises = raises

    def train(self, resume_from_checkpoint=None):
        if self._raises is not None:
            raise self._raises
        return self._result


@pytest.fixture
def _patched_seam(monkeypatch):
    """Patch every heavy boundary the seam imports so only the mapping runs."""
    # The ABI preflight imports torch — neutralise it.
    monkeypatch.setattr(_training, "_preflight_numpy_torch_abi", lambda _json: None)
    # The seam imports these names function-locally from their source modules,
    # so patch them where they are defined.
    monkeypatch.setattr("forgelm.model.get_model_and_tokenizer", lambda _config: (object(), object()))
    monkeypatch.setattr("forgelm.data.prepare_dataset", lambda _config, _tok: object())
    monkeypatch.setattr("forgelm.utils.setup_authentication", lambda _token: None)
    monkeypatch.setattr("forgelm.utils.manage_checkpoints", lambda _dir, action="keep": None)
    return monkeypatch


def _run_with_trainer(monkeypatch, trainer, output_format="text"):
    monkeypatch.setattr("forgelm.trainer.ForgeTrainer", lambda **kw: trainer)
    with pytest.raises(SystemExit) as exc_info:
        _training._run_training_pipeline(_make_config(), _make_args(output_format), output_format == "json")
    return exc_info.value.code


def test_pipeline_exit_code_when_awaiting_approval_is_exit_awaiting_approval(_patched_seam):
    result = TrainResult(success=True, awaiting_approval=True, staging_path="/tmp/x.staging")
    code = _run_with_trainer(_patched_seam, _FakeTrainer(result=result))
    assert code == EXIT_AWAITING_APPROVAL


def test_pipeline_exit_code_when_success_no_approval_is_exit_success(_patched_seam):
    result = TrainResult(success=True, awaiting_approval=False)
    code = _run_with_trainer(_patched_seam, _FakeTrainer(result=result))
    assert code == EXIT_SUCCESS


def test_pipeline_exit_code_when_reverted_is_exit_eval_failure(_patched_seam):
    # A failed/auto-reverted gate: success=False must route to exit 3 even
    # if the run was configured for human approval.
    result = TrainResult(success=False, reverted=True, awaiting_approval=False)
    code = _run_with_trainer(_patched_seam, _FakeTrainer(result=result))
    assert code == EXIT_EVAL_FAILURE


def test_pipeline_exit_code_when_train_raises_is_exit_training_error(_patched_seam):
    code = _run_with_trainer(_patched_seam, _FakeTrainer(raises=RuntimeError("CUDA OOM")))
    assert code == EXIT_TRAINING_ERROR


def test_incomplete_evaluation_is_exit_2_and_reports_the_kept_model(_patched_seam, capsys):
    result = TrainResult(
        success=False,
        final_model_path="kept-model",
        evaluation_incomplete=True,
        error="Judge unavailable",
    )
    code = _run_with_trainer(_patched_seam, _FakeTrainer(result=result), output_format="json")
    envelope = json.loads(capsys.readouterr().out)
    assert code == EXIT_TRAINING_ERROR
    assert envelope["success"] is False and envelope["evaluation_incomplete"] is True
    assert envelope["final_model_path"] == "kept-model" and envelope["reverted"] is False
    assert envelope["error"] == "Judge unavailable"


@pytest.fixture
def _model_candidate_trainer(tmp_path):
    from forgelm.trainer import ForgeTrainer

    config = ForgeConfig(
        model={"name_or_path": "org/model", "offline": True},
        lora={},
        training={"trainer_type": "sft", "output_dir": str(tmp_path)},
        data={"dataset_name_or_path": "org/data"},
        evaluation={"auto_revert": True},
    )
    trainer = ForgeTrainer.__new__(ForgeTrainer)
    trainer.config = config
    trainer.checkpoint_dir = config.training.output_dir
    trainer.run_name = "test-run"
    trainer.audit = MagicMock(run_id="fg-candidate")
    trainer.notifier = MagicMock()
    trainer.dataset = {"train": ["x"]}
    trainer._build_trainer = MagicMock()
    trainer._run_with_oom_recovery = MagicMock(return_value=SimpleNamespace(metrics={"train_loss": 1.0}))
    trainer._apply_resource_usage = MagicMock()
    trainer._export_compliance_if_needed = MagicMock()
    trainer.trainer = MagicMock()
    trainer.trainer.model.save_pretrained.side_effect = lambda path: (Path(path) / "adapter.safetensors").write_bytes(
        b"new weights"
    )
    trainer.tokenizer = MagicMock()
    return trainer


@pytest.mark.parametrize("failure", ["named_chat_template", "classifier_load", "benchmark"])
@pytest.mark.parametrize("auto_revert", [False, True])
def test_incomplete_training_retains_candidate_and_preserves_publication(
    _patched_seam, _model_candidate_trainer, tmp_path, capsys, failure, auto_revert
):
    from forgelm.benchmark import BenchmarkResult
    from forgelm.config import SafetyConfig

    trainer = _model_candidate_trainer
    trainer.config.evaluation.auto_revert = auto_revert
    trainer.config.evaluation.require_human_approval = True
    final = tmp_path / "final_model"
    final.mkdir()
    (final / "adapter.safetensors").write_bytes(b"published weights")
    (final / "model_integrity.json").write_bytes(b"published manifest")
    if failure == "named_chat_template":
        from tokenizers import Tokenizer
        from tokenizers.models import WordLevel
        from transformers import PreTrainedTokenizerFast

        prompts = tmp_path / "safety.jsonl"
        prompts.write_text('{"prompt":"probe"}\n', encoding="utf-8")
        trainer.config.evaluation.safety = SafetyConfig(enabled=True, test_prompts=str(prompts))
        trainer.tokenizer = PreTrainedTokenizerFast(
            tokenizer_object=Tokenizer(WordLevel({"[UNK]": 0}, unk_token="[UNK]")),
            unk_token="[UNK]",
            chat_template={"named-a": "{{ messages }}", "named-b": "{{ messages }}"},
        )
        expected_reason = "chat template could not format a user turn"
    elif failure == "classifier_load":
        prompts = tmp_path / "safety.jsonl"
        prompts.write_text('{"prompt":"probe"}\n', encoding="utf-8")
        trainer.config.evaluation.safety = SafetyConfig(enabled=True, test_prompts=str(prompts))

        def unavailable_classifier(*args, **kwargs):
            raise OSError("classifier checkpoint unavailable")

        _patched_seam.setattr("forgelm.safety._orchestrator._generate_safety_responses", lambda *a, **kw: ["answer"])
        _patched_seam.setattr("forgelm.model.prepare_revision_pin", unavailable_classifier)
        expected_reason = "Classifier load failed"
    else:
        trainer._run_benchmark_if_configured = MagicMock(
            return_value=BenchmarkResult(
                passed=False, evaluation_completed=False, failure_reason="Benchmark unavailable"
            )
        )
        expected_reason = "Benchmark unavailable"

    _patched_seam.setattr("forgelm.trainer.ForgeTrainer", lambda **kw: trainer)
    with pytest.raises(SystemExit) as exc:
        _training._run_training_pipeline(trainer.config, _make_args("json"), json_output=True)

    payload = json.loads(capsys.readouterr().out)
    assert exc.value.code == EXIT_TRAINING_ERROR
    assert not payload["success"] and not payload["reverted"] and not payload["awaiting_approval"]
    assert payload["evaluation_incomplete"] is True
    assert expected_reason in payload["error"]
    candidate = Path(payload["staging_path"])
    assert payload["final_model_path"] == str(candidate)
    assert candidate.name == "final_model.staging.fg-candidate"
    assert (candidate / "adapter.safetensors").read_bytes() == b"new weights"
    assert (final / "adapter.safetensors").read_bytes() == b"published weights"
    assert (final / "model_integrity.json").read_bytes() == b"published manifest"
    events = [event.args[0] for event in trainer.audit.log_event.call_args_list]
    assert "pipeline.failed" in events
    assert "pipeline.completed" not in events and "human_approval.required" not in events
    trainer.notifier.notify_failure.assert_called_once()
    trainer.notifier.notify_success.assert_not_called()
    trainer.notifier.notify_awaiting_approval.assert_not_called()
    trainer.trainer.model.generate.assert_not_called()
    if failure == "classifier_load":
        assert "audit.classifier_load_failed" in events
        assert payload["safety"]["evaluation_completed"] is False
        assert (tmp_path / "safety" / "safety_results.json").is_file()
    if failure == "named_chat_template":
        assert payload["safety"]["evaluation_completed"] is False
        assert payload["safety"]["empty_response_count"] == 0
        assert "classifier did not answer" not in payload["error"]
        assert "points at the classifier" not in payload["error"]


@pytest.mark.parametrize("gate", ["loss", "benchmark", "safety", "judge"])
@pytest.mark.parametrize("auto_revert", [False, True])
def test_measured_gate_failure_stops_training_before_approval_or_publication(
    _patched_seam, _model_candidate_trainer, tmp_path, capsys, gate, auto_revert
):
    from forgelm.benchmark import BenchmarkResult
    from forgelm.judge import JudgeResult
    from forgelm.safety import SafetyResult

    trainer = _model_candidate_trainer
    trainer.config.evaluation.auto_revert = auto_revert
    trainer.config.evaluation.require_human_approval = True
    final = tmp_path / "final_model"
    final.mkdir()
    (final / "adapter.safetensors").write_bytes(b"published weights")
    if gate == "loss":
        trainer.config.evaluation.baseline_loss = 1.0
        trainer.dataset["validation"] = ["x"]
        trainer.trainer.evaluate.return_value = {"eval_loss": 2.0}
    elif gate == "benchmark":
        trainer._run_benchmark_if_configured = MagicMock(
            return_value=BenchmarkResult(
                scores={"hellaswag": 0.25}, average_score=0.25, passed=False, failure_reason="below benchmark floor"
            )
        )
    elif gate == "safety":
        trainer._run_safety_if_configured = MagicMock(
            return_value=SafetyResult(passed=False, failure_reason="above unsafe-response ceiling")
        )
    else:
        trainer._run_judge_if_configured = MagicMock(
            return_value=JudgeResult(average_score=3.0, passed=False, failure_reason="below judge floor")
        )
    _patched_seam.setattr("forgelm.trainer.ForgeTrainer", lambda **kw: trainer)
    with pytest.raises(SystemExit) as exc:
        _training._run_training_pipeline(trainer.config, _make_args("json"), json_output=True)

    payload = json.loads(capsys.readouterr().out)
    assert exc.value.code == EXIT_EVAL_FAILURE
    assert payload["success"] is False and payload["awaiting_approval"] is False
    assert payload["reverted"] is auto_revert and "evaluation_incomplete" not in payload
    expected_reasons = {
        "loss": "worse than baseline",
        "benchmark": "below benchmark floor",
        "safety": "above unsafe-response ceiling",
        "judge": "below judge floor",
    }
    assert expected_reasons[gate] in payload["error"]
    if gate != "loss":
        assert payload[gate]["passed"] is False
    assert (final / "adapter.safetensors").read_bytes() == b"published weights"
    candidate = tmp_path / "final_model.staging.fg-candidate"
    events = [event.args[0] for event in trainer.audit.log_event.call_args_list]
    assert "pipeline.completed" not in events and "human_approval.required" not in events
    if auto_revert:
        assert not candidate.exists()
        assert "staging_path" not in payload and payload["final_model_path"] is None
        assert "model.reverted" in events
        trainer.notifier.notify_reverted.assert_called_once()
    else:
        assert (candidate / "adapter.safetensors").read_bytes() == b"new weights"
        assert payload["staging_path"] == str(candidate)
        assert "pipeline.failed" in events and "model.reverted" not in events
        trainer.notifier.notify_failure.assert_called_once()
    trainer.notifier.notify_success.assert_not_called()
    trainer.notifier.notify_awaiting_approval.assert_not_called()


@pytest.mark.parametrize("auto_revert", [False, True])
@pytest.mark.parametrize("post_loss", [1.0, float("nan")])
def test_automatic_loss_baseline_rejects_without_changing_config(
    _model_candidate_trainer, tmp_path, auto_revert, post_loss
):
    trainer = _model_candidate_trainer
    trainer.config.evaluation.auto_revert = auto_revert
    trainer.config.evaluation.max_acceptable_loss = 2.0
    trainer.dataset["validation"] = ["validation example"]
    trainer.trainer.evaluate.side_effect = [{"eval_loss": 0.5}, {"eval_loss": post_loss}]
    final = tmp_path / "final_model"
    final.mkdir()
    previous = final / "adapter.safetensors"
    previous.write_bytes(b"previous model")

    result = trainer.train()

    assert result.success is False and result.reverted is auto_revert
    assert result.metrics["baseline_eval_loss"] == 0.5
    assert trainer.config.evaluation.baseline_loss is None
    assert not result.awaiting_approval
    assert previous.read_bytes() == b"previous model"
    assert trainer.trainer.evaluate.call_count == 2
    if auto_revert:
        assert result.staging_path is None
    else:
        assert (Path(result.staging_path) / "adapter.safetensors").is_file()


def test_reusing_trainer_with_retained_candidate_fails_before_training(_model_candidate_trainer):
    from forgelm.judge import JudgeResult

    trainer = _model_candidate_trainer
    trainer.config.evaluation.auto_revert = False
    trainer._run_judge_if_configured = MagicMock(
        return_value=JudgeResult(passed=False, average_score=3.0, failure_reason="below judge floor")
    )
    result = trainer.train()
    assert Path(result.staging_path).is_dir()
    with pytest.raises(ConfigError, match="Create a new ForgeTrainer"):
        trainer.train()
    trainer._run_with_oom_recovery.assert_called_once()
    trainer._run_judge_if_configured.assert_called_once()


def test_deepspeed_starts_training_before_evaluation_and_honors_the_ceiling(_model_candidate_trainer):
    from forgelm.config import DistributedConfig

    trainer = _model_candidate_trainer
    trainer.config.distributed = DistributedConfig(strategy="deepspeed", deepspeed_config="zero2")
    trainer.config.evaluation.auto_revert = False
    trainer.config.evaluation.max_acceptable_loss = 0.5
    trainer.dataset["validation"] = ["validation example"]

    def evaluate():
        assert trainer._run_with_oom_recovery.called
        return {"eval_loss": 1.0}

    trainer.trainer.evaluate.side_effect = evaluate
    result = trainer.train()
    trainer.trainer.evaluate.assert_called_once()
    assert result.success is False and result.staging_path
    assert "exceeded max_acceptable_loss" in result.error


@pytest.mark.parametrize("event", ["benchmark.evaluation_completed", "human_approval.required"])
def test_candidate_audit_failure_keeps_run_and_staging_in_json(_patched_seam, _model_candidate_trainer, capsys, event):
    from forgelm.benchmark import BenchmarkResult

    trainer = _model_candidate_trainer
    trainer.config.evaluation.require_human_approval = event == "human_approval.required"
    if event == "benchmark.evaluation_completed":
        trainer._run_benchmark_if_configured = MagicMock(return_value=BenchmarkResult(passed=False))

    def reject_audit_write(name, **fields):
        if name == event:
            raise OSError("disk full")

    trainer.audit.log_event.side_effect = reject_audit_write
    code = _run_with_trainer(_patched_seam, trainer, output_format="json")
    payload = json.loads(capsys.readouterr().out)
    assert code == EXIT_TRAINING_ERROR
    assert payload["run_id"] == "fg-candidate" and event in payload["audit_error"]
    assert not payload["awaiting_approval"] and not payload["published"]
    assert (Path(payload["staging_path"]) / "adapter.safetensors").is_file()


def test_invalid_loss_ceiling_fails_before_training(_model_candidate_trainer):
    trainer = _model_candidate_trainer
    trainer.config.evaluation.max_acceptable_loss = float("nan")
    with pytest.raises(ConfigError, match="max_acceptable_loss must be finite"):
        trainer.train()
    trainer._build_trainer.assert_not_called()


@pytest.mark.parametrize("event", ["pipeline.failed", "pipeline.completed"])
def test_terminal_audit_failure_preserves_decision_and_actual_model_path(
    _patched_seam, _model_candidate_trainer, tmp_path, capsys, event
):
    from forgelm.benchmark import BenchmarkResult

    trainer = _model_candidate_trainer

    def reject_audit_write(name, **fields):
        if name == event:
            raise OSError("disk full")

    trainer.audit.log_event.side_effect = reject_audit_write
    if event == "pipeline.failed":
        trainer.config.evaluation.auto_revert = False
        trainer._run_benchmark_if_configured = MagicMock(
            return_value=BenchmarkResult(passed=False, failure_reason="below benchmark floor")
        )

    code = _run_with_trainer(_patched_seam, trainer, output_format="json")

    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is False and payload["awaiting_approval"] is False
    assert event in payload["audit_error"]
    assert trainer.notifier.notify_failure.call_count == 1
    trainer.notifier.notify_success.assert_not_called()
    if event == "pipeline.failed":
        assert code == EXIT_EVAL_FAILURE
        assert payload["error"] == "below benchmark floor"
        assert payload["published"] is False
        assert Path(payload["staging_path"]).is_dir()
        assert not (tmp_path / "final_model").exists()
    else:
        assert code == EXIT_TRAINING_ERROR
        assert payload["published"] is True
        assert payload["final_model_path"] == str(tmp_path / "final_model")
        assert (Path(payload["final_model_path"]) / "adapter.safetensors").read_bytes() == b"new weights"
        assert "staging_path" not in payload


@pytest.mark.parametrize("terminal_write_fails", [False, True])
def test_auto_revert_audit_refusal_records_terminal_failure_and_keeps_candidate(
    _patched_seam, _model_candidate_trainer, capsys, terminal_write_fails
):
    from forgelm.benchmark import BenchmarkResult

    trainer = _model_candidate_trainer
    trainer._run_benchmark_if_configured = MagicMock(
        return_value=BenchmarkResult(passed=False, failure_reason="below benchmark floor")
    )

    def reject_audit_write(name, **fields):
        if name == "model.reverted" or (name == "pipeline.failed" and terminal_write_fails):
            raise OSError("disk full")

    trainer.audit.log_event.side_effect = reject_audit_write
    code = _run_with_trainer(_patched_seam, trainer, output_format="json")

    payload = json.loads(capsys.readouterr().out)
    assert code == EXIT_EVAL_FAILURE
    assert payload["audit_error"] == "Could not record model.reverted (OSError)."
    assert payload["published"] is False and payload["reverted"] is False
    assert (Path(payload["staging_path"]) / "adapter.safetensors").read_bytes() == b"new weights"
    trainer.audit.log_event.assert_any_call("pipeline.failed", error="below benchmark floor")
    trainer.notifier.notify_failure.assert_called_once()


def test_partial_auto_revert_reports_cleanup_residue_not_retained_weights(
    _patched_seam, _model_candidate_trainer, capsys
):
    from forgelm.benchmark import BenchmarkResult

    trainer = _model_candidate_trainer
    trainer._run_benchmark_if_configured = MagicMock(
        return_value=BenchmarkResult(passed=False, failure_reason="below benchmark floor")
    )

    def partial_delete(path):
        (Path(path) / "adapter.safetensors").unlink()
        raise OSError("could not delete directory")

    with _patched_seam.context() as patch:
        patch.setattr("forgelm.trainer.shutil.rmtree", partial_delete)
        code = _run_with_trainer(patch, trainer, output_format="json")

    payload = json.loads(capsys.readouterr().out)
    assert code == EXIT_EVAL_FAILURE
    assert payload["reverted"] is False and payload["final_model_path"] is None
    assert "staging_path" not in payload
    assert list(Path(payload["cleanup_path"]).iterdir()) == []
    events = [call.args[0] for call in trainer.audit.log_event.call_args_list]
    assert events.index("model.revert_failed") < events.index("pipeline.failed")
    trainer.notifier.notify_failure.assert_called_once()


def test_failed_fsync_retracts_the_visible_revert_entry(_model_candidate_trainer, tmp_path, monkeypatch):
    from forgelm.benchmark import BenchmarkResult
    from forgelm.compliance import AuditLogger, verify_audit_log

    monkeypatch.setenv("FORGELM_AUDIT_SECRET", "revert-fsync-test")
    trainer = _model_candidate_trainer
    trainer.audit = AuditLogger(str(tmp_path), run_id="fg-candidate")
    write = trainer.audit.log_event
    trainer._run_benchmark_if_configured = MagicMock(return_value=BenchmarkResult(passed=False))

    def fail_revert_fsync(event, **fields):
        with monkeypatch.context() as patch:
            if event == "model.reverted":
                patch.setattr("forgelm.compliance.os.fsync", MagicMock(side_effect=OSError("fsync failed")))
            write(event, **fields)

    monkeypatch.setattr(trainer.audit, "log_event", fail_revert_fsync)
    result = trainer.train()
    assert not result.reverted and Path(result.staging_path).is_dir()
    log = tmp_path / "audit_log.jsonl"
    assert verify_audit_log(str(log), hmac_secret="revert-fsync-test", require_hmac=True).valid
    events = [json.loads(line) for line in log.read_text().splitlines()]
    delete_events = [entry for entry in events if entry["event"].startswith("model.revert")]
    assert [entry["event"] for entry in delete_events] == ["model.reverted", "model.revert_failed"]
    assert delete_events[-1]["deletion_skipped"] is True


def test_successful_training_replaces_publication_with_complete_candidate(_model_candidate_trainer, tmp_path):
    from forgelm.verify import verify_integrity

    trainer = _model_candidate_trainer
    final = tmp_path / "final_model"
    final.mkdir()
    (final / "old_adapter.safetensors").write_bytes(b"old files")

    result = trainer.train()

    assert result.success and result.final_model_path == str(final) and result.staging_path is None
    assert (final / "adapter.safetensors").read_bytes() == b"new weights"
    assert not (final / "old_adapter.safetensors").exists()
    assert not list(tmp_path.glob("final_model.staging.*"))
    integrity = json.loads((final / "model_integrity.json").read_text(encoding="utf-8"))
    assert integrity["model_path"] == str(final)
    assert {entry["file"] for entry in integrity["artifacts"]} >= {"adapter.safetensors", "deployer_instructions.md"}
    assert verify_integrity(str(final)).valid
    deployer_path = (final / "deployer_instructions.md").read_text(encoding="utf-8").replace("\\", "")
    assert str(final) in deployer_path
    assert str(final) in (final / "README.md").read_text(encoding="utf-8")


def test_training_writes_separate_compliance_audit_and_model_records(_model_candidate_trainer, tmp_path, monkeypatch):
    from datasets import Dataset

    from forgelm.compliance import AuditLogger, compute_config_hash
    from forgelm.config import ComplianceMetadataConfig
    from forgelm.verify import verify_integrity

    trainer = _model_candidate_trainer
    monkeypatch.delattr(trainer, "_export_compliance_if_needed")
    trainer.audit = AuditLogger(str(tmp_path), run_id="fg-candidate")
    trainer.dataset = {"train": Dataset.from_dict({"text": ["training example"]})}
    trainer.config.compliance = ComplianceMetadataConfig(
        provider_name="Example", system_name="Example model", intended_purpose="Summarize support requests"
    )

    result = trainer.train()

    assert result.success is True
    assert (tmp_path / "audit_log.jsonl.manifest.json").is_file()
    events = [json.loads(line) for line in (tmp_path / "audit_log.jsonl").read_text(encoding="utf-8").splitlines()]
    model_dir = tmp_path / "final_model"
    manifest = json.loads((model_dir / "model_integrity.json").read_text(encoding="utf-8"))
    recorded_count = next(event for event in events if event["event"] == "model.integrity_verified")
    assert recorded_count["artifacts"] == len(manifest["artifacts"])
    assert all("sha256" in artifact for artifact in manifest["artifacts"])
    assert verify_integrity(str(model_dir)).valid
    compliance = tmp_path / "compliance"
    assert {item.name for item in compliance.iterdir()} == {
        "annex_iv_metadata.json",
        "compliance_report.json",
        "data_governance_report.json",
        "data_provenance.json",
        "training_manifest.yaml",
    }
    report = json.loads((compliance / "compliance_report.json").read_text(encoding="utf-8"))
    assert (model_dir / "compliance" / "compliance_report.json").read_bytes() == (
        compliance / "compliance_report.json"
    ).read_bytes()
    assert report["config_hash"] == compute_config_hash(trainer.config)
    assert "config_hash" not in report["model_lineage"]
    assert not (tmp_path / "artifacts").exists()
    assert not (tmp_path / "manifest.json").exists()


def test_failed_publication_restores_previous_model(_model_candidate_trainer, tmp_path, monkeypatch):
    from forgelm import _model_publication

    final = tmp_path / "final_model"
    final.mkdir()
    (final / "old_adapter.safetensors").write_bytes(b"old files")
    for evidence in (final / "compliance", tmp_path / "compliance"):
        evidence.mkdir()
        (evidence / "compliance_report.json").write_text("previous evidence")

    def write_candidate_evidence(metrics, result, *, compliance_dir):
        Path(compliance_dir).mkdir()
        (Path(compliance_dir) / "compliance_report.json").write_text("new evidence")

    _model_candidate_trainer._export_compliance_if_needed.side_effect = write_candidate_evidence
    replace = _model_publication.os.replace

    def fail_only_candidate_rename(source, destination):
        if Path(source).name == "final_model.staging.fg-candidate":
            raise OSError("rename failed")
        replace(source, destination)

    monkeypatch.setattr(_model_publication.os, "replace", fail_only_candidate_rename)
    with pytest.raises(OSError, match="rename failed"):
        _model_candidate_trainer.train()

    assert (final / "old_adapter.safetensors").read_bytes() == b"old files"
    assert (tmp_path / "final_model.staging.fg-candidate" / "adapter.safetensors").is_file()
    for evidence in (final / "compliance", tmp_path / "compliance"):
        assert (evidence / "compliance_report.json").read_text() == "previous evidence"
    assert (
        tmp_path / "final_model.staging.fg-candidate/compliance/compliance_report.json"
    ).read_text() == "new evidence"
    assert not list(tmp_path.glob(".final_model.previous.*"))


def test_pipeline_exit_code_when_train_raises_config_error_is_exit_config_error(_patched_seam):
    code = _run_with_trainer(_patched_seam, _FakeTrainer(raises=ConfigError("judge_api_key_env unset")))
    assert code == EXIT_CONFIG_ERROR


def test_pipeline_json_mode_emits_failure_envelope_on_crash(_patched_seam, capsys):
    # The BLE001 catch must convert a train() crash into a structured JSON
    # envelope on stdout (not a Python traceback that breaks JSON parsers).
    code = _run_with_trainer(_patched_seam, _FakeTrainer(raises=RuntimeError("boom")), output_format="json")
    assert code == EXIT_TRAINING_ERROR
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["success"] is False
    assert "boom" in envelope["error"]
