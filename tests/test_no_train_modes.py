"""Regression tests for ``forgelm.cli._no_train_modes``.

Covers P1-1 (benchmark-only loader): the loader must route through
``inference.load_model`` (not the training-time ``get_model_and_tokenizer``),
detect PEFT checkpoints by ``adapter_config.json`` presence, and pass the
adapter path through so the base model + adapter combo evaluates instead
of a fresh-init LoRA.
"""

from __future__ import annotations

import json
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml


def _bench_config(minimal_config, output_dir, **overrides):
    """Build a ForgeConfig with a benchmark task wired up."""
    from forgelm.config import ForgeConfig

    return ForgeConfig(
        **minimal_config(
            evaluation={
                "benchmark": {
                    "tasks": ["arc_easy"],
                    "min_score": 0.0,
                    "output_dir": str(output_dir),
                }
            },
            **overrides,
        )
    )


def _patch_inference_loader():
    """Patch the inference module imported by benchmark-only mode."""
    # Python 3.10's string patches can follow a stale package attribute
    # after a test restores sys.modules.
    return patch.object(import_module("forgelm.inference"), "load_model", return_value=(MagicMock(), MagicMock()))


def _passing_benchmark_result():
    result = MagicMock()
    result.passed = True
    result.failure_reason = None
    result.scores = {"arc_easy": 0.5}
    result.average_score = 0.5
    return result


def test_benchmark_only_does_not_require_training_judge_inputs(tmp_path, monkeypatch, capsys, minimal_config):
    from forgelm.cli import main

    revision = "a" * 40
    config = minimal_config(
        model={"name_or_path": "org/model", "revision": revision},
        evaluation={
            "benchmark": {"tasks": ["arc_easy"]},
            "llm_judge": {"enabled": True, "eval_dataset": str(tmp_path / "missing.jsonl")},
        },
    )
    path = tmp_path / "run.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv", ["forgelm", "--config", str(path), "--benchmark-only", "org/model", "--output-format", "json"]
    )
    with (
        _patch_inference_loader() as load_model,
        patch("forgelm.benchmark.run_benchmark", return_value=_passing_benchmark_result()),
        pytest.raises(SystemExit) as error,
    ):
        main()

    assert error.value.code == 0
    assert json.loads(capsys.readouterr().out)["benchmark"]["passed"] is True
    assert load_model.call_args.kwargs["revision"] == revision


