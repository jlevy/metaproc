"""Opt-in scalar output retention, using the existing attempt tree and result record."""

from pathlib import Path

from metaproc.engine.dep_state import fingerprint_step
from metaproc.engine.validation import resolve_output_fpath
from metaproc.errors import CLIError
from metaproc.io import copyfile_atomic
from metaproc.io.digests import file_sha256, verify_file_sha256
from metaproc.io.state_io import (
    read_attempt_history_at,
    read_result_at,
    read_status_at,
    validate_task_status_identity_at,
)
from metaproc.models.plan import ResolvedStep
from metaproc.models.runtime import AttemptDisposition, SelectedInput, StatusRecord
from metaproc.paths import attempt_state_dir, step_task_state_dir


def _retained_path(state_dir: Path, attempt_id: str, original: str) -> Path:
    return attempt_state_dir(state_dir, attempt_id) / ("retained-" + Path(original).name)


def retain_output(
    step: ResolvedStep,
    state_dir: Path,
    running: StatusRecord,
    outputs: dict[str, str],
    artifact_dir: Path | None,
) -> str | None:
    """Copy after validation, before committing success. Failed attempts publish nothing."""
    name = step.retained_output
    if name is None:
        return None
    if not running.attempt_id or name not in outputs or artifact_dir is None:
        raise CLIError(f"Cannot retain {step.step_id}.{name} without an attempt and output path")
    source = resolve_output_fpath(outputs[name], artifact_dir)
    path = _retained_path(state_dir, running.attempt_id, outputs[name])
    try:
        if not source.is_file():
            raise CLIError(f"Cannot retain {step.step_id}.{name}: expected a file at {source}")
        copyfile_atomic(source, path)
        return file_sha256(path)
    except OSError as exc:
        raise CLIError(f"Cannot retain {step.step_id}.{name}: {exc}") from exc


def select_output(run_dir: Path, run_id: str, producer: ResolvedStep) -> SelectedInput:
    """Verify the last success even when a newer attempt failed or was lost."""
    source = producer.step_id
    name = producer.retained_output
    state_dir = step_task_state_dir(run_dir, source)
    try:
        status = read_status_at(state_dir)
        if status is None or status.state not in {"completed", "cached", "failed"}:
            raise ValueError("no terminal producer status")
        validate_task_status_identity_at(
            state_dir, status, run_id=run_id, step_id=source, item_key=None
        )
        result = read_result_at(state_dir)
        # result.yaml survives a failed retry. Never walk past a success with missing
        # or incompatible evidence to pick an older, potentially stale file.
        latest = next(
            (
                a
                for a in reversed(read_attempt_history_at(state_dir))
                if a.disposition is AttemptDisposition.succeeded
            ),
            None,
        )
        if (
            latest is None
            or result is None
            or not result.validated
            or result.state != "completed"
            or result.attempt_id != latest.attempt_id
            or result.run_id != run_id
            or result.step_id != source
            or result.step_hash != fingerprint_step(producer)
            or not result.retained_sha256
            or not name
            or name not in result.outputs
        ):
            raise ValueError("no compatible validated result for the last successful attempt")
        path = _retained_path(state_dir, latest.attempt_id, result.outputs[name])
        digest = verify_file_sha256(path, result.retained_sha256, metadata_name="retained_sha256")
        return SelectedInput(
            step_id=source,
            output_name=name,
            attempt_id=latest.attempt_id,
            sha256=digest,
            path=str(path.relative_to(run_dir)),
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise CLIError(f"Cannot select last_successful for {source}.{name}: {exc}") from exc
