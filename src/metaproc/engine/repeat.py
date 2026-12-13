"""Sequential passes over a scalar task, with the DAG waiting at the step boundary."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, StrictBool
from ruamel.yaml import YAMLError

from metaproc.engine.placeholders import resolve_templates
from metaproc.engine.validation import resolve_output_fpath
from metaproc.errors import CLIError
from metaproc.io import ArtifactPath, resolve_existing_artifact
from metaproc.io.state_io import (
    compute_item_dir,
    read_repeat_at,
    read_result_at,
    read_status_at,
    validate_result_attempt_identity_at,
    write_repeat_at,
)
from metaproc.models.plan import ResolvedStep
from metaproc.models.runtime import RepeatRecord, ResultRecord, StatusRecord
from metaproc.paths import step_task_state_dir


class _Decision(BaseModel):
    done: StrictBool


def decision_path(target: ResolvedStep, variables: dict[str, str]) -> Path | None:
    """Use the same logical path and base directory as ordinary output validation."""
    if target.repeat is None or target.repeat.until is None:
        return None
    template = target.outputs[target.repeat.until].path
    assert template is not None  # Checked by ProcessStep.
    return resolve_output_fpath(
        resolve_templates(template, variables),
        compute_item_dir(target.outputs, variables) or Path.cwd(),
    )


type DecisionStamp = tuple[int, int, int, int, int]


def decision_stamp(path: Path | None) -> DecisionStamp | None:
    """Notice replacement or an in-place rewrite, even if the boolean stays the same."""
    if path is None:
        return None
    try:
        stat = resolve_existing_artifact(path).stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CLIError(f"Cannot inspect repeat.until output {path}: {exc}") from exc
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _read_decision(path: Path) -> bool:
    with ArtifactPath(resolve_existing_artifact(path)).open_binary() as stream:
        return _Decision.model_validate_json(stream.read()).done


def repeat_decision(path: Path | None, before: DecisionStamp | None) -> bool | None:
    """Only a decision written during this attempt can advance the loop."""
    if path is None:
        return None
    if before is not None and decision_stamp(path) == before:
        raise CLIError(f"Attempt did not update repeat.until output {path}")
    try:
        return _read_decision(path)
    except (ValueError, OSError) as exc:
        raise CLIError(
            f"repeat.until output {path} requires a JSON object with a boolean 'done': {exc}"
        ) from exc


def decision_matches(path: Path | None, result: ResultRecord) -> bool:
    """A recovered result cannot authorize a missing or changed stop signal."""
    if path is None:
        return True
    try:
        return _read_decision(path) is result.repeat_done
    except ValueError, OSError:
        return False


def _now() -> datetime:
    return datetime.now(UTC)


def _checkpoint(state_dir: Path) -> RepeatRecord | None:
    try:
        return read_repeat_at(state_dir)
    except (ValueError, OSError, YAMLError) as exc:
        raise CLIError(f"Cannot read repeat checkpoint at {state_dir}: {exc}") from exc


def repeat_finished(
    state_dir: Path, status: StatusRecord | None, *, decision: Path | None = None
) -> bool:
    """An intermediate successful attempt cannot satisfy a downstream dependency."""
    if status is None or status.state != "completed" or not status.attempt_id:
        return False
    try:
        record = read_repeat_at(state_dir)
        result = read_result_at(state_dir)
    except ValueError, OSError, YAMLError:
        # Status views must still work. The executor reports an unreadable checkpoint.
        return False
    return bool(
        record
        and record.stop_reason
        and result
        and result.state == "completed"
        and result.validated
        and record.step_hash == result.step_hash
        and status.attempt_id == record.last_attempt_id == result.attempt_id
        and status.step_id == record.step_id == result.step_id
        and status.run_id == record.run_id == result.run_id
        and decision_matches(decision, result)
    )


def _success(state_dir: Path, record: RepeatRecord) -> ResultRecord | None:
    """A failed retry can leave its predecessor's result on disk."""
    status = read_status_at(state_dir)
    if status is None or status.state != "completed" or not status.attempt_id:
        return None
    result = read_result_at(state_dir)
    if (
        result is None
        or not result.validated
        or result.state != "completed"
        or result.attempt_id != status.attempt_id
        or result.step_hash != record.step_hash
        or result.run_id != record.run_id
        or result.step_id != record.step_id
    ):
        return None
    return result


async def run_repeated(
    target: ResolvedStep,
    *,
    run_dir: Path,
    run_id: str,
    step_hash: str,
    outputs_valid: Callable[[ResultRecord], bool],
    execute: Callable[[int], Awaitable[bool]],
    progress: Callable[[str], None],
) -> bool:
    """Admit one pass at a time. The ordinary scalar executor owns attempts and retries."""
    policy = target.repeat
    assert policy is not None
    state_dir = step_task_state_dir(run_dir, target.step_id)
    record = _checkpoint(state_dir)
    if record and (record.run_id, record.step_id) != (run_id, target.step_id):
        raise CLIError(f"Repeat checkpoint at {state_dir} belongs to a different task")
    if record is None or record.step_hash != step_hash or record.stop_reason:
        # Forced or invalidated steps and completed steps with missing outputs start afresh.
        record = RepeatRecord(
            run_id=run_id, step_id=target.step_id, step_hash=step_hash, started_at=_now()
        )
        write_repeat_at(state_dir, record)
        result = None
    else:
        # A crash can separate the result commit from the repeat checkpoint. Reconcile
        # that result exactly once before deciding whether another launch is needed.
        result = _success(state_dir, record)
        if result is not None:
            validate_result_attempt_identity_at(state_dir, result)
            if not outputs_valid(result):
                result = None

    while True:
        if result and result.attempt_id != record.last_attempt_id:
            record.completed += 1
            record.last_attempt_id = result.attempt_id
            if result.repeat_done:
                record.stop_reason = "until"
            elif policy.max_iterations is not None and record.completed >= policy.max_iterations:
                record.stop_reason = "max_iterations"

        elapsed = (_now() - record.started_at).total_seconds()
        if (
            not record.stop_reason
            and policy.max_duration_s is not None
            and elapsed >= policy.max_duration_s
        ):
            if not result:
                raise CLIError(
                    f"Step '{target.step_id}': repeat deadline elapsed without a current successful result"
                )
            record.stop_reason = "max_duration_s"

        if result:
            write_repeat_at(state_dir, record)
        if record.stop_reason:
            progress(
                f"  Step '{target.step_id}': stopped after {record.completed} iterations ({record.stop_reason})"
            )
            return True

        iteration = record.completed + 1
        progress(f"  Step '{target.step_id}': iteration {iteration}")
        if not await execute(iteration):
            return False
        result = _success(state_dir, record)
        if result is None or result.attempt_id == record.last_attempt_id:
            raise CLIError(f"Step '{target.step_id}': missing new validated repeat result")