class TestBenchmarkOnlyLoader:
    def test_plain_model_path_loads_directly(self, tmp_path, minimal_config):
        """Without adapter_config.json the path is loaded as a full model."""
        config = _bench_config(minimal_config, tmp_path / "out")
        model_dir = tmp_path / "merged_model"
        model_dir.mkdir()

        with (
            _patch_inference_loader() as load_mock,
            patch("forgelm.benchmark.run_benchmark", return_value=_passing_benchmark_result()),
        ):
            from forgelm.cli._no_train_modes import _run_benchmark_only

            _run_benchmark_only(config, str(model_dir), output_format="json")

        load_mock.assert_called_once()
        call = load_mock.call_args
        assert call.args[0] == str(model_dir)
        assert call.kwargs.get("adapter") is None

    def test_peft_checkpoint_routes_through_adapter(self, tmp_path, minimal_config):
        """When adapter_config.json is present, load_model is called with
        the base model path + adapter=<checkpoint dir>."""
        config = _bench_config(minimal_config, tmp_path / "out")
        adapter_dir = tmp_path / "adapter"
        adapter_dir.mkdir()
        (adapter_dir / "adapter_config.json").write_text(
            json.dumps({"base_model_name_or_path": "meta-llama/Llama-3-8B"})
        )

        with (
            _patch_inference_loader() as load_mock,
            patch("forgelm.benchmark.run_benchmark", return_value=_passing_benchmark_result()),
        ):
            from forgelm.cli._no_train_modes import _run_benchmark_only

            _run_benchmark_only(config, str(adapter_dir), output_format="json")

        load_mock.assert_called_once()
        call = load_mock.call_args
        assert call.args[0] == "meta-llama/Llama-3-8B", (
            f"Base model path from adapter_config.json should be the first positional arg, got {call.args[0]!r}"
        )
        assert call.kwargs.get("adapter") == str(adapter_dir), (
            "Adapter path must be forwarded so PeftModel.from_pretrained merges the saved weights"
        )

    @pytest.mark.parametrize("base_repo", ["org/base", "Org/Base", "org/different"])
    def test_revision_is_scoped_to_configured_base_repo(self, tmp_path, minimal_config, base_repo, caplog):
        from forgelm.cli._no_train_modes import _run_benchmark_only

        sha = "a" * 40
        config = _bench_config(minimal_config, tmp_path / "out", model={"name_or_path": "org/base", "revision": sha})
        (tmp_path / "adapter_config.json").write_text(json.dumps({"base_model_name_or_path": base_repo}))
        with (
            _patch_inference_loader() as load_mock,
            patch("forgelm.benchmark.run_benchmark", return_value=_passing_benchmark_result()),
        ):
            _run_benchmark_only(config, str(tmp_path), output_format="json")

        assert load_mock.call_args.args == (base_repo,)
        match = base_repo.casefold() == "org/base"
        assert load_mock.call_args.kwargs["revision"] == (sha if match else None)
        assert ("not benchmark base" in caplog.text) == (not match)

    def test_unresolved_benchmark_revision_returns_runtime_error(self, tmp_path, minimal_config, monkeypatch, capsys):
        from forgelm.cli._exit_codes import EXIT_TRAINING_ERROR
        from forgelm.cli._no_train_modes import _run_benchmark_only

        config = _bench_config(minimal_config, tmp_path, model={"name_or_path": "org/base", "revision": "moving-tag"})
        monkeypatch.setattr("forgelm.compliance._query_hub_model_revision", lambda *args: None)
        monkeypatch.setattr("forgelm.compliance._cached_snapshot_revision", lambda *args: None)
        with patch("forgelm.benchmark.run_benchmark") as bench, pytest.raises(SystemExit) as exc:
            _run_benchmark_only(config, "org/base", output_format="json")

        assert exc.value.code == EXIT_TRAINING_ERROR
        payload = json.loads(capsys.readouterr().out)
        assert payload["success"] is False
        assert "could not be resolved to a commit SHA" in payload["error"]
        bench.assert_not_called()

    @pytest.mark.parametrize("revision", ["moving-tag", "a" * 40])
    def test_offline_missing_revision_has_cli_runtime_envelope(
        self, tmp_path, minimal_config, monkeypatch, capsys, revision
    ):
        import os
        import sys

        import yaml

        from forgelm.cli import main
        from forgelm.cli._exit_codes import EXIT_TRAINING_ERROR
        from forgelm.model import _HF_OFFLINE_ENV_VARS

        cfg = _bench_config(minimal_config, tmp_path, model={"name_or_path": "org/base", "revision": revision})
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")))
        transformers = MagicMock()
        snapshot = MagicMock(side_effect=OSError("Requested snapshot is absent from the cache"))
        monkeypatch.setattr("huggingface_hub.snapshot_download", snapshot)
        monkeypatch.setitem(sys.modules, "transformers", transformers)
        monkeypatch.setitem(sys.modules, "torch", MagicMock())
        monkeypatch.setattr("forgelm.compliance._cached_snapshot_revision", lambda *args: None)
        query = MagicMock()
        monkeypatch.setattr("forgelm.compliance._query_hub_model_revision", query)
        monkeypatch.setattr(
            "sys.argv",
            [
                "forgelm",
                "--config",
                str(cfg_path),
                "--benchmark-only",
                "org/base",
                "--offline",
                "--output-format",
                "json",
            ],
        )
        for var in _HF_OFFLINE_ENV_VARS:
            monkeypatch.setenv(var, "0")
        assert all(os.environ[var] == "0" for var in _HF_OFFLINE_ENV_VARS)
        with pytest.raises(SystemExit) as exc:
            main()

        assert exc.value.code == EXIT_TRAINING_ERROR
        out = capsys.readouterr()
        payload = json.loads(out.out)
        assert payload["success"] is False
        assert payload["model_path"] == "org/base"
        assert "cache" in payload["error"]
        assert "Traceback" not in out.err
        query.assert_not_called()
        transformers.AutoTokenizer.from_pretrained.assert_not_called()
        if len(revision) == 40:
            snapshot.assert_called_once_with("org/base", revision=revision, local_files_only=True)
        else:
            snapshot.assert_not_called()

    def test_peft_checkpoint_without_base_model_fails_loudly(self, tmp_path, minimal_config):
        """If adapter_config.json lacks ``base_model_name_or_path`` we cannot
        reconstruct the base model + adapter combination; falling back to
        the adapter path would trigger a confusing ``config.json not found``
        crash deep inside PeftModel.from_pretrained.  Exit with
        EXIT_CONFIG_ERROR at the source instead.
        """
        import pytest

        from forgelm.cli._exit_codes import EXIT_CONFIG_ERROR

        config = _bench_config(minimal_config, tmp_path / "out")
        adapter_dir = tmp_path / "adapter"
        adapter_dir.mkdir()
        (adapter_dir / "adapter_config.json").write_text(json.dumps({}))

        with (
            _patch_inference_loader(),
            patch("forgelm.benchmark.run_benchmark", return_value=_passing_benchmark_result()),
            pytest.raises(SystemExit) as exc_info,
        ):
            from forgelm.cli._no_train_modes import _run_benchmark_only

            _run_benchmark_only(config, str(adapter_dir), output_format="json")

        assert exc_info.value.code == EXIT_CONFIG_ERROR

    def test_peft_checkpoint_with_corrupt_adapter_config_fails_loudly(self, tmp_path, minimal_config):
        """A truncated / malformed adapter_config.json must surface an
        actionable config error rather than crashing later."""
        import pytest

        from forgelm.cli._exit_codes import EXIT_CONFIG_ERROR

        config = _bench_config(minimal_config, tmp_path / "out")
        adapter_dir = tmp_path / "adapter"
        adapter_dir.mkdir()
        (adapter_dir / "adapter_config.json").write_text("{not valid json")

        with (
            _patch_inference_loader(),
            patch("forgelm.benchmark.run_benchmark", return_value=_passing_benchmark_result()),
            pytest.raises(SystemExit) as exc_info,
        ):
            from forgelm.cli._no_train_modes import _run_benchmark_only

            _run_benchmark_only(config, str(adapter_dir), output_format="json")

        assert exc_info.value.code == EXIT_CONFIG_ERROR

    def test_trust_remote_code_forwarded_from_config(self, tmp_path, minimal_config):
        """Finding 4: ``trust_remote_code`` flows from ``config.model`` straight
        through to ``load_model``.  ``ModelConfig.trust_remote_code`` is a real
        Pydantic field with a default, so the loader reads it directly (no
        ``getattr`` fallback that masked the field and diverged from
        ``_run_merge``'s direct access)."""
        from forgelm.config import ForgeConfig

        config = ForgeConfig(
            **minimal_config(
                model={"name_or_path": "org/model", "trust_remote_code": True},
                evaluation={
                    "benchmark": {"tasks": ["arc_easy"], "min_score": 0.0, "output_dir": str(tmp_path / "out")}
                },
            )
        )
        model_dir = tmp_path / "merged_model"
        model_dir.mkdir()

        with (
            _patch_inference_loader() as load_mock,
            patch("forgelm.benchmark.run_benchmark", return_value=_passing_benchmark_result()),
        ):
            from forgelm.cli._no_train_modes import _run_benchmark_only

            _run_benchmark_only(config, str(model_dir), output_format="json")

        assert load_mock.call_args.kwargs["trust_remote_code"] is True

    def test_get_model_and_tokenizer_not_called(self, tmp_path, minimal_config, monkeypatch):
        """Regression for P1-1: the training-time loader must not be used —
        it always wraps a fresh untrained LoRA via get_peft_model."""
        config = _bench_config(minimal_config, tmp_path / "out")
        model_dir = tmp_path / "merged_model"
        model_dir.mkdir()

        inference = import_module("forgelm.inference")
        # A previous test can leave the package pointing at an old submodule.
        monkeypatch.setattr(import_module("forgelm"), "inference", SimpleNamespace(load_model=inference.load_model))

        with (
            patch.object(import_module("forgelm.model"), "get_model_and_tokenizer") as bad_loader,
            _patch_inference_loader() as load_mock,
            patch("forgelm.benchmark.run_benchmark", return_value=_passing_benchmark_result()),
        ):
            from forgelm.cli._no_train_modes import _run_benchmark_only

            _run_benchmark_only(config, str(model_dir), output_format="json")

        load_mock.assert_called_once()
        bad_loader.assert_not_called()


