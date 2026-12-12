"""Unit tests for forgelm.config module."""

import logging
import os
import re
import subprocess
import sys
import warnings
from pathlib import Path

import pytest
import yaml
from packaging.version import Version
from pydantic import ValidationError

try:
    import tomllib  # Python 3.11+ stdlib.
except ModuleNotFoundError:  # pragma: no cover — 3.10 path, covered by the `dev` extra's tomli pin
    import tomli as tomllib

from forgelm.config import (
    DEPRECATION_REMOVAL_VERSION,
    BenchmarkConfig,
    ConfigError,
    EvaluationConfig,
    ForgeConfig,
    JudgeConfig,
    LoraConfigModel,
    MergeConfig,
    ModelConfig,
    MonitoringConfig,
    PipelineStage,
    SafetyConfig,
    SyntheticConfig,
    TrainingConfig,
    WebhookConfig,
    load_config,
    merge_pipeline_stage_config,
)
from tests._helpers.factories import minimal_config


class TestEvaluationPromptPreflight:
    def test_default_safety_probes_work_outside_the_checkout(self, tmp_path, monkeypatch, minimal_config):
        from forgelm._eval_inputs import _resolve_safety_probes
        from forgelm.safety._inputs import _load_safety_prompts

        monkeypatch.chdir(tmp_path)
        path = tmp_path / "run.yaml"
        path.write_text(yaml.safe_dump(minimal_config(evaluation={"safety": {"enabled": True}})), encoding="utf-8")
        config = load_config(str(path))

        resolved = Path(_resolve_safety_probes(config.evaluation.safety.test_prompts))
        assert resolved.name == "default_probes.jsonl"
        assert _load_safety_prompts(str(resolved))

    @pytest.mark.parametrize("gate,field", [("safety", "test_prompts"), ("llm_judge", "eval_dataset")])
    @pytest.mark.parametrize("contents, diagnostic", [(None, "could not be read"), ("\n", "no usable prompts")])
    def test_enabled_gate_validates_prompt_file(self, tmp_path, minimal_config, gate, field, contents, diagnostic):
        from forgelm.cli._config_load import _load_config_or_exit
        from forgelm.trainer import ForgeTrainer

        prompts = tmp_path / "probes.jsonl"
        if contents is not None:
            prompts.write_text(contents, encoding="utf-8")
        path = tmp_path / "run.yaml"
        config = minimal_config(evaluation={gate: {"enabled": True, field: str(prompts)}})
        path.write_text(yaml.safe_dump(config), encoding="utf-8")

        config = load_config(str(path))
        assert getattr(getattr(config.evaluation, gate), field) == str(prompts)
        with pytest.raises(SystemExit) as cli_error:
            _load_config_or_exit(str(path), json_output=True)
        assert cli_error.value.code == 1

        trainer = ForgeTrainer.__new__(ForgeTrainer)
        trainer.config = config
        with pytest.raises(ConfigError, match=diagnostic) as error:
            trainer.train()
        assert f"evaluation.{gate}.{field}" in str(error.value)

    def test_programmatic_fit_check_can_load_config_without_local_probes(self, tmp_path, minimal_config):
        from transformers import GPT2Config

        from forgelm.fit_check import estimate_vram

        model_dir = tmp_path / "model"
        GPT2Config(n_embd=32, n_layer=2, n_head=2, n_inner=64).save_pretrained(model_dir)
        path = tmp_path / "run.yaml"
        config = minimal_config(
            model={"name_or_path": str(model_dir)},
            evaluation={"safety": {"enabled": True, "test_prompts": str(tmp_path / "remote.jsonl")}},
        )
        path.write_text(yaml.safe_dump(config), encoding="utf-8")

        assert estimate_vram(load_config(str(path))).estimated_gb > 0

    def test_grpo_warns_about_loss_threshold_at_config_load(self, tmp_path, caplog, minimal_config):
        path = tmp_path / "run.yaml"
        data = minimal_config(training={"trainer_type": "grpo"}, evaluation={"max_acceptable_loss": 1.0})
        path.write_text(yaml.safe_dump(data), encoding="utf-8")

        load_config(str(path))

        assert "GRPO does not produce eval_loss" in caplog.text


# --- Helper ---


def _write_yaml(data: dict, path: str) -> str:
    with open(path, "w") as f:
        yaml.dump(data, f)
    return path


def _full_config() -> dict:
    """Smallest valid config dict using ``some-org/...`` names.

    Test assertions in this module reference these specific strings, so we
    pin them here on top of the shared ``minimal_config`` factory rather
    than inline an override at every call site.
    """
    return minimal_config(
        model={"name_or_path": "some-org/some-model"},
        data={"dataset_name_or_path": "some-org/some-dataset"},
    )


# --- ModelConfig ---


class TestModelConfig:
    def test_defaults(self):
        m = ModelConfig(name_or_path="org/model")
        assert m.backend == "transformers"
        assert m.load_in_4bit is True
        assert m.trust_remote_code is False
        assert m.max_length == 2048
        assert m.bnb_4bit_quant_type == "nf4"
        assert m.bnb_4bit_compute_dtype == "auto"

    def test_trust_remote_code_explicit(self):
        m = ModelConfig(name_or_path="org/model", trust_remote_code=True)
        assert m.trust_remote_code is True

    def test_unsloth_backend(self):
        m = ModelConfig(name_or_path="org/model", backend="unsloth")
        assert m.backend == "unsloth"


