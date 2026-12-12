"""Validate the network integrations selected for an offline training run."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import ForgeConfig


def _validate_offline(config: ForgeConfig) -> None:
    """Check root and stage overrides before dispatch, including synthetic-only runs."""
    offline = config.model.offline
    if offline and config.synthetic and config.synthetic.enabled and config.synthetic.teacher_backend == "api":
        raise ValueError(
            "Offline mode requires synthetic.teacher_backend to be local or file. Disable the API teacher."
        )
    stages = config.pipeline.stages if config.pipeline else []
    for stage in [None, *stages]:
        if not (offline or (stage and stage.model and stage.model.offline)):
            continue
        scope = f"pipeline stage {stage.name!r}" if stage else "root config"
        training = stage.training if stage and stage.training else config.training
        evaluation = stage.evaluation if stage and stage.evaluation else config.evaluation
        if training.report_to in ("wandb", "mlflow"):
            raise ValueError(f"Offline mode requires training.report_to: none or tensorboard in {scope}.")
        judge = evaluation.llm_judge if evaluation else None
        if judge and judge.enabled and judge.judge_api_key_env:
            raise ValueError(
                f"Offline mode forbids evaluation.llm_judge.judge_api_key_env in {scope}. "
                "Configure a local judge or disable the API judge."
            )
