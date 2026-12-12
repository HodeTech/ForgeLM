"""Unit tests for distributed training configuration (DeepSpeed/FSDP)."""

import json
import os

import pytest
import yaml
from pydantic import ValidationError

from forgelm.config import (
    DistributedConfig,
    ForgeConfig,
    load_config,
)


def _publication_worker(rank, root):
    from datetime import timedelta
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    import torch
    import torch.distributed as dist
    from peft import LoraConfig
    from safetensors.torch import save_file

    from forgelm import trainer as trainer_module
    from forgelm.config import ConfigError

    root = Path(root)
    dist.init_process_group(
        "gloo", init_method=(root / "store").as_uri(), rank=rank, world_size=2, timeout=timedelta(seconds=30)
    )
    try:
        _check_collective_retention(root, rank)
        for case in ("publish", "save-failure", "merge-failure", "recovery-only", "malformed", "config-failure"):
            output = root / case
            trainer = trainer_module.ForgeTrainer.__new__(trainer_module.ForgeTrainer)
            trainer.config = ForgeConfig(
                model={"name_or_path": str(root / "base")},
                lora={},
                data={"dataset_name_or_path": "example/data"},
                training={"output_dir": str(output), "merge_adapters": case == "merge-failure"},
            )
            if case == "config-failure":
                trainer.config.training.final_model_dir = "../outside"
            trainer.checkpoint_dir = str(output)
            trainer.run_name = "collective-save"
            trainer.audit = MagicMock(run_id=f"fg-rank{rank}")
            trainer.audit.log_event.return_value = None
            trainer.notifier = MagicMock()
            trainer.dataset = {"train": ["sample"]}
            trainer.tokenizer = MagicMock()
            trainer.trainer = SimpleNamespace(is_fsdp_enabled=False, model=None)
            trainer._run_with_oom_recovery = lambda _: SimpleNamespace(metrics={})
            trainer._apply_resource_usage = MagicMock(return_value=None)

            def save_model(path, *, _internal_call, case=case):
                target = Path(path)
                assert target.name == "final_model.staging.fg-rank0"
                assert _internal_call
                if rank == 0:
                    weights = target / "adapter_model.safetensors"
                    LoraConfig(base_model_name_or_path=str(root / "base"), target_modules=["c_attn"]).save_pretrained(
                        target
                    )
                    if case == "malformed":
                        weights.write_bytes(b"truncated")
                    else:
                        save_file({"base_model.model.c_attn.lora_A.weight": torch.ones(1, 2)}, weights)
                    if case == "recovery-only":
                        (target / "latest").write_text("global_step1", encoding="utf-8")
                if case == "save-failure" and rank == 1:
                    raise OSError("worker save failed")
                (target / f"saved-{rank}").touch()

            def finalize(path, *_args, **_kwargs):
                assert rank == 0
                assert all((Path(path) / f"saved-{worker}").is_file() for worker in (0, 1))

            trainer.trainer.save_model = save_model
            trainer._finalize_artifacts = finalize
            publish = trainer_module._publish_model_candidate

            def record_publication(*args, output=output, publish=publish):
                (output / f"published-by-{rank}").touch()
                return publish(*args)

            with (
                patch.object(trainer_module, "_publish_model_candidate", record_publication),
                patch("forgelm.inference.load_model", side_effect=OSError("merge did not finish")),
            ):
                try:
                    result = trainer._run_training_pipeline(None)
                    outcome = {"path": result.final_model_path, "run_id": result.run_id}
                except (ConfigError, RuntimeError) as exc:
                    outcome = {"error": str(exc), "type": type(exc).__name__}
            (output / f"result-{rank}.json").write_text(json.dumps(outcome), encoding="utf-8")
    finally:
        dist.destroy_process_group()