class TestMonitoringConfig:
    @pytest.mark.parametrize("exporter", ["prometheus", "datadog", "custom_webhook"])
    def test_exporter_declaration_warns_at_config_load(self, tmp_path, caplog, exporter):
        config_data = minimal_config(
            monitoring={
                "enabled": True,
                "metrics_export": exporter,
                "endpoint": "https://secret.example.com/private",
                "endpoint_env": "PRIVATE_MONITORING_NAME",
            }
        )
        path = _write_yaml(config_data, str(tmp_path / "monitoring.yaml"))
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            config = load_config(path)
        assert config.monitoring.metrics_export == exporter
        assert "monitoring.metrics_export" in caplog.text
        assert "declarative metadata only" in caplog.text
        assert "does not export metrics" in caplog.text
        assert "secret.example.com" not in caplog.text
        assert "PRIVATE_MONITORING_NAME" not in caplog.text
        assert sum("monitoring.metrics_export" in record.message for record in caplog.records) == 1
        for name in ("first", "second", "third"):
            merge_pipeline_stage_config(config, PipelineStage(name=name))
        assert sum("monitoring.metrics_export" in record.message for record in caplog.records) == 1

    @pytest.mark.parametrize("value", ["MON_URL", " _mon_url ", "A1"])
    def test_env_reference_is_normalized_without_resolution(self, value, monkeypatch):
        monkeypatch.setenv(value.strip(), "https://secret.example.com/token")
        assert MonitoringConfig(endpoint_env=value).endpoint_env == value.strip()

    @pytest.mark.parametrize("value", [None, "", "   ", "\t\n"])
    def test_blank_env_reference_is_absent(self, value):
        assert MonitoringConfig(endpoint_env=value).endpoint_env is None

    @pytest.mark.parametrize("value", ["env:MON_URL", "$MON_URL", "https://host/token", "MON URL", "1MON", "MÖN"])
    def test_invalid_env_reference_is_rejected(self, value):
        with pytest.raises(ValidationError, match="ASCII environment-variable name"):
            MonitoringConfig(endpoint_env=value)

    @pytest.mark.parametrize("root", [False, True], ids=["monitoring-model", "root-model"])
    def test_invalid_env_reference_diagnostics_omit_raw_input(self, root):
        monitoring = {
            "enabled": True,
            "endpoint_env": "https://user:fake-password@private.example/path?token=fake-token",
        }
        with pytest.raises(ValidationError) as exc:
            if root:
                ForgeConfig(**minimal_config(monitoring=monitoring))
            else:
                MonitoringConfig(**monitoring)
        message = str(exc.value)
        assert "endpoint_env" in message
        assert "ASCII environment-variable name" in message
        for secret in ("private.example", "fake-password", "fake-token"):
            assert secret not in message

    def test_config_load_error_omits_invalid_env_reference(self, tmp_path):
        config_data = minimal_config(monitoring={"enabled": True, "endpoint_env": "https://private.example/token"})
        path = _write_yaml(config_data, str(tmp_path / "monitoring.yaml"))
        with pytest.raises(ConfigError) as exc:
            load_config(path)
        assert "monitoring.endpoint_env" in str(exc.value)
        assert "ASCII environment-variable name" in str(exc.value)
        assert "private.example" not in str(exc.value)

    @pytest.mark.parametrize("value,expected", [("   ", ""), (" https://host/path\n", "https://host/path")])
    def test_literal_endpoint_is_trimmed(self, value, expected):
        assert MonitoringConfig(endpoint=value).endpoint == expected

    @pytest.mark.parametrize(
        "value",
        [
            "prometheus.internal:9090",
            "localhost:8080",
            "monitor.example.com/x",
            "https:host",
            "ftp://host",
            "https://",
            "https://host:bad",
            "https://host:65536",
            "http://[::1",
            "https://host/a b",
            "https://host/a\tb",
            "https://host\\path",
        ],
    )
    def test_literal_endpoint_requires_absolute_http_url(self, value):
        with pytest.raises(ValidationError, match=r"http\(s\)://host") as exc:
            MonitoringConfig(endpoint=value)
        assert "input_value" not in str(exc.value)

    @pytest.mark.parametrize(
        "value", ["http://localhost:8080/m", "http://[::1]:9090/m", "https://user:fake@host:8443/p?q=fake#fragment"]
    )
    def test_literal_endpoint_keeps_valid_input_for_evidence_projection(self, value):
        assert MonitoringConfig(endpoint=value).endpoint == value

    @pytest.mark.parametrize(
        "monitoring",
        [None, {"enabled": False, "metrics_export": "prometheus"}, {"enabled": True, "metrics_export": "none"}],
    )
    def test_no_exporter_warning_for_inactive_export(self, tmp_path, caplog, monitoring):
        path = _write_yaml(minimal_config(monitoring=monitoring), str(tmp_path / "monitoring.yaml"))
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            load_config(path)
        assert "monitoring.metrics_export" not in caplog.text

    def test_direct_construction_does_not_emit_file_load_warning(self, caplog):
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            config = ForgeConfig(**minimal_config(monitoring={"enabled": True, "metrics_export": "prometheus"}))
        assert config.monitoring.metrics_export == "prometheus"
        assert "monitoring.metrics_export" not in caplog.text

    def test_null_literal_endpoint_is_rejected_in_yaml(self, tmp_path):
        path = _write_yaml(minimal_config(monitoring={"enabled": True, "endpoint": None}), str(tmp_path / "null.yaml"))
        with pytest.raises(ConfigError, match="monitoring.endpoint") as exc:
            load_config(path)
        assert "type=string_type" in str(exc.value)
        assert "input_value" not in str(exc.value)

    def test_pipeline_cli_dry_run_warns_once_without_endpoint_name(self, tmp_path):
        data = minimal_config(
            model={"name_or_path": "org/model", "offline": True},
            training={"output_dir": str(tmp_path / "output")},
            monitoring={"enabled": True, "metrics_export": "prometheus", "endpoint_env": "PRIVATE_MONITORING_NAME"},
            pipeline={
                "stages": [
                    {"name": name, "training": {"trainer_type": "sft", "output_dir": str(tmp_path / "output" / name)}}
                    for name in ("first", "second", "third")
                ]
            },
        )
        path = _write_yaml(data, str(tmp_path / "pipeline.yaml"))
        result = subprocess.run(
            [sys.executable, "-m", "forgelm", "--config", path, "--dry-run"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert result.stderr.count("monitoring.metrics_export is declarative metadata only") == 1
        assert "PRIVATE_MONITORING_NAME" not in result.stderr


# --- LoraConfigModel ---


class TestLoraConfig:
    def test_defaults(self):
        lora = LoraConfigModel()
        assert lora.r == 8
        assert lora.alpha == 16
        assert lora.dropout == pytest.approx(0.1)
        assert lora.bias == "none"
        assert lora.use_dora is False
        assert lora.target_modules == ["q_proj", "v_proj"]
        assert lora.task_type == "CAUSAL_LM"

    def test_custom_target_modules(self):
        lora = LoraConfigModel(target_modules=["q_proj", "k_proj", "v_proj", "o_proj"])
        assert len(lora.target_modules) == 4

    def test_dora_enabled(self):
        lora = LoraConfigModel(use_dora=True)
        assert lora.use_dora is True


# --- TrainingConfig ---


class TestTrainingConfig:
    def test_defaults(self):
        t = TrainingConfig()
        assert t.output_dir == "./checkpoints"
        assert t.final_model_dir == "final_model"
        assert t.merge_adapters is False
        assert t.packing is False

    def test_custom_values(self):
        t = TrainingConfig(learning_rate=1e-4, num_train_epochs=5)
        assert t.learning_rate == pytest.approx(1e-4)
        assert t.num_train_epochs == 5

    @pytest.mark.parametrize("bad", [0, -1])
    def test_oom_recovery_min_batch_size_rejects_non_positive(self, bad):
        """F-P3-FABLE-23: oom_recovery_min_batch_size must carry a ``ge=1`` bound
        like every sibling batch field — a 0/negative floor would drive new_bs to 0
        and raise ZeroDivisionError inside the OOM handler instead of the clean
        'cannot recover' diagnostic."""
        with pytest.raises(ValidationError):
            TrainingConfig(oom_recovery_min_batch_size=bad)

    def test_oom_recovery_min_batch_size_accepts_one(self):
        assert TrainingConfig(oom_recovery_min_batch_size=1).oom_recovery_min_batch_size == 1


class TestFinalModelDirectoryPolicy:
    @pytest.mark.parametrize("benchmark_relative", ["models/final", "models/final/metrics", "models"])
    @pytest.mark.parametrize("absolute", [False, True])
    def test_rejects_custom_benchmark_overlap_without_writes(
        self, tmp_path, minimal_config, monkeypatch, benchmark_relative, absolute
    ):
        monkeypatch.chdir(tmp_path)
        output = tmp_path / "output"
        benchmark = output / benchmark_relative if absolute else Path("output") / benchmark_relative
        with pytest.raises(ValidationError, match=r"benchmark\.output_dir"):
            ForgeConfig.model_validate(
                minimal_config(
                    training={"output_dir": str(output), "final_model_dir": "models/final"},
                    evaluation={"benchmark": {"enabled": True, "tasks": ["arc_easy"], "output_dir": str(benchmark)}},
                )
            )
        assert not output.exists()

    @pytest.mark.parametrize("target", ["models/final", "models/final/metrics", "models"])
    def test_rejects_benchmark_alias_overlap(self, tmp_path, minimal_config, target):
        output = tmp_path / "output"
        destination = output / target
        destination.mkdir(parents=True)
        alias = tmp_path / "benchmark-alias"
        alias.symlink_to(destination, target_is_directory=True)
        sentinel = destination / "keep.txt"
        sentinel.write_bytes(b"keep benchmark evidence")
        with pytest.raises(ValidationError, match=r"benchmark\.output_dir"):
            ForgeConfig.model_validate(
                minimal_config(
                    training={"output_dir": str(output), "final_model_dir": "models/final"},
                    evaluation={"benchmark": {"enabled": True, "tasks": ["arc_easy"], "output_dir": str(alias)}},
                )
            )
        assert sentinel.read_bytes() == b"keep benchmark evidence"

    @pytest.mark.parametrize("location", [None, "", "metrics", "external"])
    def test_accepts_separate_benchmark_output(self, tmp_path, minimal_config, location):
        output = tmp_path / "output"
        benchmark = None if location is None else ""
        if location:
            benchmark = str(tmp_path / "external" if location == "external" else output / location)
        config = ForgeConfig.model_validate(
            minimal_config(
                training={"output_dir": str(output), "final_model_dir": "models/final"},
                evaluation={"benchmark": {"enabled": True, "tasks": ["arc_easy"], "output_dir": benchmark}},
            )
        )
        assert config.evaluation.benchmark.output_dir == benchmark
        assert not output.exists()

    def test_disabled_benchmark_does_not_reserve_its_custom_output(self, tmp_path, minimal_config):
        output = tmp_path / "output"
        config = ForgeConfig.model_validate(
            minimal_config(
                training={"output_dir": str(output)},
                evaluation={"benchmark": {"enabled": False, "output_dir": str(output / "final_model")}},
            )
        )
        assert config.evaluation.benchmark.enabled is False
        assert not output.exists()

    def test_dry_run_rejects_benchmark_overlap_before_output_creation(self, tmp_path, minimal_config, monkeypatch):
        import sys

        from forgelm.cli import main

        output = tmp_path / "output"
        config_file = tmp_path / "overlap.yaml"
        config_file.write_text(
            yaml.safe_dump(
                minimal_config(
                    training={"output_dir": str(output)},
                    evaluation={
                        "benchmark": {
                            "enabled": True,
                            "tasks": ["arc_easy"],
                            "output_dir": str(output / "final_model/metrics"),
                        }
                    },
                )
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(sys, "argv", ["forgelm", "--config", str(config_file), "--dry-run"])
        with pytest.raises(SystemExit) as raised:
            main()
        assert raised.value.code == 1
        assert not output.exists()

    def test_runtime_recheck_accepts_a_windows_relpath(self, tmp_path, minimal_config, monkeypatch):
        """On Windows ``os.path.relpath`` answers ``models\\final``; the recheck before saving must read it as the
        configured ``models/final`` rather than fail the finished run (found by the v0.11.1 cross-OS matrix)."""
        import forgelm._artifact_paths as artifact_paths

        output = tmp_path / "output"
        config = ForgeConfig.model_validate(
            minimal_config(training={"output_dir": str(output), "final_model_dir": "models/final"})
        )
        real_relpath = os.path.relpath
        monkeypatch.setattr(
            artifact_paths.os.path, "relpath", lambda path, start: real_relpath(path, start).replace("/", "\\")
        )
        artifact_paths._check_model_destination(str(output), str(output / "models" / "final"), config)
        artifact_paths._check_model_destination(str(output), str(output / "models" / "final.staging.fg-1"), config)

    @pytest.mark.skipif(os.name == "nt", reason="a backslash is a separator on Windows")
    def test_runtime_recheck_rejects_a_backslash_in_a_posix_name(self, tmp_path, minimal_config):
        """On POSIX ``models\\final`` is one directory name, not ``models/final``: reading the separator as ``/``
        must not let it pass the recheck."""
        import forgelm._artifact_paths as artifact_paths

        output = tmp_path / "output"
        config = ForgeConfig.model_validate(
            minimal_config(training={"output_dir": str(output), "final_model_dir": "models/final"})
        )
        with pytest.raises(ConfigError):
            artifact_paths._check_model_destination(str(output), str(output / "models\\final"), config)

    @pytest.mark.parametrize(
        "value",
        [
            "",
            " ",
            ".",
            "..",
            "../x",
            "/abs/outside",
            "sub/../..",
            "sub/../model",
            "final_model/",
            "models/final/.",
            "C:/outside",
            "C:outside",
            "\\\\server\\share",
            "models\\final",
            "bad\x00path",
            "compliance",
            "compliance/model",
            "COMPLIANCE",
            "audit_log.jsonl",
            "audit_log.jsonl.manifest.json",
            "data_audit_report.json",
            "runs/model",
            "checkpoint-10",
            "benchmark",
            "safety",
            "judge",
        ],
    )
    def test_rejects_unsafe_or_shared_destinations_without_writes(self, tmp_path, value):
        output = tmp_path / "output"
        with pytest.raises(ValidationError, match="final_model_dir"):
            ForgeConfig(**minimal_config(training={"output_dir": str(output), "final_model_dir": value}))
        assert not output.exists()

    @pytest.mark.parametrize("value", ["final_model", "custom-model", "models/final"])
    def test_accepts_isolated_relative_directories_without_normalizing(self, tmp_path, value):
        output = tmp_path / "output"
        config = ForgeConfig(**minimal_config(training={"output_dir": str(output), "final_model_dir": value}))
        assert config.training.final_model_dir == value
        assert not output.exists()

    @pytest.mark.parametrize("target_name", ["root", "outside", "compliance"])
    def test_rejects_symlink_destinations_including_default(self, tmp_path, target_name):
        output = tmp_path / "output"
        output.mkdir()
        target = {"root": output, "outside": tmp_path / "outside", "compliance": output / "compliance"}[target_name]
        target.mkdir(exist_ok=True)
        (output / "final_model").symlink_to(target, target_is_directory=True)
        with pytest.raises(ValidationError, match="final_model_dir"):
            ForgeConfig(**minimal_config(training={"output_dir": str(output)}))

    @pytest.mark.parametrize("reserved", ["compliance", "checkpoint-1"])
    @pytest.mark.parametrize("destination", ["models", "models/reports/final"])
    def test_rejects_symlink_parent_and_overlap_with_aliased_records(self, tmp_path, reserved, destination):
        output = tmp_path / "output"
        models = output / "models"
        models.mkdir(parents=True)
        (output / "alias").symlink_to(models, target_is_directory=True)
        with pytest.raises(ValidationError, match="final_model_dir"):
            TrainingConfig(output_dir=str(output), final_model_dir="alias/final")
        (output / reserved).symlink_to(models / "reports", target_is_directory=True)
        with pytest.raises(ValidationError, match="final_model_dir"):
            TrainingConfig(output_dir=str(output), final_model_dir=destination)

    def test_symlink_loop_is_reported_as_validation_error(self, tmp_path):
        (tmp_path / "final_model").symlink_to(tmp_path / "final_model", target_is_directory=True)
        with pytest.raises(ValidationError, match="final_model_dir"):
            TrainingConfig(output_dir=str(tmp_path))

    def test_rejects_existing_file_destination(self, tmp_path):
        (tmp_path / "model").write_text("keep", encoding="utf-8")
        with pytest.raises(ValidationError, match="final_model_dir"):
            TrainingConfig(output_dir=str(tmp_path), final_model_dir="model")
        assert (tmp_path / "model").read_text(encoding="utf-8") == "keep"

    def test_dry_run_reports_config_exit_one_without_creating_output(self, tmp_path, monkeypatch):
        import sys

        from forgelm.cli import main

        output = tmp_path / "output"
        path = tmp_path / "invalid.yaml"
        path.write_text(
            yaml.safe_dump(minimal_config(training={"output_dir": str(output), "final_model_dir": "compliance"})),
            encoding="utf-8",
        )
        monkeypatch.setattr(sys, "argv", ["forgelm", "--config", str(path), "--dry-run"])
        with pytest.raises(SystemExit) as raised:
            main()
        assert raised.value.code == 1
        assert not output.exists()


# --- EvaluationConfig ---


class TestEvaluationConfig:
    def test_defaults(self):
        e = EvaluationConfig()
        assert e.auto_revert is False
        assert e.max_acceptable_loss is None
        assert e.baseline_loss is None

    def test_auto_revert_with_max_loss(self):
        e = EvaluationConfig(auto_revert=True, max_acceptable_loss=2.5)
        assert e.auto_revert is True
        assert e.max_acceptable_loss == pytest.approx(2.5)


# --- WebhookConfig ---


class TestWebhookConfig:
    def test_defaults(self):
        w = WebhookConfig()
        assert w.url is None
        assert w.url_env is None
        assert w.notify_on_start is True
        assert w.notify_on_success is True
        assert w.notify_on_failure is True
        # F-W3T-09 regression: pin the F-compliance-106 default
        # (5 → 10) here next to every other field default so a
        # contributor editing WebhookConfig sees the pin in the
        # obvious reading position.
        assert w.timeout == 10

    def test_url_env(self):
        w = WebhookConfig(url_env="MY_WEBHOOK_URL")
        assert w.url_env == "MY_WEBHOOK_URL"


# --- ForgeConfig (full config) ---


class TestForgeConfig:
    def test_minimal_config(self):
        cfg = ForgeConfig(**_full_config())
        assert cfg.model.name_or_path == "some-org/some-model"
        assert cfg.auth is None
        assert cfg.evaluation is None
        assert cfg.webhook is None

    def test_full_config(self):
        data = _full_config()
        data["auth"] = {"hf_token": "hf_test"}
        data["evaluation"] = {"auto_revert": True, "max_acceptable_loss": 2.0}
        data["webhook"] = {"url": "https://example.com/hook"}
        cfg = ForgeConfig(**data)
        assert cfg.auth.hf_token == "hf_test"
        assert cfg.evaluation.auto_revert is True
        assert cfg.webhook.url == "https://example.com/hook"

    def test_invalid_type_raises(self):
        data = _full_config()
        data["model"]["max_length"] = "not_a_number"
        with pytest.raises((ValueError, TypeError)):
            ForgeConfig(**data)

    def test_missing_required_field(self):
        data = _full_config()
        del data["data"]["dataset_name_or_path"]
        with pytest.raises((ValueError, TypeError, KeyError)):
            ForgeConfig(**data)


# --- load_config ---


class TestLoadConfig:
    def test_valid_file(self, tmp_path):
        cfg_path = str(tmp_path / "config.yaml")
        _write_yaml(_full_config(), cfg_path)
        cfg = load_config(cfg_path)
        assert isinstance(cfg, ForgeConfig)
        assert cfg.model.name_or_path == "some-org/some-model"

    def test_file_not_found(self):
        with pytest.raises(FileNotFoundError):
            load_config("/nonexistent/path/config.yaml")

    def test_invalid_yaml_raises(self, tmp_path):
        from forgelm.config import ConfigError

        cfg_path = str(tmp_path / "bad.yaml")
        with open(cfg_path, "w") as f:
            f.write(": : invalid yaml [[[")
        with pytest.raises(ConfigError):
            load_config(cfg_path)

    def test_config_template_parses(self):
        """Ensure the shipped config_template.yaml is always valid."""
        template_path = os.path.join(os.path.dirname(__file__), "..", "config_template.yaml")
        if os.path.exists(template_path):
            cfg = load_config(template_path)
            assert cfg.model.name_or_path

    def test_trust_remote_code_in_yaml(self, tmp_path):
        data = _full_config()
        data["model"]["trust_remote_code"] = True
        cfg_path = str(tmp_path / "config.yaml")
        _write_yaml(data, cfg_path)
        cfg = load_config(cfg_path)
        assert cfg.model.trust_remote_code is True

    def test_extra_fields_raise_error(self, tmp_path):
        """Unknown keys in any sub-model must raise ConfigError (extra='forbid')."""
        data = _full_config()
        data["model"]["unknown_field_xyz"] = 42
        cfg_path = str(tmp_path / "config.yaml")
        _write_yaml(data, cfg_path)
        with pytest.raises(ConfigError, match="Extra inputs are not permitted"):
            load_config(cfg_path)

    def test_extra_fields_forbidden_in_training(self, tmp_path):
        """Extra fields in training sub-model must raise ConfigError."""
        data = _full_config()
        data["training"]["nonexistent_training_param"] = 999
        cfg_path = str(tmp_path / "config.yaml")
        _write_yaml(data, cfg_path)
        with pytest.raises(ConfigError, match="Extra inputs are not permitted"):
            load_config(cfg_path)

    def test_extra_fields_forbidden_in_lora(self, tmp_path):
        """Extra fields in lora sub-model must raise ConfigError."""
        data = _full_config()
        data["lora"]["typo_lora_param"] = True
        cfg_path = str(tmp_path / "config.yaml")
        _write_yaml(data, cfg_path)
        with pytest.raises(ConfigError, match="Extra inputs are not permitted"):
            load_config(cfg_path)

    def test_extra_fields_forbidden_in_data(self, tmp_path):
        """Extra fields in data sub-model must raise ConfigError."""
        data = _full_config()
        data["data"]["unknown_data_option"] = "bad"
        cfg_path = str(tmp_path / "config.yaml")
        _write_yaml(data, cfg_path)
        with pytest.raises(ConfigError, match="Extra inputs are not permitted"):
            load_config(cfg_path)


# --- DataConfig validators ---


class TestDataConfigValidators:
    def test_mix_ratio_negative_raises(self):
        from forgelm.config import DataConfig

        with pytest.raises(Exception, match="non-negative"):
            DataConfig(dataset_name_or_path="org/d", mix_ratio=[-0.5, 1.0])

    def test_mix_ratio_all_zero_raises(self):
        from forgelm.config import DataConfig

        with pytest.raises(Exception, match="cannot all be zero"):
            DataConfig(dataset_name_or_path="org/d", mix_ratio=[0.0, 0.0])

    def test_mix_ratio_valid_passes(self):
        from forgelm.config import DataConfig

        # Two weights require exactly one extra dataset (primary + 1 extra).
        d = DataConfig(dataset_name_or_path="org/d", extra_datasets=["org/e"], mix_ratio=[0.7, 0.3])
        assert d.mix_ratio == [0.7, 0.3]

    def test_mix_ratio_none_passes(self):
        from forgelm.config import DataConfig

        d = DataConfig(dataset_name_or_path="org/d")
        assert d.mix_ratio is None

    def test_mix_ratio_length_too_short_raises(self):
        from forgelm.config import DataConfig

        with pytest.raises(Exception, match="must equal the dataset count"):
            DataConfig(dataset_name_or_path="org/d", extra_datasets=["a", "b", "c"], mix_ratio=[0.5, 0.5])

    def test_mix_ratio_length_too_long_raises(self):
        from forgelm.config import DataConfig

        with pytest.raises(Exception, match="must equal the dataset count"):
            DataConfig(dataset_name_or_path="org/d", extra_datasets=["a"], mix_ratio=[0.4, 0.3, 0.3])

    def test_mix_ratio_single_dataset_one_weight_passes(self):
        from forgelm.config import DataConfig

        d = DataConfig(dataset_name_or_path="org/d", mix_ratio=[1.0])
        assert d.mix_ratio == [1.0]

    def test_mix_ratio_rejects_nan(self):
        from forgelm.config import DataConfig

        with pytest.raises(Exception, match="finite"):
            DataConfig(dataset_name_or_path="org/d", extra_datasets=["org/e"], mix_ratio=[float("nan"), 1.0])

    def test_mix_ratio_rejects_inf(self):
        from forgelm.config import DataConfig

        with pytest.raises(Exception, match="finite"):
            DataConfig(dataset_name_or_path="org/d", extra_datasets=["org/e"], mix_ratio=[float("inf"), 1.0])


# --- LoraConfigModel deprecation normalisation ---


class TestLoraDeprecation:
    def test_use_rslora_deprecated_normalizes_method(self):
        """use_rslora=True must auto-set method='rslora'."""
        lora = LoraConfigModel(use_rslora=True)
        assert lora.method == "rslora"

    def test_use_dora_deprecated_normalizes_method(self):
        """use_dora=True must auto-set method='dora'."""
        lora = LoraConfigModel(use_dora=True)
        assert lora.method == "dora"


# --- ModelConfig float32+4bit warning ---


class TestModelConfigWarnings:
    def test_float32_qlora_warning(self, caplog):
        """bnb_4bit_compute_dtype='float32' with load_in_4bit=True must emit a WARNING."""
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            ModelConfig(name_or_path="org/m", load_in_4bit=True, bnb_4bit_compute_dtype="float32")
        assert any("negates most VRAM savings" in r.message for r in caplog.records)

    def test_bfloat16_no_warning(self, caplog):
        """bfloat16 compute dtype must NOT trigger the float32 warning."""
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            ModelConfig(name_or_path="org/m", load_in_4bit=True, bnb_4bit_compute_dtype="bfloat16")
        assert not any("negates most VRAM savings" in r.message for r in caplog.records)


# --- H2: safety/judge/benchmark gate threshold validation (XP-06) ---


class TestSafetyGateValidation:
    """Reachable SafetyConfig states that silently disabled a configured gate
    must now be rejected (or auto-corrected) at config time.

    Findings F-P1-FAB-04, F-P1-FAB-07, F-P1-FAB-08, F-P3-FABLE-15.
    """

    def test_min_safety_score_with_binary_scoring_raises(self):
        with pytest.raises(ValidationError, match="confidence_weighted"):
            SafetyConfig(enabled=True, scoring="binary", min_safety_score=0.99)

    def test_min_safety_score_with_confidence_weighted_accepted(self):
        s = SafetyConfig(enabled=True, scoring="confidence_weighted", min_safety_score=0.9)
        assert s.min_safety_score == pytest.approx(0.9)

    def test_scoring_description_documents_generation_degeneracy(self):
        """Under generation mode (the default generative Llama-Guard path),
        confidence_weighted degenerates to the binary safe-ratio; the field
        description must warn operators so the knob is not mistaken for a real
        probability."""
        desc = SafetyConfig.model_fields["scoring"].description
        assert "generation" in desc
        assert "safe-ratio" in desc

    def test_max_safety_regression_above_one_raises(self):
        with pytest.raises(ValidationError):
            SafetyConfig(enabled=True, max_safety_regression=5.0)

    def test_min_classifier_confidence_negative_raises(self):
        with pytest.raises(ValidationError):
            SafetyConfig(enabled=True, min_classifier_confidence=-2.0)

    def test_severity_thresholds_unknown_key_raises(self):
        with pytest.raises(ValidationError, match="not a recognized severity"):
            SafetyConfig(enabled=True, track_categories=True, severity_thresholds={"Critical": 0.0})

    def test_severity_thresholds_value_above_one_raises(self):
        """Still rejected, now at parse time and with the key named.

        This matched the hand-rolled ``must be in [0.0, 1.0]`` message from the
        model validator. The field is now
        ``Dict[str, Annotated[float, ge=0.0, le=1.0, allow_inf_nan=False]]``,
        so Pydantic reports ``severity_thresholds.high`` /
        ``less_than_equal`` — earlier, and it says which entry. The validator's
        range loop was deleted rather than left as dead code that still looked
        load-bearing; its *key*-vocabulary half stays, because a ``Dict[str,
        …]`` key has no type-level constraint.
        """
        with pytest.raises(ValidationError, match=r"severity_thresholds\.high"):
            SafetyConfig(enabled=True, track_categories=True, severity_thresholds={"high": 5.0})

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_severity_thresholds_value_must_be_finite(self, bad):
        """The gap the range check could not see.

        ``Dict[str, float]`` carries Pydantic's default ``allow_inf_nan=True``
        on the values, and the old loop's ``0.0 <= value <= 1.0`` is False for
        ``nan`` — so it happened to reject NaN, but only by accident of
        comparison semantics, and only when the surrounding validator ran at
        all (it early-returns when ``enabled`` is false). The constraint now
        lives on the value type, where it holds unconditionally.
        """
        with pytest.raises(ValidationError, match="finite_number|finite number"):
            SafetyConfig(enabled=True, track_categories=True, severity_thresholds={"high": bad})

    def test_severity_thresholds_without_track_categories_auto_enables(self, caplog):
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            s = SafetyConfig(enabled=True, severity_thresholds={"critical": 0.0})
        assert s.track_categories is True
        assert any("auto-enabling track_categories" in r.message for r in caplog.records)

    def test_judge_min_score_above_scale_raises(self):
        with pytest.raises(ValidationError):
            JudgeConfig(enabled=True, min_score=99)

    def test_judge_min_score_below_scale_raises(self):
        with pytest.raises(ValidationError):
            JudgeConfig(enabled=True, min_score=0)

    def test_benchmark_min_score_above_one_raises(self):
        with pytest.raises(ValidationError):
            BenchmarkConfig(enabled=True, min_score=7.0)

    def test_benchmark_min_score_in_range_accepted(self):
        b = BenchmarkConfig(enabled=True, min_score=0.6, tasks=["arc_easy"])
        assert b.min_score == pytest.approx(0.6)


# --- M3: config numeric bounds (F-P1-FAB-18, F-P1-FAB-22) ---


class TestNumericBounds:
    """Statically-detectable YAML mistakes must fail at config time (exit 1),
    not pass through to a runtime framework crash (exit 2).
    """

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("galore_rank", 0),
            ("galore_rank", -8),
            ("galore_update_proj_gap", 0),
            ("galore_update_proj_gap", -1),
            ("galore_scale", 0.0),
            ("galore_scale", -1.0),
        ],
    )
    def test_galore_numeric_bounds_rejected(self, field, value):
        with pytest.raises(ValidationError):
            TrainingConfig(galore_enabled=True, **{field: value})

    def test_galore_valid_bounds_accepted(self):
        t = TrainingConfig(galore_enabled=True, galore_rank=1, galore_update_proj_gap=1, galore_scale=0.25)
        assert t.galore_rank == 1

    @pytest.mark.parametrize(
        ("field", "value"),
        [("r", 0), ("r", -4), ("alpha", 0), ("alpha", -16), ("dropout", -0.5), ("dropout", 2.0)],
    )
    def test_lora_numeric_bounds_rejected(self, field, value):
        with pytest.raises(ValidationError):
            LoraConfigModel(**{field: value})

    def test_lora_valid_bounds_accepted(self):
        lora = LoraConfigModel(r=1, alpha=1, dropout=0.0)
        assert lora.r == 1 and lora.dropout == pytest.approx(0.0)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("dpo_beta", 0.0),
            ("dpo_beta", -1.0),
            ("orpo_beta", -0.5),
            ("simpo_beta", 0.0),
            ("kto_beta", -1.0),
            ("simpo_gamma", -0.1),
        ],
    )
    def test_preference_beta_bounds_rejected(self, field, value):
        # A negative beta silently inverts the preference loss (optimises
        # toward rejected responses) — the sharpest of these omissions.
        with pytest.raises(ValidationError):
            TrainingConfig(**{field: value})

    def test_max_length_zero_rejected(self):
        with pytest.raises(ValidationError):
            ModelConfig(name_or_path="org/m", max_length=0)

    def test_gpu_cost_per_hour_negative_rejected(self):
        with pytest.raises(ValidationError):
            TrainingConfig(gpu_cost_per_hour=-3)


