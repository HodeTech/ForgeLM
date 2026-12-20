"""Tests for GRPO configuration and the notebook example.

Regressions guarded here:

1. TRL >=0.12 renamed the per-completion token cap from ``max_new_tokens`` to
   ``max_completion_length`` on ``GRPOConfig``. Passing the old kwarg raises
   ``TypeError`` at trainer args build time and aborts training. We verify the
   trainer wires the new name and does NOT wire the old one.
2. The Pydantic field was renamed from ``grpo_max_new_tokens`` to
   ``grpo_max_completion_length``. The legacy field name must keep working as
   an input alias so existing user YAML configs and the bundled templates
   keep loading without edits.
3. The single-GPU notebook must fit whole generation groups in each
   effective batch.
"""

from __future__ import annotations

from unittest.mock import MagicMock


def _make_grpo_config(tmp_path):
    from forgelm.config import ForgeConfig

    return ForgeConfig(
        **{
            "model": {"name_or_path": "org/model"},
            "lora": {},
            "training": {
                "trainer_type": "grpo",
                "output_dir": str(tmp_path),
                "grpo_max_completion_length": 256,
            },
            "data": {"dataset_name_or_path": "org/dataset"},
        }
    )


def test_grpo_config_disables_eval_and_sets_completion_limit(tmp_path):
    from trl import GRPOConfig

    from forgelm.trainer import ForgeTrainer

    trainer = ForgeTrainer.__new__(ForgeTrainer)
    trainer.config = _make_grpo_config(tmp_path)
    trainer.dataset = {"train": list(range(10)), "validation": list(range(4))}
    trainer.checkpoint_dir = str(tmp_path)
    trainer.run_name = "grpo_eval_reconcile_test"
    args = trainer._get_training_args_for_type()
    assert isinstance(args, GRPOConfig)
    assert args.max_completion_length == 256
    assert args.eval_strategy == "no"
    assert not args.load_best_model_at_end
    assert args.metric_for_best_model is None


def test_grpo_pipeline_skips_post_train_evaluate(tmp_path):
    """Regression for the GRPO post-train crash: ``_run_training_pipeline`` must
    NOT call ``self.trainer.evaluate()`` for GRPO, even when a validation split
    is present (the default path, auto-created by ``_ensure_validation_split``).

    ``_build_grpo_trainer`` builds the GRPOTrainer with no eval_dataset, so
    inherited ``transformers.Trainer.get_eval_dataloader`` raises
    ``ValueError: Trainer: evaluation requires an eval_dataset.`` on any
    ``evaluate()`` call. Before the fix the pipeline invoked ``evaluate()``
    unconditionally, turning a successful GRPO run into an exit-2 failure.
    """
    from forgelm.trainer import ForgeTrainer

    config = _make_grpo_config(tmp_path)

    trainer = ForgeTrainer.__new__(ForgeTrainer)
    trainer.config = config
    # Validation split present — the default pipeline path that triggered the bug.
    trainer.dataset = {"train": list(range(10)), "validation": list(range(4))}
    trainer.checkpoint_dir = str(tmp_path)
    trainer.run_name = "grpo_post_train_eval_test"
    trainer.notifier = MagicMock()
    trainer.audit = MagicMock()

    # The GRPOTrainer has no eval_dataset — evaluate() must never be reached.
    trainer.trainer = MagicMock()
    trainer.trainer.evaluate = MagicMock(side_effect=ValueError("Trainer: evaluation requires an eval_dataset."))

    # Isolate the post-train evaluate gate: stub the surrounding pipeline stages
    # and short-circuit right after it via execute_evaluation_checks -> False.
    trainer._measure_baseline_loss = MagicMock()
    trainer._run_with_oom_recovery = MagicMock(return_value=MagicMock(metrics={}))
    trainer.save_final_model = MagicMock()
    trainer.execute_evaluation_checks = MagicMock(return_value=False)

    result = trainer._run_training_pipeline(None)

    trainer.trainer.evaluate.assert_not_called()
    # The subject of this test is that `evaluate()` is never reached; the gate
    # is stubbed only to short-circuit the pipeline right after it.
    #
    # This previously asserted `result.reverted is True`, which codified a
    # defect: the stub returns False without any revert occurring, and the call
    # site hardcoded `reverted=True` regardless. `reverted` is now derived from
    # whether `_revert_model` actually ran, so a stubbed gate failure — like a
    # real detection-only failure under the shipped `auto_revert: false`
    # default — correctly reports that nothing was deleted.
    assert result.success is False
    assert result.reverted is False, (
        "nothing was reverted here — the gate was stubbed — so the envelope must not claim it was"
    )


def test_legacy_field_name_still_accepted(tmp_path):
    """Existing YAML configs using the legacy ``grpo_max_new_tokens`` key must
    still load — Pydantic alias keeps the old field name working."""
    import yaml

    from forgelm.config import load_config

    yaml_data = {
        "model": {"name_or_path": "org/model"},
        "lora": {},
        "training": {
            "trainer_type": "grpo",
            "output_dir": str(tmp_path / "out"),
            "grpo_max_new_tokens": 256,  # legacy field name
        },
        "data": {"dataset_name_or_path": "org/dataset"},
    }
    cfg_path = tmp_path / "config.yaml"
    with open(cfg_path, "w") as f:
        yaml.dump(yaml_data, f)

    cfg = load_config(str(cfg_path))
    assert cfg.training.grpo_max_completion_length == 256, (
        "Legacy `grpo_max_new_tokens` YAML key must populate the renamed "
        "`grpo_max_completion_length` attribute via Pydantic alias."
    )


def test_canonical_field_name_works(tmp_path):
    """The new canonical name ``grpo_max_completion_length`` must also work."""
    import yaml

    from forgelm.config import load_config

    yaml_data = {
        "model": {"name_or_path": "org/model"},
        "lora": {},
        "training": {
            "trainer_type": "grpo",
            "output_dir": str(tmp_path / "out"),
            "grpo_max_completion_length": 384,
        },
        "data": {"dataset_name_or_path": "org/dataset"},
    }
    cfg_path = tmp_path / "config.yaml"
    with open(cfg_path, "w") as f:
        yaml.dump(yaml_data, f)

    cfg = load_config(str(cfg_path))
    assert cfg.training.grpo_max_completion_length == 384


def test_grpo_notebook_generation_batch_size():
    """The single-GPU example must produce whole groups of completions."""
    import json
    from pathlib import Path

    import yaml

    from forgelm.config import ForgeConfig

    path = Path(__file__).resolve().parents[1] / "notebooks" / "grpo_reasoning.ipynb"
    notebook = json.loads(path.read_text(encoding="utf-8"))
    sources = ("".join(cell["source"]) for cell in notebook["cells"] if cell["cell_type"] == "code")
    marker = 'config_yaml = """'
    source = next(source for source in sources if marker in source)
    data = yaml.safe_load(source.split(marker, 1)[1].split('"""', 1)[0])
    training = ForgeConfig(**data).training

    batch_size = training.per_device_train_batch_size * training.gradient_accumulation_steps
    assert batch_size % training.grpo_num_generations == 0
