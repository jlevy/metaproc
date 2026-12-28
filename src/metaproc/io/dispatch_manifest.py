"""Dispatch manifest — per-step record of submitted worker Batch jobs.

Written after ``dispatch_to_workers()`` submits jobs, read on resume to
adopt running workers instead of blindly redispatching. Mutations are
serialized across concurrent writers by ``xflock`` (``.dispatch-manifest.lock``).
"""

from __future__ import annotations

import logging
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from frontmatter_format import read_yaml_file, to_yaml_string
from strif import atomic_write_text
from xflock import xflock

from metaproc.paths import DISPATCH_MANIFEST_FILE, step_state_dir

log = logging.getLogger(__name__)

DISPATCH_MANIFEST_LOCK_DIR = ".dispatch-manifest.lock"
DISPATCH_MANIFEST_LOCK_TIMEOUT_S = 30.0
DISPATCH_MANIFEST_LOCK_POLL_S = 0.05


def _manifest_path(run_dir: Path, step_id: str) -> Path:
    """Return manifest path: ``<run>/.state/steps/<step_id>/dispatch-manifest.yaml``."""
    return step_state_dir(run_dir, step_id) / DISPATCH_MANIFEST_FILE


def _manifest_lock_path(run_dir: Path, step_id: str) -> Path:
    """Return lock path: ``<run>/.state/steps/<step_id>/.dispatch-manifest.lock``."""
    return step_state_dir(run_dir, step_id) / DISPATCH_MANIFEST_LOCK_DIR


@contextmanager
def _manifest_lock(run_dir: Path, step_id: str) -> Generator[None]:
    """Serialize dispatch-manifest mutations for a step via ``xflock``."""
    with xflock(
        _manifest_lock_path(run_dir, step_id),
        timeout=DISPATCH_MANIFEST_LOCK_TIMEOUT_S,
        poll_interval=DISPATCH_MANIFEST_LOCK_POLL_S,
        make_parents=True,
    ):
        yield


def _write_dispatch_manifest_unlocked(
    run_dir: Path,
    step_id: str,
    *,
    worker_jobs: Sequence[object],
    num_items: int,
    variant: str = "",
) -> Path:
    path = _manifest_path(run_dir, step_id)

    data: dict[str, object] = {
        "step_id": step_id,
        "dispatched_at": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S"),
        "num_items": num_items,
        "num_workers": len(worker_jobs),
        "variant": variant,
        "workers": list(worker_jobs),
    }

    atomic_write_text(path, to_yaml_string(data), make_parents=True)

    log.info("Wrote dispatch manifest: %s (%d workers)", path, len(worker_jobs))
    return path


def write_dispatch_manifest(
    run_dir: Path,
    step_id: str,
    *,
    worker_jobs: Sequence[object],
    num_items: int,
    variant: str = "",
) -> Path:
    """Persist the dispatch manifest after workers are submitted.

    ``worker_jobs`` is the list returned by ``_submit_workers()`` — each
    dict has ``worker_id``, ``job_name``, ``job_id``, ``items_count``,
    and ``items``.
    """
    with _manifest_lock(run_dir, step_id):
        return _write_dispatch_manifest_unlocked(
            run_dir,
            step_id,
            worker_jobs=worker_jobs,
            num_items=num_items,
            variant=variant,
        )


def read_dispatch_manifest(run_dir: Path, step_id: str) -> dict[str, object] | None:
    """Read the dispatch manifest for a step, or None if it doesn't exist."""
    path = _manifest_path(run_dir, step_id)
    try:
        raw = read_yaml_file(path)
    except FileNotFoundError:
        return None
    except Exception:
        log.warning("Corrupt dispatch manifest: %s", path, exc_info=True)
        return None
    if not isinstance(raw, dict):
        log.warning("Corrupt dispatch manifest: %s", path)
        return None
    return raw


def append_dispatch_manifest(
    run_dir: Path,
    step_id: str,
    *,
    worker_jobs: Sequence[object],
) -> Path:
    """Append newly submitted workers to an existing dispatch manifest."""
    with _manifest_lock(run_dir, step_id):
        existing = read_dispatch_manifest(run_dir, step_id)
        if existing is None:
            return _write_dispatch_manifest_unlocked(
                run_dir, step_id, worker_jobs=worker_jobs, num_items=0
            )

        workers = existing.get("workers")
        merged_workers = list(workers) if isinstance(workers, list) else []
        merged_workers.extend(worker_jobs)

        data: dict[str, object] = dict(existing)
        data["workers"] = merged_workers
        data["num_workers"] = len(merged_workers)

        path = _manifest_path(run_dir, step_id)
        atomic_write_text(path, to_yaml_string(data), make_parents=True)
        return path
