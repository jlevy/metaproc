"""Sequential passes over a scalar task, with the DAG waiting at the step boundary."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat as stat_mod
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePath
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError, field_validator
from ruamel.yaml import YAMLError

from metaproc.adapters.registry import derive_variant
from metaproc.engine.placeholders import resolve_runtime_config, resolve_templates
from metaproc.engine.validation import resolve_output_fpath
from metaproc.errors import CLIError
from metaproc.ids import require_typed_id
from metaproc.io import atomic_output_file, logical_path
from metaproc.io.artifact_io import compressed_sibling
from metaproc.io.compression import CODECS, codec_for_path
from metaproc.io.state_io import (
    compute_item_dir,
    read_repeat_at,
    read_result_at,
    read_status_at,
    validate_result_attempt_identity_at,
    write_repeat_at,
)
from metaproc.models.authored import (
    RepeatDeadline,
    RepeatPolicy,
    validate_preserve_output_dirs,
)
from metaproc.models.plan import Plan, ResolvedStep
from metaproc.models.runtime import (
    OutputFailure,
    OutputFailureKind,
    RepeatRecord,
    ResultRecord,
    StatusRecord,
)
from metaproc.paths import step_task_state_dir

# Cap decoded JSON payloads for repeat.until decisions and repeat.deadline files
# so a compressed bomb or oversized agent artifact cannot exhaust orchestrator memory.
_MAX_DECISION_BYTES = 256 * 1024
_COPY_CHUNK_BYTES = 1024 * 1024


class _RepeatOutputError(CLIError):
    """Internal repeat-output error carrying the semantic ``OutputFailureKind``."""

    def __init__(self, message: str, *, kind: OutputFailureKind) -> None:
        super().__init__(message)
        self.kind = kind


def _iso_instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("expected an ISO timestamp with a UTC offset")
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("missing UTC offset")
    return instant.astimezone(UTC)


class _Decision(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(hide_input_in_errors=True)

    done: StrictBool
    latest_start: datetime | None = None

    @field_validator("latest_start", mode="before")
    @classmethod
    def _parse_cutoff(cls, value: object) -> datetime | None:
        # Datetime coercion would accept a duration such as 90 as Unix time.
        return None if value is None else _iso_instant(value)


def _format_decision_validation_error(exc: ValidationError) -> tuple[OutputFailureKind, str]:
    """Format Pydantic validation errors without leaking raw ``input_value`` slices."""
    errors = exc.errors(include_input=False, include_url=False)
    is_json_syntax = any(err.get("type") == "json_invalid" for err in errors)
    kind = OutputFailureKind.unreadable if is_json_syntax else OutputFailureKind.structural
    parts: list[str] = []
    for err in errors:
        loc = ".".join(str(segment) for segment in err.get("loc", ()))
        msg = str(err.get("msg", "validation error"))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return kind, "; ".join(parts) or "invalid decision payload"


def repeat_step_variables(
    target: ResolvedStep,
    variables: Mapping[str, str] | None = None,
    *,
    default_models: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return the step-scoped variable mapping for repeat outputs, archives, and reuse.

    Mirrors ``_execute_agent_step`` so ``{{run.variant}}``, ``{{run.artifact_namespace}}``,
    and ``{{run.execution_profile}}`` resolve identically during execution, preservation,
    status checks, and resume reuse.
    """
    step_vars = dict(variables or {})
    if target.mode != "agent":
        return step_vars
    runtime_config_raw = resolve_runtime_config(dict(target.adapter.config), step_vars)
    runtime_config: dict[str, object] = (
        runtime_config_raw if isinstance(runtime_config_raw, dict) else {}
    )
    derived_variant = derive_variant(
        target.adapter.type,
        runtime_config,
        default_models=default_models,
    )
    effective_execution_profile = (
        target.execution_profile
        or step_vars.get("EXECUTION_PROFILE")
        or step_vars.get("VARIANT")
        or derived_variant
    )
    effective_variant = (
        target.artifact_namespace
        or target.variant
        or step_vars.get("ARTIFACT_NAMESPACE")
        or step_vars.get("VARIANT")
        or derived_variant
    )
    step_vars["EXECUTION_PROFILE"] = effective_execution_profile
    step_vars["ARTIFACT_NAMESPACE"] = effective_variant
    step_vars["VARIANT"] = effective_variant
    return step_vars


