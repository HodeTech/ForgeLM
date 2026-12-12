"""Publish complete model directories without merging files into a live model."""

import logging
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ._artifact_paths import _check_model_destination

logger = logging.getLogger("forgelm.trainer")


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