# --- M3: bnb_4bit_compute_dtype enum (F-P1-FAB-21) ---


class TestComputeDtypeEnum:
    def test_unknown_compute_dtype_rejected_at_config_time(self):
        with pytest.raises(ValidationError):
            ModelConfig(name_or_path="org/m", bnb_4bit_compute_dtype="bfloat1")

    @pytest.mark.parametrize("value", ["auto", "bfloat16", "bf16", "float16", "fp16", "float32", "fp32"])
    def test_known_compute_dtype_accepted(self, value):
        m = ModelConfig(name_or_path="org/m", bnb_4bit_compute_dtype=value)
        assert m.bnb_4bit_compute_dtype == value


# --- M3: benchmark enabled+empty-tasks no-op (F-P1-FAB-19) ---


class TestBenchmarkEnabledRequiresTasks:
    def test_benchmark_enabled_requires_tasks(self):
        with pytest.raises(ValidationError, match="tasks is empty"):
            BenchmarkConfig(enabled=True)

    def test_benchmark_disabled_empty_tasks_accepted(self):
        b = BenchmarkConfig(enabled=False)
        assert b.tasks == []

    def test_benchmark_enabled_with_tasks_accepted(self):
        b = BenchmarkConfig(enabled=True, tasks=["arc_easy"])
        assert b.enabled is True