def _synthetic_config(min_success_rate=0.0, sanity_failure_rate=0.2):
    from forgelm.config import ForgeConfig

    return ForgeConfig(
        model={"name_or_path": "org/base"},
        lora={"r": 8},
        training={"trainer_type": "sft"},
        data={"dataset_name_or_path": "org/data"},
        synthetic={
            "enabled": True,
            "teacher_model": "gpt-4o",
            "seed_prompts": ["p1"],
            "min_success_rate": min_success_rate,
            "sanity_failure_rate": sanity_failure_rate,
        },
    )


def _synthetic_result(successful, total):
    from forgelm.synthetic import SyntheticResult

    return SyntheticResult(
        total_prompts=total,
        successful=successful,
        failed=total - successful,
        output_file="out.jsonl",
        duration_seconds=1.0,
        errors=[],
    )


class TestGenerateDataGate:
    """F-P3-FABLE-61: a near-total generation failure must not exit 0 with
    success:true; the gate honours synthetic.min_success_rate and warns on a
    high failure rate."""

    def test_tiny_yield_below_threshold_exits_nonzero(self):
        import pytest

        from forgelm.cli._exit_codes import EXIT_TRAINING_ERROR

        config = _synthetic_config(min_success_rate=0.5)
        gen = MagicMock()
        gen.generate.return_value = _synthetic_result(successful=1, total=1000)

        with patch("forgelm.synthetic.SyntheticDataGenerator", return_value=gen):
            from forgelm.cli._no_train_modes import _run_generate_data

            with pytest.raises(SystemExit) as exc:
                _run_generate_data(config, output_format="text")
        assert exc.value.code == EXIT_TRAINING_ERROR

    def test_legacy_default_any_yield_succeeds(self, caplog):
        """With the default min_success_rate=0.0, a single yield still succeeds
        (backward compatibility) — but a >20% failure rate logs a WARNING."""
        import logging

        config = _synthetic_config(min_success_rate=0.0)
        gen = MagicMock()
        gen.generate.return_value = _synthetic_result(successful=1, total=1000)

        with patch("forgelm.synthetic.SyntheticDataGenerator", return_value=gen):
            from forgelm.cli._no_train_modes import _run_generate_data

            with caplog.at_level(logging.WARNING, logger="forgelm.cli._no_train_modes"):
                # No SystemExit — legacy any-yield-succeeds path.
                _run_generate_data(config, output_format="text")

        assert any(r.levelno == logging.WARNING and "failure rate" in r.getMessage() for r in caplog.records), (
            "a >20% failure rate must warn"
        )

    def test_json_envelope_carries_min_success_rate(self, capsys):
        config = _synthetic_config(min_success_rate=0.9)
        gen = MagicMock()
        gen.generate.return_value = _synthetic_result(successful=950, total=1000)

        with patch("forgelm.synthetic.SyntheticDataGenerator", return_value=gen):
            from forgelm.cli._no_train_modes import _run_generate_data

            _run_generate_data(config, output_format="json")
        payload = json.loads(capsys.readouterr().out)
        assert payload["success"] is True  # 0.95 >= 0.9
        assert payload["min_success_rate"] == 0.9

    def test_sanity_failure_rate_is_config_driven(self, caplog):
        """PR#63-review: a high configured sanity_failure_rate suppresses the
        warn-only message that the hardcoded 0.2 bound would have emitted."""
        import logging

        # 30% failures: above the default 0.2 bound but below a configured 0.5.
        config = _synthetic_config(min_success_rate=0.0, sanity_failure_rate=0.5)
        gen = MagicMock()
        gen.generate.return_value = _synthetic_result(successful=700, total=1000)

        with patch("forgelm.synthetic.SyntheticDataGenerator", return_value=gen):
            from forgelm.cli._no_train_modes import _run_generate_data

            with caplog.at_level(logging.WARNING, logger="forgelm.cli._no_train_modes"):
                _run_generate_data(config, output_format="text")

        assert not any("failure rate" in r.getMessage() for r in caplog.records), (
            "a 30% failure rate must not warn when sanity_failure_rate=0.5"
        )


