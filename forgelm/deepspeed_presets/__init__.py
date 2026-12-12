"""Resolve DeepSpeed configuration before model loading, without importing DeepSpeed."""

import json
import logging
import math
from importlib import resources
from pathlib import Path
from typing import Any, Dict, Optional, Union

from ..config import ConfigError

logger = logging.getLogger("forgelm.deepspeed_presets")


_PRESETS = ("zero2", "zero3", "zero3_offload")


def _finite_float(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise ValueError(f"Non-finite JSON number: {token}")
    return number


def resolve_deepspeed_config(config_ref: Optional[str] = None) -> Union[str, Dict[str, Any]]:
    """Return a validated path or, for non-filesystem resources, a fresh Trainer config."""
    name = config_ref or "zero2"
    path = Path(name)
    # Only the three documented checkout paths moved. Never shadow a user's
    # file (even an invalid one), or reinterpret an unrelated missing path.
    if path.stem in _PRESETS and path.suffix == ".json":
        legacy = Path("configs", "deepspeed", path.name)
        if path in (legacy, Path.cwd() / legacy) and not path.exists() and not path.is_symlink():
            logger.warning(
                "DeepSpeed preset %s moved into ForgeLM. Use distributed.deepspeed_config: %s.", name, path.stem
            )
            name = path.stem
    if name in _PRESETS:
        resource = resources.files(__package__).joinpath(f"{name}.json")
        if resource.is_file():
            path = resource
        else:
            path = Path("configs", "deepspeed", f"{name}.json")
            if not path.is_file():
                raise ConfigError(
                    f"DeepSpeed preset '{name}' not found. Reinstall ForgeLM or set "
                    "distributed.deepspeed_config to an existing JSON file."
                )
            logger.warning("Missing packaged DeepSpeed preset '%s'. Using %s from the working directory.", name, path)

    try:
        if not path.is_file():
            raise ConfigError(
                f"DeepSpeed config not found: {name}. Set distributed.deepspeed_config to an existing JSON file "
                "or a built-in preset (zero2 / zero3 / zero3_offload)."
            )
        config = json.loads(path.read_text(encoding="utf-8"), parse_constant=_finite_float, parse_float=_finite_float)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Cannot read distributed.deepspeed_config {name!r} as JSON: {exc}") from exc
    if not isinstance(config, dict):
        raise ConfigError(f"distributed.deepspeed_config {name!r} must contain a JSON object.")
    # A zip loader cannot provide a permanent path to Transformers.
    return str(path) if isinstance(path, Path) else config