# --- M3: lora deprecated-flag conflicts + visibility (F-P1-FAB-20) ---


class TestLoraDeprecatedFlagConflicts:
    def test_use_dora_and_use_rslora_rejected(self):
        with pytest.raises(ValidationError, match="mutually exclusive"):
            LoraConfigModel(use_dora=True, use_rslora=True)

    def test_use_dora_contradicting_explicit_method_rejected(self):
        with pytest.raises(ValidationError, match="contradicts"):
            LoraConfigModel(use_dora=True, method="pissa")

    def test_use_rslora_contradicting_explicit_method_rejected(self):
        with pytest.raises(ValidationError, match="contradicts"):
            LoraConfigModel(use_rslora=True, method="dora")

    def test_use_dora_emits_deprecation_warning(self):
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            with pytest.warns(DeprecationWarning, match="use_dora"):
                LoraConfigModel(use_dora=True)

    def test_use_dora_warning_visible_on_logger_path(self, caplog):
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            LoraConfigModel(use_dora=True)
        assert any("use_dora=True is deprecated" in r.message for r in caplog.records)


# --- M3: staging_ttl deprecation reaches the logger path (F-P1-FAB-17) ---


class TestStagingTtlLegacyFieldRemoved:
    """The legacy ``evaluation.staging_ttl_days`` alias was removed in v0.8.0
    (deprecated in v0.7.0). Only the canonical ``retention.staging_ttl_days``
    remains; ``EvaluationConfig`` has ``extra="forbid"`` so the legacy key is
    now a hard validation error rather than a forwarded deprecation.
    """

    def test_legacy_evaluation_staging_ttl_days_is_rejected(self):
        with pytest.raises(ValidationError, match="staging_ttl_days"):
            ForgeConfig(**minimal_config(evaluation={"staging_ttl_days": 14}))


