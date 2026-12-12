"""Validate the network integrations selected for an offline training run."""

from __future__ import annotations

from contextlib import contextmanager
from threading import RLock
from typing import TYPE_CHECKING, Iterator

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
    for stage in stages or [None]:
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


# Datasets checks import-time flags *before* it consults DownloadConfig.
# Serialize scoped overrides, including nested calls from evaluation tasks.
_HF_CACHE_LOCK = RLock()


@contextmanager
def _hf_cache_scope(offline: bool) -> Iterator[None]:
    """Apply offline flags even when Datasets, Hub or TRL was imported before the CLI."""
    with _HF_CACHE_LOCK:
        if not offline:
            yield
            return
        from datasets import config
        from huggingface_hub import constants

        previous = config.HF_HUB_OFFLINE, config.HF_DATASETS_OFFLINE, constants.HF_HUB_OFFLINE
        try:
            config.HF_HUB_OFFLINE = config.HF_DATASETS_OFFLINE = constants.HF_HUB_OFFLINE = True
            yield
        finally:
            config.HF_HUB_OFFLINE, config.HF_DATASETS_OFFLINE, constants.HF_HUB_OFFLINE = previous
