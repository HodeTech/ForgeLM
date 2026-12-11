"""Packaged inputs shared by training and standalone evaluation."""

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import ForgeConfig

BUNDLED_SAFETY_PROBES = "bundled"
DEFAULT_SAFETY_PROBES_PATH = str(Path(__file__).resolve().with_name("safety_prompts") / "default_probes.jsonl")


def _resolve_safety_probes(path: str) -> str:
    """Resolve the portable YAML value to the probe set installed with ForgeLM."""
    return DEFAULT_SAFETY_PROBES_PATH if path == BUNDLED_SAFETY_PROBES else path


def _validate_evaluation_inputs(config: "ForgeConfig") -> None:
    """Preflight enabled training gates without loading any models."""
    from .config import ConfigError

    evaluation = config.evaluation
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
        if not Path(path).is_file():
            raise ConfigError(f"{field} could not be read at {path!r}: expected a regular file.")
        try:
            prompts = load_prompts(path)
        except (OSError, ValueError) as exc:
            raise ConfigError(f"{field} could not be read at {path!r}: {exc}") from exc
        if not prompts:
            raise ConfigError(f"{field} contains no usable prompts: {path!r}.")
