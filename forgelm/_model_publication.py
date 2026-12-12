"""Publish complete model directories without merging files into a live model."""

import json
import logging
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, TypeVar, cast

from ._artifact_paths import _check_model_destination

logger = logging.getLogger("forgelm.trainer")
_T = TypeVar("_T")


class _PublicationWorkers:
    """Coordinate candidate saving and publication across torch ranks."""

    def __init__(self) -> None:
        from torch import distributed

        self._group = distributed if distributed.is_available() and distributed.is_initialized() else None
        self.size = self._group.get_world_size() if self._group is not None else 1
        self.is_primary = self._group is None or self._group.get_rank() == 0

    def on_primary(self, operation: Callable[[], _T]) -> _T:
        """Run a filesystem operation or gate decision once and share its outcome."""
        if self._group is None or self.size == 1:
            return operation()
        payload: list[Any] = [None, None]
        if self.is_primary:
            try:
                payload[0] = operation()
            except Exception as exc:  # noqa: BLE001 — forward rank-zero failures before workers leave the same barrier.
                payload[1] = f"{type(exc).__name__}: {exc}"
        self._group.broadcast_object_list(payload, src=0)
        if payload[1] is not None:
            raise RuntimeError(payload[1])
        return cast(_T, payload[0])

    def save_on_all_ranks(self, operation: Callable[[], None]) -> None:
        """Confirm that every rank returned from the collective save successfully."""
        if self._group is None or self.size == 1:
            operation()
            return
        error = None
        try:
            operation()
        except Exception as exc:  # noqa: BLE001 — all ranks must vote before any can publish.
            error = f"{type(exc).__name__}: {exc}"
        errors: list[Optional[str]] = [None] * self.size
        self._group.all_gather_object(errors, error)
        for rank, failure in enumerate(errors):
            if failure is not None:
                raise RuntimeError(f"Collective candidate save failed on rank {rank}: {failure}")


@contextmanager
def _model_publication_lock(output_dir: str) -> Iterator[None]:
    """Serialize publication and approval decisions within an output root."""
    root = Path(output_dir)
    if not root.is_dir():
        yield
        return
    with (root / ".approval.lock").open("a+b") as lock_file:
        if os.name == "nt":  # pragma: no cover — Windows
            import msvcrt

            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)


def _reserve_model_candidate(output_dir: str, final_path: str, run_id: str, config: Any) -> str:
    """Reserve the run-specific candidate before writing any model files."""
    candidate = os.path.abspath(f"{final_path}.staging.{run_id}")
    _check_model_destination(output_dir, candidate, config)
    os.makedirs(candidate, exist_ok=False)
    return candidate


def _save_collective_model(trainer: Any, candidate: str) -> None:
    """Use Trainer's collective path and consolidate the final FSDP state."""
    if not trainer.is_fsdp_enabled:
        trainer.save_model(candidate, _internal_call=True)
        return
    plugin = trainer.accelerator.state.fsdp_plugin
    previous = (plugin.state_dict_type, plugin.state_dict_config, plugin.optim_state_dict_config)
    try:
        plugin.state_dict_config = None
        plugin.optim_state_dict_config = None
        plugin.set_state_dict_type("FULL_STATE_DICT")
        trainer.save_model(candidate, _internal_call=True)
    finally:
        plugin.state_dict_type, plugin.state_dict_config, plugin.optim_state_dict_config = previous


def _verify_collective_checkpoint(candidate: str) -> None:
    """Reject launcher checkpoints and incomplete model shards before publication."""
    root = Path(candidate)
    if (root / "latest").is_file():
        # DeepSpeed's recovery checkpoint can coexist with an empty PEFT
        # weights file left by Trainer.save_model before it fell back.
        raise RuntimeError(f"Collective save wrote a DeepSpeed recovery checkpoint at {candidate!r}, not a model.")

    # A Trainer backend may return without writing loadable weights, or
    # fall back to a backend-native recovery checkpoint.
    layouts = {
        "adapter_config.json": ("adapter_model.safetensors", "adapter_model.bin"),
        "config.json": ("model.safetensors", "pytorch_model.bin"),
    }
    for config_file, weight_files in layouts.items():
        if (root / config_file).is_file() and any(
            weights.is_file() and weights.stat().st_size for weights in (root / name for name in weight_files)
        ):
            return

    for name in ("model.safetensors.index.json", "pytorch_model.bin.index.json"):
        index = root / name
        if not index.is_file() or not (root / "config.json").is_file():
            continue
        weight_map = json.loads(index.read_text(encoding="utf-8"))["weight_map"]
        shards = set(weight_map.values())
        if shards and all(
            Path(shard).name == shard and (root / shard).is_file() and (root / shard).stat().st_size for shard in shards
        ):
            return
    raise RuntimeError(f"Collective save did not produce complete model weights at {candidate!r}.")


def _merge_collective_candidate(output_dir: str, candidate: str, config: Any) -> None:
    """Merge the saved adapter on one rank using the exact loaded base revision."""
    from .inference import load_model
    from .model import get_loaded_model_revision

    base = config.model.name_or_path
    revision = (get_loaded_model_revision(base) or {}).get("revision_pinned")
    if not os.path.isdir(base) and revision is None:
        raise RuntimeError(f"Cannot identify the original base revision for the staged adapter at {candidate!r}.")
    try:
        with tempfile.TemporaryDirectory(prefix=".merged-candidate-", dir=Path(candidate).parent) as merged:
            model, tokenizer = load_model(
                base,
                adapter=candidate,
                device_map="cpu",
                trust_remote_code=config.model.trust_remote_code,
                revision=revision,
            )
            model.save_pretrained(merged)
            tokenizer.save_pretrained(merged)
            _verify_collective_checkpoint(merged)
            _publish_model_candidate(output_dir, merged, candidate, config)
    except (OSError, RuntimeError, AttributeError, ValueError) as exc:
        raise RuntimeError(f"Could not merge the staged adapter at {candidate!r}: {exc}") from exc


def _publish_model_candidate(output_dir: str, candidate: str, final_path: str, config: Any) -> None:
    """Promote a completed candidate, restoring the prior directory on rename failure."""
    with _model_publication_lock(output_dir):
        _check_model_destination(output_dir, candidate, config)
        _check_model_destination(output_dir, final_path, config)
        final_dir = Path(final_path)
        if not final_dir.exists():
            os.replace(candidate, final_dir)
            return

        backup_root = Path(tempfile.mkdtemp(prefix=f".{final_dir.name}.previous.", dir=final_dir.parent))
        backup = backup_root / "model"
        published = False
        try:
            os.replace(final_dir, backup)
            try:
                os.replace(candidate, final_dir)
                published = True
            finally:
                if not published and not final_dir.exists():
                    os.replace(backup, final_dir)
        finally:
            if published or not backup.exists():
                try:
                    shutil.rmtree(backup_root)
                except OSError as exc:
                    logger.warning("Could not remove the publication backup directory %s: %s", backup_root, exc)
            else:
                logger.error("Publication did not complete. Previous model preserved at %s.", backup)