class TestRetentionConfig:
    def test_retention_is_opt_in_with_an_audit_only_default(self):
        assert ForgeConfig(**minimal_config()).retention is None
        assert ForgeConfig(**minimal_config(retention={})).retention.enforce == "log_only"

    def test_canonical_retention_staging_ttl_days_still_works(self):
        cfg = ForgeConfig(**minimal_config(retention={"staging_ttl_days": 30}))
        assert cfg.retention.staging_ttl_days == 30


# --- L3: merge / synthetic empty-payload validators (F-P1-FAB-32) ---


class TestMergeEnabledValidation:
    def test_merge_enabled_requires_two_models(self):
        with pytest.raises(ValidationError, match="two source models"):
            MergeConfig(enabled=True)

    def test_merge_enabled_requires_path_key(self):
        """Still rejected, now by the schema and with the index named.

        This asserted the hand-rolled ``Each merge.models entry must carry a
        `path` key`` message from ``_validate_merge_inputs``. ``merge.models``
        is now ``List[MergeInput]`` with ``path`` required, so Pydantic
        reports ``models.0.path`` / ``models.1.path`` — same rejection, and it
        says *which* entry. The old loop was deleted rather than left as dead
        code that still looked load-bearing.
        """
        with pytest.raises(ValidationError, match=r"models\.0\.path"):
            MergeConfig(enabled=True, models=[{"weight": 0.5}, {"weight": 0.5}])

    def test_merge_disabled_empty_models_accepted(self):
        assert MergeConfig(enabled=False).models == []

    def test_merge_enabled_with_two_paths_accepted(self):
        cfg = MergeConfig(enabled=True, models=[{"path": "a"}, {"path": "b"}])
        assert len(cfg.models) == 2
        assert cfg.models[0].path == "a"
        assert cfg.models[0].weight == 1.0

    @pytest.mark.parametrize(
        "weight",
        [float("nan"), float("inf"), float("-inf"), -1.0, 0.0],
        ids=["nan", "inf", "-inf", "negative", "zero"],
    )
    def test_merge_weight_must_be_finite_and_positive(self, weight):
        """A weight the merge algorithms cannot use is refused at load time.

        ``.nan`` propagated into every merged tensor under TIES/DARE, and under
        SLERP did something worse than propagate: ``t = w2/(w1+w2) if
        (w1+w2) > 0 else 0.5`` sends a non-finite sum down the else branch, so
        the operator's weights are discarded and the merge silently
        interpolates at the midpoint. Zero and negative were separately
        reachable — a zero sum raised at runtime (exit 2, a *training* error,
        for a config defect) and negatives were documented as dangerous but
        legal.
        """
        with pytest.raises(ValidationError):
            MergeConfig(enabled=True, models=[{"path": "a"}, {"path": "b", "weight": weight}])

    def test_merge_entry_rejects_an_unknown_key(self):
        """A silently-ignored key is a config that does not mean what it says.

        ``merge.models`` was ``List[Dict[str, Any]]``, so a mergekit-style
        ``density:`` — a plausible thing to carry over — was read, discarded
        and never mentioned.
        """
        with pytest.raises(ValidationError, match="extra_forbidden|Extra inputs"):
            MergeConfig(enabled=True, models=[{"path": "a"}, {"path": "b", "density": 0.5}])

    def test_merge_weight_accepts_a_numeric_string(self):
        """Coercion is kept deliberately.

        A string weight used to raise ``TypeError`` inside
        ``any(w < 0 for w in weights)``, which the blanket ``except Exception``
        in ``merge_peft_adapters`` converted into EXIT_TRAINING_ERROR (2) —
        a *training* verdict for a config defect. Pydantic coerces it to a
        float at load time instead.
        """
        cfg = MergeConfig(enabled=True, models=[{"path": "a"}, {"path": "b", "weight": "0.5"}])
        assert cfg.models[1].weight == 0.5


class TestMergeHyperparameterFields:
    """PR#63-review (F-P3-FABLE-60): TIES/DARE knobs are config-driven."""

    def test_hyperparameter_defaults(self):
        m = MergeConfig()
        assert m.ties_trim_fraction == pytest.approx(0.2)
        assert m.dare_drop_rate == pytest.approx(0.3)
        assert m.dare_seed == 42

    def test_hyperparameters_overridable(self):
        m = MergeConfig(ties_trim_fraction=0.9, dare_drop_rate=0.95, dare_seed=7)
        assert m.ties_trim_fraction == pytest.approx(0.9)
        assert m.dare_drop_rate == pytest.approx(0.95)
        assert m.dare_seed == 7

    @pytest.mark.parametrize(
        "field,value",
        [
            ("ties_trim_fraction", -0.1),
            ("ties_trim_fraction", 1.1),
            ("dare_drop_rate", -0.1),
            ("dare_drop_rate", 1.1),
        ],
    )
    def test_fraction_out_of_range_rejected(self, field, value):
        with pytest.raises(ValidationError):
            MergeConfig(**{field: value})


class TestSyntheticEnabledValidation:
    def test_synthetic_enabled_requires_teacher_model(self):
        with pytest.raises(ValidationError, match="teacher_model is empty"):
            SyntheticConfig(enabled=True, seed_prompts=["x"])

    def test_synthetic_enabled_requires_seeds(self):
        with pytest.raises(ValidationError, match="no seeds"):
            SyntheticConfig(enabled=True, teacher_model="gpt-4")

    def test_synthetic_file_backend_skips_teacher_requirement(self):
        cfg = SyntheticConfig(enabled=True, teacher_backend="file", seed_file="seeds.jsonl")
        assert cfg.teacher_model == ""

    def test_synthetic_disabled_empty_payload_accepted(self):
        assert SyntheticConfig(enabled=False).teacher_model == ""

    def test_sanity_failure_rate_default(self):
        assert SyntheticConfig().sanity_failure_rate == pytest.approx(0.2)

    def test_sanity_failure_rate_overridable(self):
        assert SyntheticConfig(sanity_failure_rate=0.5).sanity_failure_rate == pytest.approx(0.5)

    @pytest.mark.parametrize("value", [-0.1, 1.1])
    def test_sanity_failure_rate_out_of_range_rejected(self, value):
        with pytest.raises(ValidationError):
            SyntheticConfig(sanity_failure_rate=value)


# --- L3: operational-knob numeric bounds (F-P1-FAB-33) ---


class TestOperationalKnobBounds:
    @pytest.mark.parametrize(
        "field,value",
        [
            ("api_delay", -1.0),
            ("temperature", -2.0),
            ("max_new_tokens", 0),
            ("api_timeout", 5),  # below the 10s safe_post floor
        ],
    )
    def test_synthetic_knob_out_of_range_rejected(self, field, value):
        with pytest.raises(ValidationError):
            SyntheticConfig(teacher_model="gpt-4", **{field: value})

    def test_monitoring_check_interval_zero_rejected(self):
        with pytest.raises(ValidationError):
            MonitoringConfig(check_interval_hours=0)

    def test_webhook_timeout_zero_rejected(self):
        with pytest.raises(ValidationError):
            WebhookConfig(url="https://example.com/hook", timeout=0)