def _resolve_repeat_artifact(path: Path) -> Path:
    """Resolve an existing plain or compressed artifact without skipping symlinks/special files."""
    if path.is_symlink() or path.exists():
        return path
    for codec in CODECS:
        sibling = compressed_sibling(path, codec)
        if sibling.is_symlink() or sibling.exists():
            return sibling
    return path


def _open_regular_file(path: Path) -> tuple[int, os.stat_result]:
    """Open *path* strictly as a regular file without following symlinks or blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EMLINK}:
            raise OSError(errno.ELOOP, f"expected a regular file, not a symlink: {path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if stat_mod.S_ISDIR(st.st_mode):
            raise OSError(errno.EISDIR, f"expected a regular file, not a directory: {path}")
        if not stat_mod.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"expected a regular file, not a special file: {path}")
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def _sha256_regular_file(path: Path) -> tuple[os.stat_result, str]:
    """Stat and hash *path* via a validated non-symlink regular-file descriptor."""
    fd, st = _open_regular_file(path)
    try:
        with os.fdopen(fd, "rb", closefd=False) as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return st, digest
    finally:
        os.close(fd)


def _read_bounded_artifact(path: Path, *, max_bytes: int = _MAX_DECISION_BYTES) -> bytes:
    """Read and optionally decompress a regular artifact with a strict decoded byte cap."""
    resolved = _resolve_repeat_artifact(path)
    fd, _st = _open_regular_file(resolved)
    with os.fdopen(fd, "rb") as raw:
        codec = codec_for_path(resolved)
        if codec is None:
            data = raw.read(max_bytes + 1)
        else:
            with codec.open_read_stream(raw, resolved) as decoded:
                data = decoded.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise _RepeatOutputError(
            f"Repeat JSON artifact {path} exceeds maximum decoded size of {max_bytes} bytes",
            kind=OutputFailureKind.unreadable,
        )
    return data


def _output_path(target: ResolvedStep, variables: dict[str, str], name: str) -> Path:
    """Use the same logical path and base directory as ordinary output validation."""
    template = target.outputs[name].path
    assert template is not None  # Checked by ProcessStep.
    return resolve_output_fpath(
        resolve_templates(template, variables),
        compute_item_dir(target.outputs, variables) or Path.cwd(),
    )


def decision_path(target: ResolvedStep, variables: dict[str, str]) -> Path | None:
    name = target.repeat.until if target.repeat else target.decision_output
    return _output_path(target, variables, name) if name else None


def _deadline(source: str | RepeatDeadline | None, variables: dict[str, str]) -> datetime | None:
    if source is None:
        return None
    try:
        if isinstance(source, str):
            value: object = resolve_templates(source, variables)
        else:
            path = Path(resolve_templates(source.path, variables))
            raw = _read_bounded_artifact(path)
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("deadline file must contain a JSON object")
            value = payload[source.extract]
        return _iso_instant(value)
    except (CLIError, OSError, ValueError, KeyError, TypeError) as exc:
        raise CLIError(
            f"repeat.deadline requires an ISO timestamp with a UTC offset: {exc}"
        ) from exc


# Stat identity plus content SHA-256: catches equal-length in-place rewrites on
# coarse-mtime filesystems while still treating an identical-bytes rewrite at a newer
# tick/inode as updated.
type DecisionStamp = tuple[int, int, int, int, int, str]


def decision_stamp(
    path: Path | None,
    *,
    label: str = "repeat output",
    allow_unreadable: bool = False,
) -> DecisionStamp | None:
    """Notice replacement or an in-place rewrite, even if the boolean stays the same."""
    if path is None:
        return None
    try:
        resolved = _resolve_repeat_artifact(path)
        st, digest = _sha256_regular_file(resolved)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if allow_unreadable:
            return None
        raise _RepeatOutputError(
            f"Cannot inspect {label} {path}: {exc}",
            kind=OutputFailureKind.unreadable,
        ) from exc
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, digest


def preservation_stamps(
    target: ResolvedStep,
    variables: dict[str, str],
    *,
    allow_unreadable: bool = False,
) -> dict[str, tuple[Path, DecisionStamp | None]]:
    """Check each retry independently, including retries internal to an adapter."""
    names = target.repeat.preserve_outputs if target.repeat else target.fresh_outputs
    paths = {key: _output_path(target, variables, key) for key in names or ()}
    return {
        key: (
            path,
            decision_stamp(
                path,
                label=f"preserved output '{key}'",
                allow_unreadable=allow_unreadable,
            ),
        )
        for key, path in paths.items()
    }


def preserved_digests(
    before: dict[str, tuple[Path, DecisionStamp | None]],
) -> dict[str, str] | None:
    digests = {}
    for name, (path, stamp) in before.items():
        after = decision_stamp(path, label=f"preserved output '{name}'")
        if after is None or after == stamp:
            raise CLIError(f"Attempt did not update preserved output {name}: {path}")
        digests[name] = after[5]
    return digests or None


def validate_repeat_outputs(
    target: ResolvedStep,
    variables: dict[str, str],
    *,
    before_decision: DecisionStamp | None,
    before_outputs: dict[str, tuple[Path, DecisionStamp | None]],
    skip_outputs: set[str] | frozenset[str] | None = None,
) -> list[OutputFailure]:
    """Validate repeat freshness and ``until`` decision shape as retryable output failures.

    Called inside ``_execute_agent_step``'s output-validation loop so an agent that
    forgets to rewrite a preserved output or writes malformed ``until`` JSON receives
    structured retry feedback instead of bypassing content retries.
    """
    failures: list[OutputFailure] = []
    skipped = skip_outputs or frozenset()
    decision_name = target.repeat.until if target.repeat else target.decision_output

    for name, (path, stamp) in before_outputs.items():
        # ``repeat_decision`` owns both freshness and shape checks for ``decision_name``
        # so an untouched decision file is hashed once and emits one accurate failure.
        if name == decision_name or name in skipped:
            continue
        try:
            after = decision_stamp(path, label=f"preserved output '{name}'")
        except _RepeatOutputError as exc:
            failures.append(
                OutputFailure(
                    output=name,
                    path=str(path),
                    kind=exc.kind,
                    invariant="repeat.fresh_output",
                    message=str(exc),
                )
            )
            continue
        except CLIError as exc:
            failures.append(
                OutputFailure(
                    output=name,
                    path=str(path),
                    kind=OutputFailureKind.unreadable,
                    invariant="repeat.fresh_output",
                    message=str(exc),
                )
            )
            continue
        if after is None:
            failures.append(
                OutputFailure(
                    output=name,
                    path=str(path),
                    kind=OutputFailureKind.missing,
                    invariant="repeat.fresh_output",
                    message=f"Missing preserved output {name}: {path}",
                )
            )
        elif after == stamp:
            failures.append(
                OutputFailure(
                    output=name,
                    path=str(path),
                    kind=OutputFailureKind.semantic,
                    invariant="repeat.fresh_output",
                    message=f"Attempt did not update preserved output {name}: {path}",
                )
            )

    decision_file = _output_path(target, variables, decision_name) if decision_name else None
    if decision_name is not None and decision_file is not None and decision_name not in skipped:
        try:
            repeat_decision(decision_file, before_decision)
        except _RepeatOutputError as exc:
            failures.append(
                OutputFailure(
                    output=decision_name,
                    path=str(decision_file),
                    kind=exc.kind,
                    invariant="repeat.until",
                    message=str(exc),
                )
            )
        except CLIError as exc:
            failures.append(
                OutputFailure(
                    output=decision_name,
                    path=str(decision_file),
                    kind=OutputFailureKind.unreadable,
                    invariant="repeat.until",
                    message=str(exc),
                )
            )
    return failures


def format_repeat_summary(policy: RepeatPolicy) -> str:
    """Compact human summary of a step's repeat bounds for dry-run and status views."""
    parts: list[str] = []
    if policy.max_iterations is not None:
        parts.append(f"max {policy.max_iterations}x")
    if policy.max_duration_s is not None:
        parts.append(f"max {policy.max_duration_s}s")
    if policy.deadline is not None:
        parts.append("deadline")
    if policy.until is not None:
        parts.append(f"until {policy.until}")
    return ", ".join(parts) or "bounded"


