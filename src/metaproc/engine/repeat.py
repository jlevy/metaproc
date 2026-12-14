"""Sequential passes over a scalar task, with the DAG waiting at the step boundary."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, StrictBool
from ruamel.yaml import YAMLError

from metaproc.engine.placeholders import resolve_templates
from metaproc.engine.validation import resolve_output_fpath
from metaproc.errors import CLIError
from metaproc.io import ArtifactPath, copyfile_atomic, resolve_existing_artifact
from metaproc.io.state_io import (
    compute_item_dir,
    read_repeat_at,
    read_result_at,
    read_status_at,
    validate_result_attempt_identity_at,
    write_repeat_at,
)
from metaproc.models.authored import RepeatDeadline
from metaproc.models.plan import ResolvedStep
from metaproc.models.runtime import RepeatRecord, ResultRecord, StatusRecord
from metaproc.paths import step_task_state_dir


class _Decision(BaseModel):
    done: StrictBool


def _output_path(target: ResolvedStep, variables: dict[str, str], name: str) -> Path:
    """Use the same logical path and base directory as ordinary output validation."""
    template = target.outputs[name].path
    assert template is not None  # Checked by ProcessStep.
    return resolve_output_fpath(
        resolve_templates(template, variables),
        compute_item_dir(target.outputs, variables) or Path.cwd(),
    )


def decision_path(target: ResolvedStep, variables: dict[str, str]) -> Path | None:
    if target.repeat is None or target.repeat.until is None:
        return None
    return _output_path(target, variables, target.repeat.until)


def _deadline(source: str | RepeatDeadline | None, variables: dict[str, str]) -> datetime | None:
    if source is None:
        return None
    try:
        if isinstance(source, str):
            value = resolve_templates(source, variables)
        else:
            path = Path(resolve_templates(source.path, variables))
            with ArtifactPath(resolve_existing_artifact(path)).open_binary() as stream:
                value = json.load(stream)[source.extract]
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            raise ValueError("missing UTC offset")
        return instant.astimezone(UTC)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CLIError(
            f"repeat.deadline requires an ISO timestamp with a UTC offset: {exc}"
        ) from exc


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


def preservation_stamps(
    target: ResolvedStep, variables: dict[str, str]
) -> dict[str, tuple[Path, DecisionStamp | None]]:
    """Check each retry independently, including retries internal to an adapter."""
    if not target.repeat or not target.repeat.preserve_outputs:
        return {}
    paths = {key: _output_path(target, variables, key) for key in target.repeat.preserve_outputs}
    return {key: (path, decision_stamp(path)) for key, path in paths.items()}


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def preserved_digests(
    before: dict[str, tuple[Path, DecisionStamp | None]],
) -> dict[str, str] | None:
    digests = {}
    for name, (path, stamp) in before.items():
        if decision_stamp(path) == stamp:
            raise CLIError(f"Attempt did not update preserved output {name}: {path}")
        digests[name] = _digest(resolve_existing_artifact(path))
    return digests or None


def preserved_match(target: ResolvedStep, variables: dict[str, str], result: ResultRecord) -> bool:
    """A replacement file cannot stand in for the result of a prior attempt."""
    if not target.repeat or not target.repeat.preserve_outputs:
        return True
    names = target.repeat.preserve_outputs.keys()
    if names != (result.repeat_digests or {}).keys():
        return False
    paths = {
        name: resolve_existing_artifact(_output_path(target, variables, name)) for name in names
    }
    return digests_match(result, paths)


def digests_match(result: ResultRecord, paths: dict[str, Path]) -> bool:
    """Compare validated bytes at the caller's resolved, permitted paths."""
    try:
        return all(
            name in paths and _digest(paths[name]) == digest
            for name, digest in (result.repeat_digests or {}).items()
        )
    except OSError:
        return False


def _preserve(
    target: ResolvedStep, variables: dict[str, str], run_dir: Path, result: ResultRecord
) -> None:
    """Publish one atomic copy per attempt, leaving the live output usable on interruption."""
    assert target.repeat and result.attempt_id
    for name, directory in (target.repeat.preserve_outputs or {}).items():
        source = resolve_existing_artifact(_output_path(target, variables, name))
        folder = run_dir / directory
        dest = folder / f"{result.attempt_id}{source.suffix}"
        if not folder.resolve().is_relative_to(run_dir.resolve()) or dest.is_symlink():
            raise CLIError(f"Invalid repeat archive path: {dest}")
        expected = (result.repeat_digests or {})[name]
        if not dest.exists():
            copyfile_atomic(source, dest, make_parents=True)
        if _digest(dest) != expected:
            raise CLIError(f"Archived output differs from validated attempt: {dest}")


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