def _merge_config(minimal_config, tmp_path, model):
    from forgelm.config import ForgeConfig

    return ForgeConfig(
        **minimal_config(
            model=model,
            merge={
                "enabled": True,
                "method": "linear",
                "models": [{"path": "adapter-a", "weight": 1.0}, {"path": "adapter-b", "weight": 1.0}],
                "output_dir": str(tmp_path / "merged"),
            },
        )
    )


def _merge_result():
    from types import SimpleNamespace

    return SimpleNamespace(success=True, method="linear", num_models=2, output_dir="merged", error=None)


class TestRunMergeRevisionPin:
    """CR-A04-027: ``--merge`` must resolve ``model.revision`` through
    ``prepare_revision_pin`` (the training loader's path) and hand the pin to
    ``merge_peft_adapters``, instead of merging onto the Hub repo's moving
    default branch."""

    @pytest.mark.parametrize("requested,pin", [("release-tag", "a" * 40), (None, "a" * 40), (None, None)])
    def test_resolved_revision_reaches_merge(self, tmp_path, minimal_config, requested, pin):
        config = _merge_config(
            minimal_config, tmp_path, {"name_or_path": "org/base", "revision": requested, "offline": True}
        )

        with (
            patch("forgelm.model.prepare_revision_pin", return_value=(pin, {})) as pin_mock,
            patch("forgelm.merging.merge_peft_adapters", return_value=_merge_result()) as merge_mock,
        ):
            from forgelm.cli._no_train_modes import _run_merge
            from forgelm.model import ROLE_BASE_MODEL

            _run_merge(config, output_format="text")

        pin_mock.assert_called_once_with("org/base", role=ROLE_BASE_MODEL, requested=requested, offline=True)
        merge_mock.assert_called_once()
        assert merge_mock.call_args.kwargs["revision"] == pin

    def test_unset_revision_with_local_base_passes_none(self, tmp_path, minimal_config):
        local_base = tmp_path / "base"
        local_base.mkdir()
        config = _merge_config(minimal_config, tmp_path, {"name_or_path": str(local_base)})

        with (
            patch("forgelm.model.prepare_revision_pin", return_value=(None, {})) as pin_mock,
            patch("forgelm.merging.merge_peft_adapters", return_value=_merge_result()) as merge_mock,
        ):
            from forgelm.cli._no_train_modes import _run_merge
            from forgelm.model import ROLE_BASE_MODEL

            _run_merge(config, output_format="text")

        pin_mock.assert_called_once_with(str(local_base), role=ROLE_BASE_MODEL, requested=None, offline=False)
        merge_mock.assert_called_once()
        assert merge_mock.call_args.kwargs["revision"] is None

    def test_unverified_revision_does_not_promise_manifest(self, tmp_path, minimal_config, caplog):
        from forgelm.cli._no_train_modes import _run_merge

        pin = "a" * 40
        config = _merge_config(minimal_config, tmp_path, {"name_or_path": "org/base", "revision": pin, "offline": True})
        with (
            patch("forgelm.compliance._cached_snapshot_revision", return_value=None),
            patch("forgelm.merging.merge_peft_adapters", return_value=_merge_result()) as merge_mock,
        ):
            _run_merge(config, output_format="text")

        assert merge_mock.call_args.kwargs["revision"] == pin
        assert "no commit SHA could be confirmed" in caplog.text
        assert "component_revisions" not in caplog.text

    def test_unresolved_symbolic_revision_refuses_to_merge(self, tmp_path, minimal_config, monkeypatch, capsys):
        import sys

        from forgelm.cli._exit_codes import EXIT_TRAINING_ERROR
        from forgelm.cli._no_train_modes import _run_merge

        config = _merge_config(
            minimal_config, tmp_path, {"name_or_path": "org/base", "revision": "moving-tag", "offline": True}
        )
        transformers = MagicMock()
        monkeypatch.setitem(sys.modules, "transformers", transformers)
        monkeypatch.setattr("forgelm.compliance._cached_snapshot_revision", lambda *args: None)

        with pytest.raises(SystemExit) as exc:
            _run_merge(config, output_format="json")

        assert exc.value.code == EXIT_TRAINING_ERROR
        output = json.loads(capsys.readouterr().out)
        assert output["success"] is False
        assert "could not be resolved to a commit SHA" in output["error"]
        transformers.AutoTokenizer.from_pretrained.assert_not_called()
        transformers.AutoModelForCausalLM.from_pretrained.assert_not_called()