def preserved_match(target: ResolvedStep, variables: dict[str, str], result: ResultRecord) -> bool:
    """A replacement file cannot stand in for the result of a prior attempt."""
    expected = target.repeat.preserve_outputs if target.repeat else target.fresh_outputs
    if not expected:
        return True
    names = set(expected)
    if names != (result.repeat_digests or {}).keys():
        return False
    paths = {
        name: _resolve_repeat_artifact(_output_path(target, variables, name)) for name in names
    }
    return digests_match(result, paths)


def digests_match(result: ResultRecord, paths: dict[str, Path]) -> bool:
    """Compare validated bytes at the caller's resolved, permitted paths."""
    try:
        return all(
            name in paths and _sha256_regular_file(paths[name])[1] == digest
            for name, digest in (result.repeat_digests or {}).items()
        )
    except OSError:
        return False


def _archive_suffix(source: Path) -> str:
    """Preserve compound suffixes on compressed artifacts (e.g. ``.json.gz``)."""
    logical = logical_path(source)
    if logical != source:
        return f"{logical.suffix}{source.suffix}"
    return source.suffix


def _validated_preserve_dirs(policy: RepeatPolicy, variables: Mapping[str, str]) -> dict[str, str]:
    """Expand and enforce post-expansion invariants on ``preserve_outputs`` directories."""
    if not policy.preserve_outputs:
        return {}
    expanded = {
        name: resolve_templates(raw_dir, variables)
        for name, raw_dir in policy.preserve_outputs.items()
    }
    try:
        return validate_preserve_output_dirs(expanded, allow_templates=False)
    except ValueError as exc:
        raise CLIError(f"Invalid repeat.preserve_outputs: {exc}") from exc