def resumable_repeat(state_dir: Path, run_id: str, step_id: str) -> RepeatRecord | None:
    """Only a checkpoint for an unfinished loop retains its clock and prior attempts."""
    try:
        record = read_repeat_at(state_dir)
    except (ValueError, OSError, YAMLError) as exc:
        raise CLIError(f"Cannot read repeat checkpoint at {state_dir}: {exc}") from exc
    if record and (record.run_id, record.step_id) != (run_id, step_id):
        raise CLIError(f"Repeat checkpoint at {state_dir} belongs to a different task")
    return record if record and not record.stop_reason else None


def terminal_result(
    state_dir: Path,
    status: StatusRecord | None,
) -> ResultRecord | None:
    """Identify a stopped loop even when its outputs now need replacing."""
    try:
        record = read_repeat_at(state_dir)
        if not record or not record.stop_reason:
            return None
        result = _success(state_dir, record, status)
    except ValueError, OSError, YAMLError:
        # Status views must still work. The executor reports an unreadable checkpoint.
        return None
    return result if result and result.attempt_id == record.last_attempt_id else None


def repeat_finished(
    state_dir: Path,
    status: StatusRecord | None,
    target: ResolvedStep,
    variables: dict[str, str] | None = None,
) -> bool:
    """Status and execution must agree on whether a stopped loop can be reused."""
    result = terminal_result(state_dir, status)
    return bool(
        result
        and decision_matches(decision_path(target, variables or {}), result)
        and preserved_match(target, variables or {}, result)
    )


def _success(
    state_dir: Path, record: RepeatRecord, status: StatusRecord | None
) -> ResultRecord | None:
    """A failed retry can leave its predecessor's result on disk."""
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
        or result.run_id != status.run_id
        or result.step_id != record.step_id
        or result.step_id != status.step_id
    ):
        return None
    return result


async def run_repeated(
    target: ResolvedStep,
    *,
    run_dir: Path,
    run_id: str,
    step_hash: str,
    variables: dict[str, str],
    after_each: Callable[[dict[str, str]], Awaitable[bool]] | None,
    outputs_valid: Callable[[ResultRecord], bool],
    execute: Callable[[int], Awaitable[bool]],
    progress: Callable[[str], None],
) -> bool:
    """Admit one pass at a time. The ordinary scalar executor owns attempts and retries."""
    policy = target.repeat
    assert policy is not None
    state_dir = step_task_state_dir(run_dir, target.step_id)
    record = resumable_repeat(state_dir, run_id, target.step_id)
    if record is None or record.step_hash != step_hash:
        # Forced or invalidated steps and completed steps with missing outputs start afresh.
        record = RepeatRecord(
            run_id=run_id,
            step_id=target.step_id,
            step_hash=step_hash,
            started_at=_now(),
            deadline=_deadline(policy.deadline, variables),
        )
        write_repeat_at(state_dir, record)
        result = None
    else:
        # A crash can separate the result commit from the repeat checkpoint. Reconcile
        # that result exactly once before deciding whether another launch is needed.
        result = _success(state_dir, record, read_status_at(state_dir))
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

        # The handler is replayable by attempt ID. A restart before the next launch
        # must refresh its decision, without charging for another successful pass.
        if result and after_each:
            assert result.attempt_id
            bindings = {
                **variables,
                "step.iteration": str(record.completed),
                "step.attempt_id": result.attempt_id,
            }
            if record.deadline:
                bindings["step.deadline"] = record.deadline.isoformat()
            if await after_each(bindings) and not record.stop_reason:
                record.stop_reason = "after_each"
            if not outputs_valid(result):
                raise CLIError("repeat.after_each invalidated a validated output or stop decision")

        now = _now()
        elapsed = (now - record.started_at).total_seconds()
        expired = record.deadline is not None and now >= record.deadline
        if not record.stop_reason and (
            expired or (policy.max_duration_s is not None and elapsed >= policy.max_duration_s)
        ):
            if not result:
                raise CLIError(
                    f"Step '{target.step_id}': repeat deadline elapsed without a current successful result"
                )
            record.stop_reason = "deadline" if expired else "max_duration_s"

        if result:
            write_repeat_at(state_dir, record)
        if record.stop_reason:
            progress(
                f"  Step '{target.step_id}': stopped after {record.completed} iterations ({record.stop_reason})"
            )
            return True

        if result and policy.preserve_outputs:
            _preserve(target, variables, run_dir, result)

        iteration = record.completed + 1
        progress(f"  Step '{target.step_id}': iteration {iteration}")
        if not await execute(iteration):
            return False
        result = _success(state_dir, record, read_status_at(state_dir))
        if result is None or result.attempt_id == record.last_attempt_id:
            raise CLIError(f"Step '{target.step_id}': missing new validated repeat result")