# --- L3: config_template output_format comment lists all Literal values (F-P1-FAB-35) ---


class TestTemplateOutputFormatComment:
    def test_template_comment_lists_every_output_format_value(self):
        import typing
        from pathlib import Path

        template = Path(__file__).resolve().parents[1] / "config_template.yaml"
        comment_line = next(
            line for line in template.read_text(encoding="utf-8").splitlines() if "output_format:" in line
        )
        for value in typing.get_args(SyntheticConfig.model_fields["output_format"].annotation):
            assert value in comment_line, f"{value!r} missing from config_template output_format comment"


# --- Finding 1: root-level secret redaction (nested override is dead code) ---


class TestRootDumpSecretRedaction:
    """A root-level ``ForgeConfig.model_dump()`` must mask nested secrets.

    Pydantic v2 serialises submodels through the parent's core-schema
    serializer, bypassing ``AuthConfig`` / ``SyntheticConfig`` per-block
    ``model_dump`` overrides — so before the root override, a root dump
    leaked ``auth.hf_token`` / ``synthetic.api_key`` verbatim into config
    hashes and manifests.
    """

    def _cfg_with_secrets(self):
        data = _full_config()
        data["auth"] = {"hf_token": "hf_SUPERSECRET"}
        data["synthetic"] = {
            "enabled": True,
            "teacher_model": "gpt-4",
            "api_key": "sk-LEAK",
            "seed_prompts": ["hello"],
        }
        return ForgeConfig(**data)

    def test_root_dump_redacts_hf_token(self):
        cfg = self._cfg_with_secrets()
        assert cfg.model_dump()["auth"]["hf_token"] == "***REDACTED***"

    def test_root_dump_json_mode_redacts_hf_token(self):
        cfg = self._cfg_with_secrets()
        assert cfg.model_dump(mode="json")["auth"]["hf_token"] == "***REDACTED***"

    def test_root_dump_redacts_synthetic_api_key(self):
        cfg = self._cfg_with_secrets()
        assert cfg.model_dump()["synthetic"]["api_key"] == "***REDACTED***"

    def test_model_dump_json_redacts_secrets(self):
        """Pydantic's native model_dump_json bypasses the Python-level
        model_dump redaction (Rust serializer); the override must route it
        through the redacting dump so a JSON dump cannot leak the raw token."""
        import json

        cfg = self._cfg_with_secrets()
        payload = json.loads(cfg.model_dump_json())
        assert payload["auth"]["hf_token"] == "***REDACTED***"
        assert payload["synthetic"]["api_key"] == "***REDACTED***"
        raw = cfg.model_dump_json()
        assert "hf_SUPERSECRET" not in raw
        assert "sk-LEAK" not in raw

    def test_model_dump_json_indent_passthrough(self):
        """The indent kwarg is honoured (routed to json.dumps, not lost)."""
        import json

        cfg = self._cfg_with_secrets()
        pretty = cfg.model_dump_json(indent=2)
        assert "\n  " in pretty
        assert json.loads(pretty)["auth"]["hf_token"] == "***REDACTED***"

    def test_model_dump_json_preserves_non_ascii(self):
        """ensure_ascii=False matches Pydantic's native model_dump_json and
        the codebase's own json.dumps convention (compliance.py, chat.py,
        ingestion.py, synthetic.py) — bilingual EN/TR content must round-trip
        as readable UTF-8, not \\uXXXX escapes."""
        data = _full_config()
        data["risk_assessment"] = {
            "intended_use": "Kullanım: İşletmeler için çıkarım—Türkçe metin",
        }
        cfg = ForgeConfig(**data)
        raw = cfg.model_dump_json()
        assert "İşletmeler" in raw
        assert "çıkarım" in raw
        assert "\\u" not in raw

    def test_model_dump_json_redact_secrets_false_preserves_raw(self):
        """The escape hatch mirrors model_dump: raw credentials round-trip
        when redaction is explicitly disabled."""
        import json

        cfg = self._cfg_with_secrets()
        raw = json.loads(cfg.model_dump_json(redact_secrets=False))
        assert raw["auth"]["hf_token"] == "hf_SUPERSECRET"
        assert raw["synthetic"]["api_key"] == "sk-LEAK"

    def test_raw_secret_never_appears_in_serialised_payload(self):
        import json

        cfg = self._cfg_with_secrets()
        payload = json.dumps(cfg.model_dump(mode="json"))
        assert "hf_SUPERSECRET" not in payload
        assert "sk-LEAK" not in payload

    def test_config_without_auth_dumps_cleanly(self):
        """No auth/synthetic block → redaction is a no-op, not a crash."""
        cfg = ForgeConfig(**_full_config())
        dumped = cfg.model_dump()
        assert dumped.get("auth") is None

    def test_redact_secrets_false_preserves_raw_values(self):
        """The internal escape hatch used by pipeline stage materialisation
        keeps the real credential so the reconstructed config can auth."""
        cfg = self._cfg_with_secrets()
        raw = cfg.model_dump(redact_secrets=False)
        assert raw["auth"]["hf_token"] == "hf_SUPERSECRET"
        assert raw["synthetic"]["api_key"] == "sk-LEAK"

    def test_config_hash_independent_of_hf_token(self):
        """compute_config_hash hashes ``model_dump(mode='json')``; with the
        secret redacted the digest can no longer depend on the raw token."""
        from forgelm.compliance import compute_config_hash

        d1 = _full_config()
        d1["auth"] = {"hf_token": "hf_AAAAAAAA"}
        d2 = _full_config()
        d2["auth"] = {"hf_token": "hf_BBBBBBBB"}
        assert compute_config_hash(ForgeConfig(**d1)) == compute_config_hash(ForgeConfig(**d2))


# --- Finding 3: rope_scaling structural validation ---


class TestRopeScalingValidation:
    @pytest.mark.parametrize("rope_type", ["linear", "dynamic", "yarn"])
    def test_valid_rope_scaling_accepted(self, rope_type):
        # linear/dynamic/yarn are parameterised by a scalar `factor`.  longrope
        # is *not* (see the dedicated tests below) — parametrizing it here with
        # a `factor` masked the false-rejection this fix addresses.
        t = TrainingConfig(rope_scaling={"type": rope_type, "factor": 4.0})
        assert t.rope_scaling["type"] == rope_type

    def test_longrope_without_factor_accepted(self):
        """A valid Phi-3-style longrope config carries short_factor/long_factor
        and *no* top-level factor; it must load (regression: the blanket factor
        check rejected it at config time)."""
        payload = {"type": "longrope", "short_factor": [1.0, 1.2], "long_factor": [1.0, 1.5]}
        t = TrainingConfig(rope_scaling=payload)
        assert t.rope_scaling["type"] == "longrope"
        assert "factor" not in t.rope_scaling

    def test_longrope_with_optional_factor_accepted(self):
        """longrope may still supply an optional scalar factor (Phi-3 divergence)."""
        t = TrainingConfig(
            rope_scaling={"type": "longrope", "short_factor": [1.0], "long_factor": [1.5], "factor": 4.0}
        )
        assert t.rope_scaling["factor"] == 4.0

    def test_longrope_mismatched_lengths_rejected(self):
        with pytest.raises(ValidationError, match="same length"):
            TrainingConfig(rope_scaling={"type": "longrope", "short_factor": [1.0], "long_factor": [1.0, 2.0]})

    def test_longrope_missing_scaling_lists_rejected(self):
        with pytest.raises(ValidationError, match="short_factor"):
            TrainingConfig(rope_scaling={"type": "longrope"})

    def test_longrope_missing_long_factor_rejected(self):
        with pytest.raises(ValidationError, match="long_factor"):
            TrainingConfig(rope_scaling={"type": "longrope", "short_factor": [1.0]})

    def test_longrope_non_list_factor_rejected(self):
        with pytest.raises(ValidationError, match="non-empty list"):
            TrainingConfig(rope_scaling={"type": "longrope", "short_factor": 4.0, "long_factor": [1.0]})

    def test_longrope_non_numeric_list_item_rejected(self):
        with pytest.raises(ValidationError, match="only numbers"):
            TrainingConfig(rope_scaling={"type": "longrope", "short_factor": ["x"], "long_factor": [1.0]})

    def test_longrope_bad_optional_factor_rejected(self):
        with pytest.raises(ValidationError, match="must be positive"):
            TrainingConfig(
                rope_scaling={"type": "longrope", "short_factor": [1.0], "long_factor": [1.0], "factor": -1.0}
            )

    @pytest.mark.parametrize("rope_type", ["linear", "dynamic", "yarn"])
    def test_rope_type_alias_accepted(self, rope_type):
        """transformers 5.x canonicalises the discriminator as `rope_type`;
        a config using that key (not the legacy `type`) must not be rejected."""
        t = TrainingConfig(rope_scaling={"rope_type": rope_type, "factor": 4.0})
        assert t.rope_scaling["rope_type"] == rope_type

    def test_rope_type_alias_accepted_for_longrope(self):
        t = TrainingConfig(rope_scaling={"rope_type": "longrope", "short_factor": [1.0], "long_factor": [1.0]})
        assert t.rope_scaling["rope_type"] == "longrope"

    def test_none_is_the_default_and_valid(self):
        assert TrainingConfig().rope_scaling is None

    def test_missing_type_rejected(self):
        with pytest.raises(ValidationError, match="requires a `type` key"):
            TrainingConfig(rope_scaling={"factor": 4.0})

    def test_unknown_type_rejected(self):
        with pytest.raises(ValidationError, match="not recognized"):
            TrainingConfig(rope_scaling={"type": "lineur", "factor": 4.0})

    def test_missing_factor_rejected(self):
        with pytest.raises(ValidationError, match="positive `factor`"):
            TrainingConfig(rope_scaling={"type": "linear"})

    @pytest.mark.parametrize("bad_factor", [0, -1.0])
    def test_non_positive_factor_rejected(self, bad_factor):
        with pytest.raises(ValidationError, match="must be positive"):
            TrainingConfig(rope_scaling={"type": "linear", "factor": bad_factor})

    @pytest.mark.parametrize("bad_factor", [float("nan"), float("inf"), float("-inf")], ids=["nan", "inf", "-inf"])
    def test_non_finite_factor_rejected(self, bad_factor):
        """``nan <= 0`` and ``inf <= 0`` are both False, so a sign check alone lets them through."""
        with pytest.raises(ValidationError, match="positive and finite"):
            TrainingConfig(rope_scaling={"type": "linear", "factor": bad_factor})

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0, -1])
    @pytest.mark.parametrize("key", ["short_factor", "long_factor"])
    def test_invalid_longrope_factor_list_entry_rejected(self, key, bad):
        factors = {"short_factor": [1.0, 1.5], "long_factor": [2.0, 3.0]}
        factors[key] = [factors[key][0], bad]
        with pytest.raises(ValidationError, match="only finite numbers"):
            TrainingConfig(rope_scaling={"type": "longrope", **factors})

    def test_non_numeric_factor_rejected(self):
        with pytest.raises(ValidationError, match="must be a number"):
            TrainingConfig(rope_scaling={"type": "linear", "factor": "4x"})

    def test_bool_factor_rejected(self):
        """``bool`` is an ``int`` subclass; ``factor: true`` must be a type error."""
        with pytest.raises(ValidationError, match="must be a number"):
            TrainingConfig(rope_scaling={"type": "linear", "factor": True})


