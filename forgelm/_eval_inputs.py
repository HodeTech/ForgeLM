"""Packaged inputs shared by training and standalone evaluation."""

from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .config import EvaluationConfig, PipelineConfig

BUNDLED_SAFETY_PROBES = "bundled"
DEFAULT_SAFETY_PROBES_PATH = str(Path(__file__).resolve().with_name("safety_prompts") / "default_probes.jsonl")


def _resolve_safety_probes(path: str) -> str:
    """Resolve the portable YAML value to the probe set installed with ForgeLM."""
    return DEFAULT_SAFETY_PROBES_PATH if path == BUNDLED_SAFETY_PROBES else path


def _validate_evaluation_inputs(evaluation: "Optional[EvaluationConfig]") -> None:
    """Preflight enabled training gates without loading any models."""
    from .config import ConfigError

    if evaluation is None:
        return

    prompt_files = []
    if evaluation.safety and evaluation.safety.enabled:
        from .safety._inputs import _load_safety_prompts

        prompt_files.append(
            (
                "evaluation.safety.test_prompts",
                _resolve_safety_probes(evaluation.safety.test_prompts),
                _load_safety_prompts,
            )
        )
    if evaluation.llm_judge and evaluation.llm_judge.enabled:
        from .judge import _load_eval_prompts

        prompt_files.append(
            ("evaluation.llm_judge.eval_dataset", evaluation.llm_judge.eval_dataset, _load_eval_prompts)
        )

    for field, path, load_prompts in prompt_files:
        try:
            if not Path(path).is_file():
                raise OSError("expected a regular file")
            prompts = load_prompts(path)
        except (OSError, ValueError) as exc:
            raise ConfigError(f"{field} could not be read at {path!r}: {exc}") from exc
        if not prompts:
            raise ConfigError(f"{field} contains no usable prompts: {path!r}.")


def _validate_pipeline_evaluation_inputs(
    pipeline: "PipelineConfig",
    root_evaluation: "Optional[EvaluationConfig]",
    *,
    stage_filter: Optional[str],
    completed_stages: list[str],
) -> None:
    """Check inputs before any stage trains while honoring stage selection and resume."""
    from .config import ConfigError

    errors = []
    for stage in pipeline.stages:
        if (stage_filter is not None and stage.name != stage_filter) or stage.name in completed_stages:
            continue
        evaluation = stage.evaluation if stage.evaluation is not None else root_evaluation
        try:
            _validate_evaluation_inputs(evaluation)
        except ConfigError as exc:
            errors.append(f"Stage {stage.name!r}: {exc}")
    if errors:
        raise ConfigError("\n".join(errors))