def _ensure_contained_archive_dir(run_dir: Path, rendered_dir: str) -> tuple[Path, Path]:
    """Walk and create *rendered_dir* beneath *run_dir*, refusing any symlink component."""
    run_dir_resolved = run_dir.resolve()
    current = run_dir
    for part in PurePath(rendered_dir).parts:
        current = current / part
        if current.is_symlink():
            raise CLIError(f"Invalid repeat archive path (symlink component): {current}")
        if current.exists():
            if not current.is_dir():
                raise CLIError(f"Invalid repeat archive path (not a directory): {current}")
        else:
            current.mkdir()
            if current.is_symlink():
                raise CLIError(f"Invalid repeat archive path (symlink component): {current}")
    folder_resolved = current.resolve()
    if folder_resolved == run_dir_resolved or not folder_resolved.is_relative_to(run_dir_resolved):
        raise CLIError(f"Invalid repeat archive path: {current}")
    return current, folder_resolved


def _preserve(
    target: ResolvedStep, variables: dict[str, str], run_dir: Path, result: ResultRecord
) -> None:
    """Publish one atomic copy per attempt, leaving the live output usable on interruption."""
    assert target.repeat and result.attempt_id
    archive_dirs = _validated_preserve_dirs(target.repeat, variables)
    for name, rendered_dir in archive_dirs.items():
        source = _resolve_repeat_artifact(_output_path(target, variables, name))
        try:
            producer = require_typed_id(
                (result.repeat_producers or {}).get(name, result.attempt_id),
                "att",
            )
        except ValueError as exc:
            raise CLIError(f"Invalid repeat archive producer ID for {name!r}: {exc}") from exc

        folder, folder_resolved = _ensure_contained_archive_dir(run_dir, rendered_dir)
        dest = folder / f"{producer}{_archive_suffix(source)}"
        if dest.parent != folder or dest.is_symlink():
            raise CLIError(f"Invalid repeat archive path: {dest}")
        dest_resolved = dest.resolve()
        if dest_resolved.parent != folder_resolved or not dest_resolved.is_relative_to(
            folder_resolved
        ):
            raise CLIError(f"Invalid repeat archive path: {dest}")

        expected = (result.repeat_digests or {})[name]
        if dest.exists() or dest.is_symlink():
            try:
                _st, existing_digest = _sha256_regular_file(dest)
            except OSError as exc:
                raise CLIError(f"Invalid repeat archive path {dest}: {exc}") from exc
            if existing_digest != expected:
                raise CLIError(f"Archived output differs from validated attempt: {dest}")
            continue

        try:
            source_fd, _source_st = _open_regular_file(source)
        except OSError as exc:
            raise CLIError(f"Cannot archive preserved output {name} ({source}): {exc}") from exc
        try:
            with os.fdopen(source_fd, "rb", closefd=False) as src_stream:
                with atomic_output_file(dest, make_parents=False) as staged:
                    digest = hashlib.sha256()
                    try:
                        with staged.open("wb") as dst_stream:
                            while chunk := src_stream.read(_COPY_CHUNK_BYTES):
                                digest.update(chunk)
                                dst_stream.write(chunk)
                        if digest.hexdigest() != expected:
                            raise CLIError(
                                f"Archived output differs from validated attempt: {dest}"
                            )
                        if folder.is_symlink() or dest.is_symlink():
                            raise CLIError(f"Invalid repeat archive path: {dest}")
                    except BaseException:
                        staged.unlink(missing_ok=True)
                        raise
        finally:
            os.close(source_fd)