def _check_collective_retention(root, rank):
    """Real Gloo workers must all see the primary's decision, even on an I/O error."""
    from contextlib import redirect_stdout
    from io import StringIO
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    import torch.distributed as dist

    from forgelm._retention import _retention_preflight
    from forgelm.cli._exit_codes import EXIT_EVAL_FAILURE
    from forgelm.cli._pipeline import PipelineOrchestrator
    from forgelm.cli._training import _run_training_pipeline
    from forgelm.config import PipelineConfig

    cfg = ForgeConfig(
        model={"name_or_path": "org/model"},
        lora={},
        data={"dataset_name_or_path": "org/data"},
        training={"output_dir": str(root / "policy")},
        retention={"enforce": "block_on_excess"},
    )
    if rank == 0:
        old = root / "policy" / "data_audit_report.json"
        old.parent.mkdir()
        old.write_text("{}")
        os.utime(old, (1, 1))
    dist.barrier()
    stdout = StringIO()
    with redirect_stdout(stdout), pytest.raises(SystemExit) as stopped:
        _run_training_pipeline(cfg, SimpleNamespace(output_format="json"), True)
    assert stopped.value.code == EXIT_EVAL_FAILURE
    if rank == 0:
        assert json.loads(stdout.getvalue())["retention_blocked"] is True
    else:
        assert stdout.getvalue() == ""

    pipeline = PipelineConfig(output_dir=str(root / "pipeline"), stages=[{"name": "first"}])
    orchestrator = PipelineOrchestrator(cfg.model_copy(update={"pipeline": pipeline}), b"yaml", output_format="json")
    stdout = StringIO()
    with redirect_stdout(stdout):
        assert orchestrator.run() == EXIT_EVAL_FAILURE
    if rank == 0:
        result = json.loads(stdout.getvalue())
        assert result["stages"][0]["gate_decision"] == "retention_blocked"
        events = [json.loads(line) for line in (root / "pipeline" / "audit_log.jsonl").read_text().splitlines()]
        assert {event["run_id"] for event in events} == {result["pipeline_run_id"]}
        assert sum(event["event"] == "pipeline.started" for event in events) == 1
    else:
        assert stdout.getvalue() == ""

    _check_collective_resume(root, orchestrator, rank)

    audit = MagicMock(run_id=f"rank-{rank}")
    with patch("forgelm._retention._scan_retention_violations") as scan:
        scan.return_value = [{"artefact_kind": "staging_dir"}] if rank == 0 else []
        early = _retention_preflight(cfg)
        assert early is not None and not early.success
        result = _retention_preflight(cfg, audit)
        assert result is not None and result.run_id == "rank-0" and not result.success
        scan.return_value = []
        assert _retention_preflight(cfg, audit) is None
        scan.side_effect = PermissionError("cannot read policy directory")
        with pytest.raises(RuntimeError, match="cannot read policy directory"):
            _retention_preflight(cfg, audit)
        assert scan.call_count == (4 if rank == 0 else 0)
        assert audit.log_event.call_count == (3 if rank == 0 else 0)


def _check_collective_resume(root, orchestrator, rank):
    """Only the primary observes the rename. All ranks consume the same promoted state."""
    from unittest.mock import patch

    from forgelm.cli._exit_codes import EXIT_CONFIG_ERROR, EXIT_SUCCESS
    from forgelm.config import PipelineStage

    promoted = root / "policy" / "final_model"
    staging = root / "policy" / "final_model.staging.fg-waiting"
    orchestrator.pipeline.stages.append(
        PipelineStage(name="next", training={"trainer_type": "sft", "output_dir": str(root / "next")})
    )
    state = orchestrator._init_state()
    first = state.stages[0]
    first.status = "gated_pending_approval"
    first.output_model = first.staging_path = str(staging)
    if rank == 0:
        staging.mkdir()
    orchestrator._save_state(state)
    resolve = orchestrator._resolve_resume_skiplist
    with patch.object(orchestrator, "_resolve_resume_skiplist", wraps=resolve) as decision:
        assert orchestrator.run(resume_from="next") == EXIT_CONFIG_ERROR
        if rank == 0:
            staging.rename(promoted)
        with patch.object(orchestrator, "_run_stage_loop", return_value=EXIT_SUCCESS) as loop:
            assert orchestrator.run(resume_from="next") == EXIT_SUCCESS
        assert decision.call_count == (2 if rank == 0 else 0)
        previous = loop.call_args.kwargs["state"].stages[0]
        assert previous.status == "completed" and previous.published
        assert previous.output_model == str(promoted) and previous.staging_path is None
        assert loop.call_args.kwargs["stages_to_skip_completed"] == ["first"]