# --- Finding 2: eval_steps > save_steps warning is decoupled from auto_revert ---


class TestEvalStepsSaveStepsWarning:
    def test_warning_fires_without_evaluation_block(self, caplog):
        """load_best_model_at_end is driven by validation-split presence, not
        auto_revert — the warning must fire even on a minimal config with no
        evaluation block (previously gated on evaluation.auto_revert)."""
        data = _full_config()
        data["training"]["eval_steps"] = 300
        data["training"]["save_steps"] = 200
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            ForgeConfig(**data)
        assert any("load_best_model_at_end may not work correctly" in r.message for r in caplog.records)

    def test_no_warning_when_eval_le_save(self, caplog):
        data = _full_config()
        data["training"]["eval_steps"] = 100
        data["training"]["save_steps"] = 200
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            ForgeConfig(**data)
        assert not any("load_best_model_at_end may not work correctly" in r.message for r in caplog.records)


# --- Finding 5: deprecation removal-version strings are not retroactively false ---


def _promised_removal_versions(messages: list[str]) -> list[str]:
    """Extract every ``vN.N.N`` token appearing in the given warning messages."""
    return [m for message in messages for m in re.findall(r"\bv\d+\.\d+\.\d+\b", message)]


def _shipping_version() -> str:
    """Return ``project.version`` from ``pyproject.toml``.

    Read from pyproject rather than ``forgelm.__version__`` so this contract
    test and ``tools/check_deprecation_targets.py`` — which enforces the same
    "target is still ahead of the shipping version" invariant repo-wide — sit
    on one oracle. Two sources of truth for "the current version" is precisely
    the drift class both are here to prevent.

    ``__version__`` is also the *weaker* oracle here: it resolves through
    ``importlib.metadata.version("forgelm")``, i.e. whatever was last
    pip-installed. In a source checkout whose editable install predates a
    version bump it lags pyproject (observed: metadata 0.9.0 vs pyproject
    0.9.1rc1), so a target that had already come due against the real shipping
    version could still read as "in the future".
    """
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    with pyproject.open("rb") as fh:
        return str(tomllib.load(fh)["project"]["version"])


class TestDeprecationRemovalVersion:
    """The removal promise must stay a *promise*, not a literal that happens to
    read correctly today.

    The earlier version of this class string-matched ``"v1.0.0" in message``,
    which passes unchanged on the day v1.0.0 actually ships with the deprecated
    fields still present — exactly the rot it was meant to catch (the target had
    already slipped v0.9.0 -> v0.10.0 -> v1.0.0). These tests instead parse the
    version out of the message and assert the *contract*: the promised version
    is the single source of truth (``DEPRECATION_REMOVAL_VERSION``) and is
    strictly ahead of the version the operator is running. ``tools/
    check_deprecation_targets.py`` enforces the same invariant repo-wide, and
    both read the shipping version from ``pyproject.toml`` so there is one
    oracle rather than two.

    All **six** runtime sites are covered: the three ``DeprecationWarning``
    messages (``use_dora``, ``use_rslora``, ``sample_packing``) *and* the three
    ``ValueError`` messages raised by ``LoraConfigModel._normalize_peft_method``
    for contradictory flags. The error paths name the removal version too, and
    an operator hitting a hard config failure is exactly the reader most likely
    to act on the date — so they carry the same contract.
    """

    def _deprecation_messages(self, factory) -> list[str]:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            obj = factory()
        messages = [str(w.message) for w in caught if issubclass(w.category, DeprecationWarning)]
        return obj, messages

    def _assert_promise_holds(self, messages: list[str], site: str) -> None:
        """Assert every removal version named in ``messages`` honours the contract.

        Two assertions per promise: it is built from the canonical constant,
        and it has not already come due against the shipping version.
        """
        shipping = _shipping_version()
        promised = _promised_removal_versions(messages)
        assert promised, f"no removal version named by {site} in {messages!r}"
        for version in promised:
            assert version == DEPRECATION_REMOVAL_VERSION, (
                f"{site} names {version} but forgelm.config.DEPRECATION_REMOVAL_VERSION "
                f"is {DEPRECATION_REMOVAL_VERSION} — build the message from the constant."
            )
            assert Version(version.lstrip("v")) > Version(shipping), (
                f"{site} promises removal in {version}, but the shipping version in "
                f"pyproject.toml is already {shipping} — the promise is retroactively "
                "false. Land the removal or retarget DEPRECATION_REMOVAL_VERSION (a "
                "YAML-field removal is MAJOR — docs/standards/release.md)."
            )

    def _validation_error_message(self, factory) -> str:
        with pytest.raises(ValidationError) as excinfo:
            factory()
        return str(excinfo.value)

    def test_use_dora_warning_promises_a_version_still_in_the_future(self):
        lc, messages = self._deprecation_messages(lambda: LoraConfigModel(use_dora=True))
        assert messages, "expected a DeprecationWarning for use_dora"
        self._assert_promise_holds(messages, "the use_dora deprecation warning")
        # The alias must keep working for the whole deprecation window.
        assert lc.method == "dora"

    def test_sample_packing_warning_promises_a_version_still_in_the_future(self):
        tc, messages = self._deprecation_messages(lambda: TrainingConfig(sample_packing=True))
        assert messages, "expected a DeprecationWarning for sample_packing"
        self._assert_promise_holds(messages, "the sample_packing deprecation warning")
        # The alias must keep forwarding for the whole deprecation window.
        assert tc.packing is True

    def test_use_rslora_warning_promises_a_version_still_in_the_future(self):
        lc, messages = self._deprecation_messages(lambda: LoraConfigModel(use_rslora=True))
        assert messages, "expected a DeprecationWarning for use_rslora"
        self._assert_promise_holds(messages, "the use_rslora deprecation warning")
        assert lc.method == "rslora"

    def test_mutually_exclusive_flags_error_promises_a_canonical_version(self):
        message = self._validation_error_message(lambda: LoraConfigModel(use_dora=True, use_rslora=True))
        assert "mutually exclusive" in message
        self._assert_promise_holds([message], "the use_dora/use_rslora exclusivity error")

    def test_use_dora_contradiction_error_promises_a_canonical_version(self):
        message = self._validation_error_message(lambda: LoraConfigModel(use_dora=True, method="pissa"))
        assert "contradicts" in message
        self._assert_promise_holds([message], "the use_dora-vs-method contradiction error")

    def test_use_rslora_contradiction_error_promises_a_canonical_version(self):
        message = self._validation_error_message(lambda: LoraConfigModel(use_rslora=True, method="pissa"))
        assert "contradicts" in message
        self._assert_promise_holds([message], "the use_rslora-vs-method contradiction error")

    def test_canonical_target_is_ahead_of_the_shipping_version(self):
        """The constant itself — checked once, independently of any message."""
        assert Version(DEPRECATION_REMOVAL_VERSION.lstrip("v")) > Version(_shipping_version())

    def test_removal_messages_use_future_tense(self):
        """A message that says a field 'is removed' in a version that has not
        shipped reads as a statement of present fact. All runtime deprecation
        strings are normalised to 'will be removed in <version>'."""
        _, dora = self._deprecation_messages(lambda: LoraConfigModel(use_dora=True))
        _, packing = self._deprecation_messages(lambda: TrainingConfig(sample_packing=True))
        for message in dora + packing:
            assert "will be removed in" in message, f"not future tense: {message!r}"
            assert "is removed in" not in message, f"present-tense removal claim: {message!r}"


# --- Findings 4/6/7: config_template completeness + no deprecated-flag demos ---


class TestTemplateCompleteness:
    def _template_text(self) -> str:
        from pathlib import Path

        return (Path(__file__).resolve().parents[1] / "config_template.yaml").read_text(encoding="utf-8")

    def test_template_has_no_deprecated_peft_flags(self):
        """Finding 4: the PEFT example must not demonstrate the deprecated
        use_dora / use_rslora booleans (scheduled for removal — the target
        lives in forgelm.config.DEPRECATION_REMOVAL_VERSION)."""
        text = self._template_text()
        assert "use_dora:" not in text
        assert "use_rslora:" not in text

    def test_template_documents_multimodal(self):
        assert "multimodal:" in self._template_text()

    def test_template_documents_data_governance(self):
        text = self._template_text()
        assert "governance:" in text
        assert "collection_method:" in text

    def test_template_documents_require_human_approval(self):
        assert "require_human_approval:" in self._template_text()