def _read_decision(path: Path) -> _Decision:
    return _Decision.model_validate_json(_read_bounded_artifact(path))


def repeat_decision(path: Path | None, before: DecisionStamp | None) -> _Decision | None:
    """Only a decision written during this attempt can advance the loop."""
    if path is None:
        return None
    after = decision_stamp(path, label="repeat.until output")
    if after is None:
        raise _RepeatOutputError(
            f"Missing repeat.until output {path}",
            kind=OutputFailureKind.missing,
        )
    if before is not None and after == before:
        raise _RepeatOutputError(
            f"Attempt did not update repeat.until output {path}",
            kind=OutputFailureKind.semantic,
        )
    try:
        return _read_decision(path)
    except ValidationError as exc:
        kind, detail = _format_decision_validation_error(exc)
        raise _RepeatOutputError(
            f"repeat.until output {path} requires a JSON object with a boolean 'done': {detail}",
            kind=kind,
        ) from exc
    except _RepeatOutputError:
        raise
    except (ValueError, OSError) as exc:
        raise _RepeatOutputError(
            f"repeat.until output {path} requires a JSON object with a boolean 'done': {exc}",
            kind=OutputFailureKind.unreadable,
        ) from exc


def decision_matches(path: Path | None, result: ResultRecord) -> bool:
    """A recovered result cannot authorize a missing or changed stop signal."""
    if path is None:
        return True
    try:
        signal = _read_decision(path)
        return (
            signal.done is result.repeat_done and signal.latest_start == result.repeat_latest_start
        )
    except CLIError, ValueError, OSError:
        return False