def test_collective_save_publishes_once_and_keeps_previous_model_on_failure(tmp_path):
    import multiprocessing

    import torch.distributed as dist
    from safetensors import safe_open

    if not dist.is_available() or not dist.is_gloo_available():
        pytest.skip("PyTorch Gloo is unavailable")
    (tmp_path / "base").mkdir()
    for name in ("publish", "save-failure", "merge-failure", "recovery-only", "malformed", "config-failure"):
        previous = tmp_path / name / "final_model"
        previous.mkdir(parents=True)
        (previous / "previous.weights").write_bytes(b"previous weights")

    workers = [
        multiprocessing.get_context("spawn").Process(target=_publication_worker, args=(rank, str(tmp_path)))
        for rank in range(2)
    ]
    for worker in workers:
        worker.start()
    try:
        for worker in workers:
            worker.join(timeout=45)
        assert [worker.exitcode for worker in workers] == [0, 0]
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()

    success = tmp_path / "publish"
    final = success / "final_model"
    with safe_open(final / "adapter_model.safetensors", framework="pt") as checkpoint:
        assert checkpoint.get_tensor("base_model.model.c_attn.lora_A.weight").tolist() == [[1.0, 1.0]]
    assert not (final / "previous.weights").exists()
    assert {p.name for p in success.glob("published-by-*")} == {"published-by-0"}
    for rank in (0, 1):
        assert json.loads((success / f"result-{rank}.json").read_text(encoding="utf-8")) == {
            "path": str(final),
            "run_id": "fg-rank0",
        }

    failures = {
        "save-failure": "worker save failed",
        "merge-failure": "merge did not finish",
        "recovery-only": "wrote a DeepSpeed recovery checkpoint",
        "malformed": "SafetensorError",
        "config-failure": "final_model_dir",
    }
    for case, message in failures.items():
        failed = tmp_path / case
        assert (failed / "final_model" / "previous.weights").read_bytes() == b"previous weights"
        assert not list(failed.glob("published-by-*"))
        candidate = failed / "final_model.staging.fg-rank0"
        assert (candidate / "adapter_model.safetensors").is_file() is (case != "config-failure")
        assert not (failed / "final_model.staging.fg-rank1").exists()
        for rank in (0, 1):
            outcome = json.loads((failed / f"result-{rank}.json").read_text(encoding="utf-8"))
            assert message in outcome["error"]
            assert outcome["type"] == ("ConfigError" if case == "config-failure" else "RuntimeError")


# --- DistributedConfig ---


class TestDistributedConfig:
    def test_defaults(self):
        d = DistributedConfig()
        assert d.strategy is None
        assert d.deepspeed_config is None
        assert d.fsdp_strategy == "full_shard"
        assert d.fsdp_auto_wrap is True
        assert d.fsdp_offload is False

    def test_deepspeed_strategy(self):
        d = DistributedConfig(strategy="deepspeed", deepspeed_config="zero2")
        assert d.strategy == "deepspeed"
        assert d.deepspeed_config == "zero2"

    def test_fsdp_strategy(self):
        d = DistributedConfig(strategy="fsdp", fsdp_strategy="shard_grad_op")
        assert d.strategy == "fsdp"
        assert d.fsdp_strategy == "shard_grad_op"

    def test_fsdp_with_offload(self):
        d = DistributedConfig(strategy="fsdp", fsdp_offload=True)
        assert d.fsdp_offload is True

    @pytest.mark.parametrize("bad_strategy", ["DeepSpeed", "ddp", "fsdpp", "horovod", "FSDP"])
    def test_strategy_unknown_value_raises(self, bad_strategy):
        # The field is a Literal["deepspeed", "fsdp"]; an unsupported value used
        # to validate and then silently run single-GPU at trainer.py (logger
        # "Unknown distributed strategy ... Ignoring.").  It must now fail at
        # config time.
        with pytest.raises(ValidationError):
            DistributedConfig(strategy=bad_strategy)

    def test_strategy_none_still_allowed(self):
        assert DistributedConfig(strategy=None).strategy is None