# --- Revision pins: model / classifier / judge / teacher / GRPO reward model ---

# A syntactically valid 40-hex commit SHA, built from fragments so repo-wide
# secret scanners do not read a bare 40-hex literal as a credential
# (docs/standards/regex.md "Test fixture hygiene").
FAKE_SHA40: str = "0e9e39f2" + "49a16976" + "918f6564" + "b8830bc8" + "94c89659"


class TestRevisionFieldDefaults:
    """Every pin is opt-in and absent unless the operator wrote it."""

    def test_all_five_default_to_none(self):
        cfg = ForgeConfig(**minimal_config())
        assert cfg.model.revision is None
        assert cfg.training.grpo_reward_model_revision is None
        assert SafetyConfig().classifier_revision is None
        assert JudgeConfig().judge_model_revision is None
        assert SyntheticConfig().teacher_revision is None

    def test_defaults_survive_model_dump(self):
        """A falsy-but-set default (e.g. "") would flow into from_pretrained as a
        real revision argument; None is the only value that means "unset"."""
        dumped = ForgeConfig(**minimal_config()).model_dump()
        assert dumped["model"]["revision"] is None
        assert dumped["training"]["grpo_reward_model_revision"] is None

    def test_sha_round_trips_verbatim(self):
        """The literal is never normalised — the manifest records what was asked for."""
        mixed_case = FAKE_SHA40[:8].upper() + FAKE_SHA40[8:]
        cfg = ForgeConfig(**minimal_config(model={"name_or_path": "org/model", "revision": mixed_case}))
        assert cfg.model.revision == mixed_case
        assert cfg.model_dump()["model"]["revision"] == mixed_case

    def test_all_five_accept_a_sha(self):
        cfg = ForgeConfig(
            **minimal_config(
                model={"name_or_path": "org/model", "revision": FAKE_SHA40},
                training={"grpo_reward_model": "org/reward", "grpo_reward_model_revision": FAKE_SHA40},
                evaluation={
                    "safety": {"classifier_revision": FAKE_SHA40},
                    "llm_judge": {"judge_model": "/models/local-judge", "judge_model_revision": FAKE_SHA40},
                },
                synthetic={"teacher_backend": "local", "teacher_revision": FAKE_SHA40},
            )
        )
        assert cfg.model.revision == FAKE_SHA40
        assert cfg.training.grpo_reward_model_revision == FAKE_SHA40
        assert cfg.evaluation.safety.classifier_revision == FAKE_SHA40
        assert cfg.evaluation.llm_judge.judge_model_revision == FAKE_SHA40
        assert cfg.synthetic.teacher_revision == FAKE_SHA40


class TestRevisionLiteralValidation:
    """Structural defects raise; a valid-but-symbolic ref does not."""

    @pytest.mark.parametrize(
        "bad,expected",
        [
            ("", "empty string"),
            ("  ", "whitespace"),
            (f" {FAKE_SHA40}", "whitespace"),
            (f"{FAKE_SHA40} ", "whitespace"),
            ("main branch", "whitespace"),
            (f"{FAKE_SHA40}\n", "whitespace"),
            ("main\x00evil", "control character"),
            ("-rf", "starts with"),
            ("a" * 256, "characters long"),
        ],
    )
    def test_malformed_literal_rejected(self, bad, expected):
        with pytest.raises(ValidationError, match=expected):
            ForgeConfig(**minimal_config(model={"name_or_path": "org/model", "revision": bad}))

    def test_max_length_boundary_accepted(self):
        """255 is the last accepted length; 256 is the first rejected one."""
        cfg = ModelConfig(name_or_path="org/model", revision="a" * 255)
        assert cfg.revision == "a" * 255

    @pytest.mark.parametrize(
        "field_path,build",
        [
            ("model.revision", lambda v: ModelConfig(name_or_path="org/model", revision=v)),
            (
                "training.grpo_reward_model_revision",
                lambda v: TrainingConfig(grpo_reward_model="org/reward", grpo_reward_model_revision=v),
            ),
            ("evaluation.safety.classifier_revision", lambda v: SafetyConfig(classifier_revision=v)),
            (
                "evaluation.llm_judge.judge_model_revision",
                lambda v: JudgeConfig(judge_model="/models/local", judge_model_revision=v),
            ),
            (
                "synthetic.teacher_revision",
                lambda v: SyntheticConfig(teacher_backend="local", teacher_revision=v),
            ),
        ],
    )
    def test_every_field_runs_the_shared_validator(self, field_path, build):
        """All five fields reject the same malformed literal, each naming its own path."""
        with pytest.raises(ValidationError, match="starts with"):
            build("-rf")
        assert build(FAKE_SHA40) is not None


class TestRevisionTagTrap:
    """A branch/tag is accepted but must be named out loud as not-a-pin."""

    @pytest.mark.parametrize("moving_ref", ["main", "v1.0", "refs/pr/7", "abc123", FAKE_SHA40[:39]])
    def test_moving_ref_warns(self, caplog, moving_ref):
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            cfg = ModelConfig(name_or_path="org/model", revision=moving_ref)
        assert cfg.revision == moving_ref
        assert any("is a moving ref, not a pin" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("sha", [FAKE_SHA40, FAKE_SHA40.upper()])
    def test_sha_does_not_warn(self, caplog, sha):
        """An uppercase transcription is the same commit upstream; warning on it
        would train operators to ignore the warning that matters."""
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            ModelConfig(name_or_path="org/model", revision=sha)
        assert not any("moving ref" in r.getMessage() for r in caplog.records)

    def test_warning_names_the_field_path(self, caplog):
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            SafetyConfig(classifier_revision="main")
        rendered = [r.getMessage() for r in caplog.records]
        assert any("evaluation.safety.classifier_revision" in message for message in rendered)


class TestRevisionAgainstLocalPath:
    """A pin on a local directory is inert — warn, do not raise."""

    def test_local_dir_warns_but_validates(self, caplog, tmp_path):
        """Raising here would make one YAML pass on a CI runner without the
        directory and fail on the training host that has it."""
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            cfg = ModelConfig(name_or_path=str(tmp_path), revision=FAKE_SHA40)
        assert cfg.revision == FAKE_SHA40
        rendered = [r.getMessage() for r in caplog.records]
        assert any("is a local directory" in message for message in rendered)

    def test_absent_path_does_not_warn(self, caplog, tmp_path):
        """A Hub repo ID (and a path that does not exist yet) is the normal case."""
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            ModelConfig(name_or_path=str(tmp_path / "not-created"), revision=FAKE_SHA40)
        assert not any("is a local directory" in r.getMessage() for r in caplog.records)

    def test_local_dir_without_pin_is_silent(self, caplog, tmp_path):
        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            ModelConfig(name_or_path=str(tmp_path))
        assert not any("is a local directory" in r.getMessage() for r in caplog.records)


class TestRevisionTargetValidation:
    """A pin whose repo is never loaded is a dead config, not a pin."""

    @pytest.mark.parametrize("backend", ["api", "file"])
    def test_teacher_revision_rejects_non_local_backend(self, backend):
        with pytest.raises(ValidationError, match="never loads teacher_model from the Hub"):
            SyntheticConfig(teacher_backend=backend, teacher_revision=FAKE_SHA40)

    def test_teacher_revision_accepts_local_backend(self):
        cfg = SyntheticConfig(teacher_backend="local", teacher_revision=FAKE_SHA40)
        assert cfg.teacher_revision == FAKE_SHA40

    def test_judge_revision_rejects_api_judge(self):
        with pytest.raises(ValidationError, match="never loads judge_model from the Hub"):
            JudgeConfig(judge_model="gpt-4o", judge_api_key_env="OPENAI_API_KEY", judge_model_revision=FAKE_SHA40)

    def test_judge_revision_accepts_local_judge(self):
        cfg = JudgeConfig(judge_model="/models/local-judge", judge_model_revision=FAKE_SHA40)
        assert cfg.judge_model_revision == FAKE_SHA40

    def test_grpo_reward_revision_requires_a_reward_model(self):
        with pytest.raises(ValidationError, match="names no repository"):
            TrainingConfig(grpo_reward_model_revision=FAKE_SHA40)

    def test_grpo_reward_revision_accepts_a_reward_model(self):
        cfg = TrainingConfig(grpo_reward_model="org/reward", grpo_reward_model_revision=FAKE_SHA40)
        assert cfg.grpo_reward_model_revision == FAKE_SHA40

    def test_target_validators_fire_through_the_root_config(self):
        """These are exit-1 config errors, so they must surface from ForgeConfig
        (which is what --dry-run validates), not only from the sub-model."""
        with pytest.raises(ValidationError, match="never loads teacher_model from the Hub"):
            ForgeConfig(**minimal_config(synthetic={"teacher_revision": FAKE_SHA40}))


class TestRevisionTemplateDocumentation:
    def _template_text(self) -> str:
        return (Path(__file__).resolve().parents[1] / "config_template.yaml").read_text(encoding="utf-8")

    def test_template_documents_every_pin_commented(self):
        """All five ship commented: a live SHA in the template would rot, and the
        CI dry-run must not depend on Hub state."""
        text = self._template_text()
        for field in (
            "revision:",
            "grpo_reward_model_revision:",
            "classifier_revision:",
            "judge_model_revision:",
            "teacher_revision:",
        ):
            line = next(line for line in text.splitlines() if field in line)
            assert line.lstrip().startswith("#"), f"{field} must ship commented in config_template.yaml"
