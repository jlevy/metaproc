"""Keep one verified file set per scalar task. Only selection is opt-in."""

import logging
from pathlib import Path

from metaproc.engine.dep_state import fingerprint_step
from metaproc.engine.placeholders import resolve_output_paths
from metaproc.engine.validation import resolve_output_fpath
from metaproc.errors import CLIError
from metaproc.io import copyfile_atomic, resolve_existing_artifact
from metaproc.io.digests import file_sha256, verify_file_sha256
from metaproc.io.state_io import (
    mark_completed_at,
    mark_failed_at,
    read_attempt_history_at,
    read_result_at,
    read_status_at,
    validate_task_status_identity_at,
    write_result_at,
)
from metaproc.models.plan import ResolvedStep
from metaproc.models.runtime import (
    AttemptDisposition,
    ItemInputDigests,
    ResultRecord,
    SelectedInput,
    StatusRecord,
)
from metaproc.paths import ATTEMPTS_SUBDIR, attempt_state_dir, step_task_state_dir

log = logging.getLogger(__name__)


def _retained_paths(attempt: Path, outputs: dict[str, str]) -> dict[str, Path]:
    # Output names need not be safe path components and two files may share a basename.
    return {
        name: attempt / f"retained-{index}{Path(outputs[name]).suffix}"
        for index, name in enumerate(sorted(outputs))
    }


def _discard(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Could not remove superseded output %s: %s", path, exc)


def complete_validated_step(
    step: ResolvedStep,
    state_dir: Path,
    running: StatusRecord,
    variables: dict[str, str],
    artifact_dir: Path | None,
    *,
    step_hash: str,
    item_inputs: ItemInputDigests | None = None,
    selected_input: SelectedInput | None = None,
    anomalies: list[str] | None = None,
) -> None:
    """Stage files in the new attempt. Retire old copies only after publishing success."""
    outputs = resolve_output_paths(step.outputs, variables)
    digests: dict[str, str] = {}
    if step.fan_out is None and running.attempt_id and artifact_dir is not None:
        attempt = attempt_state_dir(state_dir, running.attempt_id)
        try:
            for name, path in _retained_paths(attempt, outputs).items():
                if not step.outputs[name].required_file:
                    continue
                logical = resolve_output_fpath(outputs[name], artifact_dir)
                source = resolve_existing_artifact(logical)
                if source.is_dir() and step.outputs[name].kind is None:
                    continue
                if not source.is_file():
                    raise OSError(f"expected a regular file at {source}")
                if source != logical:
                    path = path.with_name(path.name + source.suffix)
                copyfile_atomic(source, path)
                digests[name] = file_sha256(path)
        except OSError as exc:
            for staged in attempt.glob("retained-*"):
                _discard(staged)
            error = f"Cannot retain outputs for {step.step_id}: {exc}"
            mark_failed_at(state_dir, running_record=running, error=error)
            raise CLIError(error) from exc

    completed = mark_completed_at(state_dir, running_record=running, anomalies=anomalies)
    write_result_at(
        state_dir,
        ResultRecord(
            run_id=running.run_id,
            step_id=step.step_id,
            attempt_id=completed.attempt_id,
            state="completed",
            validated=True,
            outputs=outputs,
            output_sha256=digests or None,
            selected_input=selected_input,
            published_at=completed.completed_at or "",
            step_hash=step_hash,
            item_inputs=item_inputs,
        ),
    )
    if step.fan_out is None and completed.attempt_id:
        for old in (state_dir / ATTEMPTS_SUBDIR).glob("att-*/retained-*"):
            if old.parent.name != completed.attempt_id:
                _discard(old)


def select_output(run_dir: Path, run_id: str, producer: ResolvedStep, name: str) -> SelectedInput:
    """Verify the last success even when a newer attempt failed or was lost."""
    source = producer.step_id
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
            or not result.output_sha256
            or name not in result.output_sha256
            or name not in result.outputs
        ):
            raise ValueError("no compatible validated result for the last successful attempt")
        attempt = attempt_state_dir(state_dir, latest.attempt_id)
        path = resolve_existing_artifact(_retained_paths(attempt, result.outputs)[name])
        digest = verify_file_sha256(path, result.output_sha256[name], metadata_name="output_sha256")
        return SelectedInput(
            step_id=source,
            output_name=name,
            attempt_id=latest.attempt_id,
            sha256=digest,
            path=str(path.relative_to(run_dir)),
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise CLIError(f"Cannot select last_successful for {source}.{name}: {exc}") from exc