# --- ForgeConfig with distributed ---


class TestForgeConfigDistributed:
    def test_no_distributed(self, minimal_config):
        cfg = ForgeConfig(**minimal_config())
        assert cfg.distributed is None

    def test_deepspeed_config(self, minimal_config):
        cfg = ForgeConfig(**minimal_config(distributed={"strategy": "deepspeed", "deepspeed_config": "zero3"}))
        assert cfg.distributed.strategy == "deepspeed"
        assert cfg.distributed.deepspeed_config == "zero3"

    def test_fsdp_config(self, minimal_config):
        cfg = ForgeConfig(**minimal_config(distributed={"strategy": "fsdp", "fsdp_strategy": "shard_grad_op"}))
        assert cfg.distributed.strategy == "fsdp"
        assert cfg.distributed.fsdp_strategy == "shard_grad_op"

    def test_unsloth_distributed_raises(self, minimal_config):
        """Unsloth + distributed should raise ValueError."""
        import pytest

        with pytest.raises((ValueError, TypeError)):
            ForgeConfig(
                **minimal_config(
                    model={"name_or_path": "org/model", "backend": "unsloth"},
                    distributed={"strategy": "deepspeed"},
                )
            )

    def test_zero3_qlora_warning(self, caplog, minimal_config):
        """QLoRA + ZeRO-3 should produce a warning."""
        import logging

        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            ForgeConfig(
                **minimal_config(
                    model={"name_or_path": "org/model", "load_in_4bit": True},
                    distributed={"strategy": "deepspeed", "deepspeed_config": "zero3"},
                )
            )
        assert "QLoRA (4-bit) with DeepSpeed ZeRO-3" in caplog.text

    def test_zero2_qlora_no_warning(self, caplog, minimal_config):
        """QLoRA + ZeRO-2 should NOT produce the ZeRO-3 warning."""
        import logging

        with caplog.at_level(logging.WARNING, logger="forgelm.config"):
            ForgeConfig(
                **minimal_config(
                    model={"name_or_path": "org/model", "load_in_4bit": True},
                    distributed={"strategy": "deepspeed", "deepspeed_config": "zero2"},
                )
            )
        assert "QLoRA (4-bit) with DeepSpeed ZeRO-3" not in caplog.text


# --- YAML load with distributed ---


class TestLoadConfigDistributed:
    def test_load_deepspeed_yaml(self, tmp_path, minimal_config):
        data = minimal_config(distributed={"strategy": "deepspeed", "deepspeed_config": "zero2"})
        cfg_path = str(tmp_path / "config.yaml")
        with open(cfg_path, "w") as f:
            yaml.dump(data, f)
        cfg = load_config(cfg_path)
        assert cfg.distributed.strategy == "deepspeed"

    def test_load_fsdp_yaml(self, tmp_path, minimal_config):
        data = minimal_config(
            distributed={
                "strategy": "fsdp",
                "fsdp_strategy": "full_shard",
                "fsdp_offload": True,
            }
        )
        cfg_path = str(tmp_path / "config.yaml")
        with open(cfg_path, "w") as f:
            yaml.dump(data, f)
        cfg = load_config(cfg_path)
        assert cfg.distributed.strategy == "fsdp"
        assert cfg.distributed.fsdp_offload is True