def bind_composite_pass(
    target: ResolvedStep,
    variables: dict[str, str],
    run_dir: Path,
    plan: Plan,
    child_vars: dict[str, str],
) -> None:
    """Give a pass stable child fingerprints and guard the outputs at their writers."""
    policy = target.repeat
    assert policy is not None
    record = read_repeat_at(step_task_state_dir(run_dir, target.step_id))
    assert record is not None

    def prompt_path(path: str) -> str:
        # Match prepare_step's base directory for literal paths as well as deps.
        if Path(path).is_absolute() or "{{" in path:
            return path
        return str((Path(plan.process).parent / path).resolve())

    for step in plan.steps:
        if step.repeat or step.fan_out or step.mode not in {"code", "agent"}:
            raise CLIError(
                "A repeated composite requires scalar code or agent children without repeat"
            )
        step.pass_key = f"{record.started_at.isoformat()}/{variables['step.iteration']}"
        step.prompt_paths = [prompt_path(path) for path in step.prompt_paths]
        step.produced_refs = [prompt_path(path) for path in step.produced_refs]
    protected = set(policy.preserve_outputs or {})
    if policy.until:
        protected.add(policy.until)
    for name in sorted(protected):
        path = _output_path(target, variables, name).resolve()
        writers = [
            (child, key)
            for child in plan.steps
            for key, port in child.outputs.items()
            if port.path
            and port.kind == "file"
            and not port.optional
            and port.condition is None
            and _output_path(child, repeat_step_variables(child, child_vars), key).resolve() == path
        ]
        if len(writers) != 1:
            raise CLIError(
                f"Repeated composite output '{name}' requires one unconditional child writer"
            )
        writer, key = writers[0]
        writer.fresh_outputs = [*(writer.fresh_outputs or []), key]
        if name == policy.until:
            writer.decision_output = key


def composite_evidence(
    target: ResolvedStep,
    variables: dict[str, str],
    plan: Plan,
    child_dir: Path,
    child_vars: dict[str, str],
) -> tuple[dict[str, str] | None, dict[str, str] | None]:
    """Only publish bytes still bound to the child attempt that produced them."""
    assert target.repeat is not None
    by_path: dict[Path, tuple[str, str]] = {}
    for child in plan.steps:
        if not child.fresh_outputs:
            continue
        effective_child_vars = repeat_step_variables(child, child_vars)
        state = step_task_state_dir(child_dir, child.step_id)
        status, result = read_status_at(state), read_result_at(state)
        if (
            status is None
            or status.state != "completed"
            or result is None
            or not result.validated
            or result.state != "completed"
            or not result.attempt_id
            or status.attempt_id != result.attempt_id
            or not outputs_match(child, effective_child_vars, result)
        ):
            raise CLIError(f"Child '{child.step_id}' has no current validated repeat output")
        validate_result_attempt_identity_at(state, result)
        for name, digest in (result.repeat_digests or {}).items():
            by_path[_output_path(child, effective_child_vars, name).resolve()] = (
                result.attempt_id,
                digest,
            )
    sources, digests = {}, {}
    for name in target.repeat.preserve_outputs or {}:
        sources[name], digests[name] = by_path[_output_path(target, variables, name).resolve()]
    return sources or None, digests or None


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
    variables: Mapping[str, str] | None = None,
    *,
    default_models: Mapping[str, str] | None = None,
) -> bool:
    """Status and execution must agree on whether a stopped loop can be reused."""
    result = terminal_result(state_dir, status)
    if result is None:
        return False
    step_vars = repeat_step_variables(target, variables, default_models=default_models)
    return outputs_match(target, step_vars, result)