# --- DeepSpeed config resolution ---


class TestDeepSpeedConfigResolution:
    @pytest.mark.parametrize("preset,stage", [(None, 2), ("zero2", 2), ("zero3", 3), ("zero3_offload", 3)])
    def test_packaged_presets_take_precedence(self, preset, stage, tmp_path, monkeypatch):
        from pathlib import Path

        from forgelm.trainer import ForgeTrainer

        monkeypatch.chdir(tmp_path)
        shadow = tmp_path / "configs" / "deepspeed" / f"{preset or 'zero2'}.json"
        shadow.parent.mkdir(parents=True)
        shadow.write_text("{}")
        path = Path(ForgeTrainer._resolve_deepspeed_config(preset))
        assert path.parent.name == "deepspeed_presets"
        data = json.loads(path.read_text())
        zero = data["zero_optimization"]
        assert zero["stage"] == stage
        if preset == "zero3_offload":
            assert zero["offload_optimizer"]["device"] == zero["offload_param"]["device"] == "cpu"
        for field in ("train_batch_size", "train_micro_batch_size_per_gpu", "gradient_accumulation_steps"):
            assert data[field] == "auto"

    def test_missing_resource_uses_legacy_directory_only_as_fallback(self, monkeypatch, tmp_path, caplog):
        from forgelm.config import ConfigError
        from forgelm.deepspeed_presets import resolve_deepspeed_config

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("importlib.resources.files", lambda package: tmp_path)
        with pytest.raises(ConfigError, match="DeepSpeed preset 'zero2' not found"):
            resolve_deepspeed_config()
        fallback = tmp_path / "configs" / "deepspeed" / "zero2.json"
        fallback.parent.mkdir(parents=True)
        fallback.write_text("{}")
        assert (tmp_path / resolve_deepspeed_config()) == fallback
        assert "working directory" in caplog.text

    def test_zip_resources_do_not_return_expired_paths(self, monkeypatch, tmp_path):
        import zipfile

        from forgelm.deepspeed_presets import resolve_deepspeed_config

        with zipfile.ZipFile(tmp_path / "data.zip", "w") as bundle:
            bundle.writestr("zero3.json", '{"zero_optimization":{"stage":3}}')
            monkeypatch.setattr("importlib.resources.files", lambda package: zipfile.Path(bundle))
            result = resolve_deepspeed_config("zero3")
        assert result == {"zero_optimization": {"stage": 3}}

    @pytest.mark.parametrize("preset", ["zero2", "zero3", "zero3_offload"])
    def test_upgrade_from_explicit_repo_path(self, preset, monkeypatch, tmp_path, caplog):
        from pathlib import Path

        from forgelm.config import ConfigError
        from forgelm.deepspeed_presets import resolve_deepspeed_config

        monkeypatch.chdir(tmp_path)
        path = Path("configs", "deepspeed", f"{preset}.json")
        for legacy in (str(path), f"./{path}", str(tmp_path / path)):
            assert resolve_deepspeed_config(legacy) == resolve_deepspeed_config(preset)
        assert preset in caplog.text
        with pytest.raises(ConfigError, match="not found"):
            resolve_deepspeed_config(f"elsewhere/{path}")
        path.parent.mkdir(parents=True)
        path.write_text("{}")
        assert Path(resolve_deepspeed_config(str(path))) == path
        path.write_text("[")
        with pytest.raises(ConfigError, match="as JSON"):
            resolve_deepspeed_config(str(path))

    @pytest.mark.parametrize(
        "content", [None, "[", "[]", "{}", '{"a":[NaN]}', '{"a":Infinity}', '{"a":-Infinity}', '{"a":1e999}']
    )
    def test_custom_json_preflight(self, content, tmp_path, minimal_config, capsys):
        from forgelm.cli._config_load import _load_config_or_exit
        from forgelm.cli._exit_codes import EXIT_CONFIG_ERROR
        from forgelm.deepspeed_presets import resolve_deepspeed_config

        path = tmp_path / "ds.json"
        if content is not None:
            path.write_text(content)
        config = tmp_path / "config.yaml"
        config.write_text(
            yaml.safe_dump(minimal_config(distributed={"strategy": "deepspeed", "deepspeed_config": str(path)}))
        )
        if content == "{}":
            assert _load_config_or_exit(str(config), True).distributed.deepspeed_config == str(path)
            assert resolve_deepspeed_config(str(path)) == str(path)
        else:
            with pytest.raises(SystemExit) as exc:
                _load_config_or_exit(str(config), True)
            assert exc.value.code == EXIT_CONFIG_ERROR
            assert "distributed.deepspeed_config" in json.loads(capsys.readouterr().out)["error"]

    @pytest.mark.parametrize("preset", ["zero2", "zero3", "zero3_offload"])
    def test_auto_values_have_a_trainer_substitution(self, preset, tmp_path):
        """Exercise the installed Transformers substitution passes on CPU without launching DeepSpeed."""
        from types import SimpleNamespace

        from accelerate.utils.deepspeed import HfDeepSpeedConfig as AccelerateConfig
        from transformers import TrainingArguments
        from transformers.integrations.deepspeed import HfTrainerDeepSpeedConfig

        from forgelm.deepspeed_presets import resolve_deepspeed_config

        # Without DeepSpeed installed, Transformers substitutes object for its
        # Accelerate base. Supply the real base and skip only the engine check.
        class CpuConfig(HfTrainerDeepSpeedConfig, AccelerateConfig):
            def __init__(self, path):
                AccelerateConfig.__init__(self, path)
                self.mismatches = []
                self._dtype = None

        ds = CpuConfig(resolve_deepspeed_config(preset))
        args = TrainingArguments(output_dir=str(tmp_path), use_cpu=True, report_to="none")
        ds.trainer_config_process(args)
        model = SimpleNamespace(config=SimpleNamespace(hidden_size=32))
        ds.trainer_config_finalize(args, model, num_training_steps=10)
        assert '"auto"' not in json.dumps(ds.config)
        assert ds.config["zero_optimization"]["reduce_bucket_size"] == 32 * 32
        if preset == "zero2":
            assert ds.config["zero_optimization"]["allgather_bucket_size"] == 500_000_000

    def test_missing_custom_path_raises_config_error_not_filenotfound(self, tmp_path):
        """A missing custom ``deepspeed_config`` path is an operator-fixable YAML
        mistake → ``ConfigError`` (exit 1 at the CLI), not ``FileNotFoundError``
        which the generic top-of-CLI catch maps to exit 2 (F-P2-FAB-25)."""
        from forgelm.config import ConfigError
        from forgelm.trainer import ForgeTrainer

        trainer = ForgeTrainer.__new__(ForgeTrainer)
        missing = str(tmp_path / "does_not_exist.json")
        with pytest.raises(ConfigError) as exc_info:
            trainer._resolve_deepspeed_config(missing)
        assert "deepspeed_config" in str(exc_info.value)
        # FileNotFoundError is an OSError subclass; ConfigError must NOT be one.
        assert not isinstance(exc_info.value, FileNotFoundError)

    def test_unknown_preset_raises_config_error(self):
        """An unknown preset name (typo) is also a config-class failure."""
        from forgelm.config import ConfigError
        from forgelm.trainer import ForgeTrainer

        trainer = ForgeTrainer.__new__(ForgeTrainer)
        with pytest.raises(ConfigError):
            trainer._resolve_deepspeed_config("zero99")

    def test_valid_preset_still_resolves(self):
        """The happy path is unchanged: a real preset resolves to a file path."""
        from forgelm.trainer import ForgeTrainer

        trainer = ForgeTrainer.__new__(ForgeTrainer)
        resolved = trainer._resolve_deepspeed_config("zero2")
        assert resolved.endswith("zero2.json")
        assert os.path.isfile(resolved)


# --- Dry-run with distributed ---


class TestDryRunDistributed:
    def test_dry_run_json_shows_distributed(self, tmp_path, capsys, minimal_config):
        from forgelm.cli import _run_dry_run

        cfg = ForgeConfig(**minimal_config(distributed={"strategy": "deepspeed", "deepspeed_config": "zero3"}))
        _run_dry_run(cfg, "json")
        result = json.loads(capsys.readouterr().out)
        assert result["distributed"] == "deepspeed"

    def test_dry_run_json_no_distributed(self, capsys, minimal_config):
        from forgelm.cli import _run_dry_run

        cfg = ForgeConfig(**minimal_config())
        _run_dry_run(cfg, "json")
        result = json.loads(capsys.readouterr().out)
        assert result["distributed"] is None


# --- Missing-DeepSpeed diagnostics ---


class TestDeepSpeedAvailabilityCheck:
    """ForgeLM never imports DeepSpeed itself — it hands ``deepspeed=<config>``
    to ``TrainingArguments``. Without this check the missing-dependency error
    surfaces from inside Transformers, naming neither ForgeLM's extra nor the
    config key that asked for it.

    The check matters more than it used to: the ``distributed`` extra now
    carries ``sys_platform != 'win32'`` (DeepSpeed publishes no Windows
    wheels, and an unmarked requirement failed the *whole* install there on a
    source build), so on Windows ``pip install forgelm[distributed]``
    succeeds with DeepSpeed absent and this is the first place the operator
    can learn that.
    """

    @staticmethod
    def _without_deepspeed(monkeypatch):
        import builtins

        real = builtins.__import__

        def fake(name, *args, **kwargs):
            if name == "deepspeed":
                raise ImportError("No module named 'deepspeed'")
            return real(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake)

    def test_raises_import_error_naming_the_extra(self, monkeypatch):
        from forgelm.trainer import ForgeTrainer

        self._without_deepspeed(monkeypatch)
        with pytest.raises(ImportError) as exc:
            ForgeTrainer._check_deepspeed_available()
        message = str(exc.value)
        assert "pip install forgelm[distributed]" in message
        assert "distributed.strategy='deepspeed'" in message

    def test_message_points_windows_users_at_fsdp(self, monkeypatch):
        """The extra installs nothing on Windows, so 'install it' is not enough."""
        from forgelm.trainer import ForgeTrainer

        self._without_deepspeed(monkeypatch)
        with pytest.raises(ImportError) as exc:
            ForgeTrainer._check_deepspeed_available()
        assert "fsdp" in str(exc.value).lower()

    def test_passes_when_deepspeed_is_importable(self, monkeypatch):
        """Must not raise on a machine that has it — a check that always fires
        is a check that gets deleted."""
        import sys
        import types

        from forgelm.trainer import ForgeTrainer

        monkeypatch.setitem(sys.modules, "deepspeed", types.ModuleType("deepspeed"))
        ForgeTrainer._check_deepspeed_available()  # no raise

    def test_fsdp_strategy_does_not_require_deepspeed(self, monkeypatch, minimal_config):
        """The check is scoped to the strategy that needs it."""
        from forgelm.trainer import ForgeTrainer

        self._without_deepspeed(monkeypatch)
        cfg = ForgeConfig(**minimal_config(distributed={"strategy": "fsdp"}))
        kwargs: dict = {}
        ForgeTrainer._apply_distributed_config(object.__new__(ForgeTrainer), kwargs, cfg.distributed)
        assert "deepspeed" not in kwargs