def outputs_match(target: ResolvedStep, variables: dict[str, str], result: ResultRecord) -> bool:
    return decision_matches(decision_path(target, variables), result) and preserved_match(
        target, variables, result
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
    outputs_valid: Callable[[ResultRecord, int], bool],
    execute: Callable[[int, bool], Awaitable[bool]],
    progress: Callable[[str], None],
    before_iteration: Callable[[int, bool], None] | None = None,
) -> bool:
    """Admit one pass at a time. The ordinary scalar executor owns attempts and retries."""
    policy = target.repeat
    assert policy is not None
    step_vars = repeat_step_variables(target, variables)
    # Enforce post-expansion archive invariants before admitting Pass 1 so collisions,
    # "."/empty paths, "..", or .state/.logs targets fail before spending tokens.
    _ = _validated_preserve_dirs(policy, step_vars)
    state_dir = step_task_state_dir(run_dir, target.step_id)
    record = resumable_repeat(state_dir, run_id, target.step_id)
    resuming = record is not None and record.step_hash == step_hash
    admitted_this_run = False
    if record is None or not resuming:
        # Forced or invalidated steps and completed steps with missing outputs start afresh.
        # Validate the deadline first so invalid deadlines report clearly, then enforce
        # pre-dispatch admission BEFORE writing repeat.yaml so a refused pass never starts
        # the duration clock.
        resolved_deadline = _deadline(policy.deadline, step_vars)
        if before_iteration is not None:
            before_iteration(0, False)
        record = RepeatRecord(
            run_id=run_id,
            step_id=target.step_id,
            step_hash=step_hash,
            started_at=_now(),
            deadline=resolved_deadline,
        )
        write_repeat_at(state_dir, record)
        result = None
    else:
        # A crash can separate the result commit from the repeat checkpoint. Reconcile
        # that result exactly once before deciding whether another launch is needed.
        status = read_status_at(state_dir)
        result = _success(state_dir, record, status)
        counted = status is not None and status.attempt_id == record.last_attempt_id
        if result is not None:
            validate_result_attempt_identity_at(state_dir, result)
            iteration = record.completed if counted else record.completed + 1
            if not outputs_valid(result, iteration):
                result = None
        # The checkpoint can precede the archive copy. Until a later attempt
        # starts, we still owe that pass both preservation and its cutoff check.
        if record.completed and result is None and (status is None or counted):
            raise CLIError(
                f"Cannot recover counted iteration {record.completed} of step '{target.step_id}'. "
                "Restore its validated result and outputs before resuming."
            )

    while True:
        if result and result.attempt_id != record.last_attempt_id:
            record.completed += 1
            record.last_attempt_id = result.attempt_id
            if result.repeat_done:
                record.stop_reason = "until"
            elif policy.max_iterations is not None and record.completed >= policy.max_iterations:
                record.stop_reason = "max_iterations"

        finish_only = False
        now = _now()
        elapsed = (now - record.started_at).total_seconds()
        expired = record.deadline is not None and now >= record.deadline
        if not record.stop_reason and (
            expired or (policy.max_duration_s is not None and elapsed >= policy.max_duration_s)
        ):
            if result:
                record.stop_reason = "deadline" if expired else "max_duration_s"
            elif resuming and target.mode == "composite":
                # An admitted pass may still owe a dependent code step. The
                # scheduler forbids a new root or agent launch during this repair.
                finish_only = True
            else:
                raise CLIError(
                    f"Step '{target.step_id}': repeat deadline elapsed without a current successful result"
                )

        if result:
            if (
                not record.stop_reason
                and result.repeat_latest_start
                and now > result.repeat_latest_start
            ):
                record.stop_reason = "latest_start"
            write_repeat_at(state_dir, record)
        if record.stop_reason:
            progress(
                f"  Step '{target.step_id}': stopped after {record.completed} iterations ({record.stop_reason})"
            )
            return True

        if not finish_only and before_iteration is not None:
            before_iteration(record.completed, admitted_this_run)

        if result and policy.preserve_outputs:
            _preserve(target, step_vars, run_dir, result)

        iteration = record.completed + 1
        admitted_this_run = True
        progress(f"  Step '{target.step_id}': iteration {iteration}")
        if not await execute(iteration, finish_only):
            return False
        result = _success(state_dir, record, read_status_at(state_dir))
        if result is None or result.attempt_id == record.last_attempt_id:
            raise CLIError(f"Step '{target.step_id}': missing new validated repeat result")