# --- FSDP: strategies transformers' FSDP2 default cannot express (#104) ---


class TestFsdp1OnlyStrategiesAreRejectedAtConfigTime:
    """``no_shard`` and ``hybrid_shard`` used to pass ``--dry-run`` and exit 2 at trainer construction.

    transformers 5.10+ runs FSDP2 by default and raises ``fsdp=hybrid_shard is only available with FSDP1`` when
    ``TrainingArguments`` is built, so the config is refused up front (exit 1) instead of after the model is loaded.
    """

    @pytest.mark.parametrize("strategy", ["no_shard", "hybrid_shard"])
    def test_the_schema_refuses_them(self, strategy):
        with pytest.raises(ValidationError, match="fsdp_strategy"):
            DistributedConfig(strategy="fsdp", fsdp_strategy=strategy)

    @pytest.mark.parametrize("strategy", ["no_shard", "hybrid_shard"])
    def test_dry_run_exits_with_a_config_error(self, tmp_path, minimal_config, strategy):
        from unittest.mock import patch

        from forgelm.cli import EXIT_CONFIG_ERROR, main

        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(yaml.dump(minimal_config(distributed={"strategy": "fsdp", "fsdp_strategy": strategy})))
        with patch("sys.argv", ["forgelm", "--config", str(cfg_path), "--dry-run"]):
            with pytest.raises(SystemExit) as exc_info:
                main()
        assert exc_info.value.code == EXIT_CONFIG_ERROR

    @pytest.mark.parametrize("strategy", ["full_shard", "shard_grad_op"])
    @pytest.mark.parametrize("auto_wrap", [True, False])
    @pytest.mark.parametrize("offload", [True, False])
    @pytest.mark.parametrize("prefetch", ["backward_pre", "backward_post"])
    @pytest.mark.parametrize("state_dict", ["FULL_STATE_DICT", "SHARDED_STATE_DICT"])
    def test_every_accepted_variant_builds_training_arguments(
        self, tmp_path, strategy, auto_wrap, offload, prefetch, state_dict
    ):
        """What the schema accepts must be what ``TrainingArguments`` accepts (no config that dies later)."""
        from types import SimpleNamespace

        from accelerate import FullyShardedDataParallelPlugin
        from transformers import TrainingArguments

        from forgelm.trainer import ForgeTrainer

        dist_cfg = DistributedConfig(
            strategy="fsdp",
            fsdp_strategy=strategy,
            fsdp_auto_wrap=auto_wrap,
            fsdp_offload=offload,
            fsdp_backward_prefetch=prefetch,
            fsdp_state_dict_type=state_dict,
        )
        kwargs: dict = {}
        ForgeTrainer._apply_distributed_config(SimpleNamespace(), kwargs, dist_cfg)

        assert kwargs["fsdp"] is True
        assert kwargs["fsdp_config"]["version"] == 2
        args = TrainingArguments(output_dir=str(tmp_path), use_cpu=True, report_to=[], **kwargs)
        plugin = FullyShardedDataParallelPlugin(**args.fsdp_plugin_args)
        assert plugin.fsdp_version == 2
        assert plugin.reshard_after_forward is (strategy == "full_shard")
        assert plugin.state_dict_type.name == state_dict
        assert (plugin.auto_wrap_policy is not None) is auto_wrap
        assert (type(plugin.cpu_offload).__name__ == "CPUOffloadPolicy") is offload
        assert plugin.backward_prefetch is None


@pytest.mark.parametrize("prefetch", ["backward_pre", "backward_post"])
def test_fsdp_warns_only_on_explicit_legacy_prefetch(minimal_config, caplog, prefetch):
    ForgeConfig(**minimal_config(distributed={"strategy": "fsdp", "fsdp_auto_wrap": False}))
    ForgeConfig(**minimal_config(distributed={"strategy": "deepspeed", "fsdp_backward_prefetch": prefetch}))
    assert "distributed.fsdp_" not in caplog.text
    ForgeConfig(**minimal_config(distributed={"strategy": "fsdp", "fsdp_backward_prefetch": prefetch}))
    assert f"distributed.fsdp_backward_prefetch={prefetch} has no effect" in caplog.text
