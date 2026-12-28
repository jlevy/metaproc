"""Atomic I/O for .state/ runtime records.

Provides read/write functions for status, latest-launch, durable attempt-history, and
result records. All writes are atomic (write to temp, then rename).
"""

from __future__ import annotations

import errno
import logging
import os
import stat as stat_mod
from collections.abc import Sequence
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path

from frontmatter_format import from_yaml_string, read_yaml_file
from ruamel.yaml import YAMLError
from strif import atomic_write_text

from metaproc.engine.placeholders import resolve_templates
from metaproc.errors import AttemptTerminalConflictError
from metaproc.ids import new_timestamped_typed_id, require_typed_id
from metaproc.io.yaml_dump import new_dump_yaml
from metaproc.models.authored import IOSpec
from metaproc.models.plan import RunPlanSnapshot
from metaproc.models.runtime import (
    INPUT_BINDINGS_ENVELOPE,
    AttemptDisposition,
    AttemptRecord,
    CollectedInputsRecord,
    InputBindingsRecord,
    ManualAckRecord,
    OutputFailure,
    RepeatRecord,
    ResultRecord,
    StatusRecord,
    TaskAttemptAnomaliesRecord,
    TaskAttemptRecord,
)
from metaproc.paths import (
    ATTEMPT_ANOMALIES_FILE,
    ATTEMPT_FILE,
    ATTEMPTS_SUBDIR,
    COLLECTED_INPUTS_FILE,
    INPUT_BINDINGS_FILE,
    MANUAL_ACK_FILE,
    POOL_STATUS_FILE,
    REPEAT_FILE,
    RESULT_FILE,
    RUN_PLAN_FILE,
    STATE_DIR,
    STATUS_FILE,
    TASKS_SUBDIR,
    attempt_state_dir,
)
from metaproc.paths import step_state_dir as _step_state_dir
from metaproc.runpool.status import RunPoolStatus, is_pool_alive, read_status

log = logging.getLogger(__name__)

_SELECTED_DESCENDANT_PARTIAL = "selected descendant completed; whole mapped output not evaluated"


def _write_record_at(state_dir: Path, filename: str, data: dict[str, object]) -> Path:
    """Write a YAML record atomically to ``state_dir/filename``.

    *state_dir* is the directory the state file lives in directly — there
    is no inner ``.state/`` subdir.
    """
    target = state_dir / filename
    # Empty mappings can be required record fields (item, inputs). Retain them while
    # preserving null omission and the same round-trip emitter as to_yaml_string.
    stream = StringIO()
    new_dump_yaml(typ="rt", suppress_vals=lambda value: value is None).dump(data, stream)
    atomic_write_text(target, stream.getvalue(), make_parents=True)
    return target


# ── New direct (state_dir-based) write/read API ─────────────────


def write_status_at(state_dir: Path, record: StatusRecord) -> Path:
    # ``mode="json"`` because the destination is a YAML document, not Python.
    # ``OutputFailure.kind`` is a StrEnum, and a Python-mode dump hands the
    # enum member itself to the YAML writer, which cannot represent it — the
    # first output failure carrying a structured record would raise instead of
    # being recorded. Every other field serializes identically either way.
    return _write_record_at(state_dir, STATUS_FILE, record.model_dump(mode="json"))


def write_attempt_at(state_dir: Path, record: AttemptRecord) -> Path:
    return _write_record_at(state_dir, ATTEMPT_FILE, record.model_dump(exclude_none=True))


def write_repeat_at(state_dir: Path, record: RepeatRecord) -> Path:
    return _write_record_at(state_dir, REPEAT_FILE, record.model_dump(mode="json", by_alias=True))


_MAX_REPEAT_RECORD_BYTES = 256 * 1024


def _verify_no_symlink_components(path: Path, root: Path) -> None:
    """Refuse symlinks on any path component from *root* through *path*."""
    root_resolved = root.resolve()
    try:
        rel = path.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"state path {path} is outside run tree {root}") from exc
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"refusing symlink in runtime state path: {current}")
    if not path.resolve().is_relative_to(root_resolved):
        raise ValueError(f"runtime state path {path} escapes run tree {root_resolved}")


def read_repeat_at(
    state_dir: Path,
    *,
    root: Path | None = None,
    max_bytes: int = _MAX_REPEAT_RECORD_BYTES,
) -> RepeatRecord | None:
    path = state_dir / REPEAT_FILE
    if root is not None and (path.exists() or path.is_symlink()):
        _verify_no_symlink_components(path, root)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.EMLINK}:
            raise ValueError(f"refusing symlink for repeat checkpoint: {path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            raise ValueError(f"repeat checkpoint must be a regular file: {path}")
        if st.st_size > max_bytes:
            raise ValueError(f"repeat checkpoint exceeds {max_bytes} bytes: {path}")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(max_bytes + 1)
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
        raise ValueError(f"repeat checkpoint exceeds {max_bytes} bytes: {path}")
    return RepeatRecord.model_validate(from_yaml_string(raw.decode("utf-8")))


def write_result_at(state_dir: Path, record: ResultRecord) -> Path:
    validate_result_attempt_identity_at(state_dir, record)
    return _write_record_at(state_dir, RESULT_FILE, record.model_dump(exclude_none=True))


def write_manual_ack_at(state_dir: Path, record: ManualAckRecord) -> Path:
    return _write_record_at(state_dir, MANUAL_ACK_FILE, record.model_dump())


def write_collected_inputs_at(state_dir: Path, record: CollectedInputsRecord) -> Path:
    return _write_record_at(
        state_dir, COLLECTED_INPUTS_FILE, record.model_dump(mode="json", by_alias=True)
    )


def write_run_plan(run_dir: Path, record: RunPlanSnapshot) -> Path:
    """Publish the exact non-sensitive plan projection for one process scope."""
    return _write_record_at(
        run_dir / STATE_DIR,
        RUN_PLAN_FILE,
        {"run_plan": record.model_dump(mode="json", by_alias=True)},
    )


def read_status_at(state_dir: Path) -> StatusRecord | None:
    """Read ``state_dir/status.yaml`` directly. Returns None if absent."""
    status_path = state_dir / STATUS_FILE
    if not status_path.exists():
        return None
    raw: object = read_yaml_file(status_path)
    return StatusRecord.model_validate(raw)


def read_run_plan(run_dir: Path) -> RunPlanSnapshot | None:
    """Read one scope's resolved plan snapshot when the run recorded it."""
    path = run_dir / STATE_DIR / RUN_PLAN_FILE
    if not path.exists():
        return None
    raw: object = read_yaml_file(path)
    if not isinstance(raw, dict) or "run_plan" not in raw:
        raise ValueError(f"{path}: expected a run_plan envelope")
    return RunPlanSnapshot.model_validate(raw["run_plan"])


def write_input_bindings(scope_dir: Path, record: InputBindingsRecord) -> Path:
    """Publish the inputs one process scope binds (``input-bindings.yaml``)."""
    return _write_record_at(
        scope_dir / STATE_DIR,
        INPUT_BINDINGS_FILE,
        {INPUT_BINDINGS_ENVELOPE: record.model_dump(mode="json", by_alias=True)},
    )


def read_input_bindings(scope_dir: Path) -> InputBindingsRecord | None:
    """Read one scope's input bindings, or ``None`` when the scope binds nothing.

    Raises ``ValueError`` (a pydantic validation error is one) for a record that is
    present but does not read as an ``input_bindings`` envelope, and the YAML parser's
    error for one that does not parse; the caller decides what a corrupt record means.
    """
    path = scope_dir / STATE_DIR / INPUT_BINDINGS_FILE
    if not path.exists():
        return None
    raw: object = read_yaml_file(path)
    if not isinstance(raw, dict) or INPUT_BINDINGS_ENVELOPE not in raw:
        raise ValueError(f"{path}: expected an {INPUT_BINDINGS_ENVELOPE} envelope")
    return InputBindingsRecord.model_validate(raw[INPUT_BINDINGS_ENVELOPE])


def read_attempt_at(state_dir: Path) -> AttemptRecord | None:
    attempt_path = state_dir / ATTEMPT_FILE
    if not attempt_path.exists():
        return None
    raw: object = read_yaml_file(attempt_path)
    return AttemptRecord.model_validate(raw)


def read_task_attempt_at(state_dir: Path, attempt_id: str) -> TaskAttemptRecord | None:
    """Read one durable attempt record, or return ``None`` when it is absent."""
    require_typed_id(attempt_id, "att")
    attempt_path = attempt_state_dir(state_dir, attempt_id) / ATTEMPT_FILE
    if not attempt_path.exists():
        return None
    raw: object = read_yaml_file(attempt_path)
    inline_anomalies: list[str] | None = None
    if isinstance(raw, dict) and "anomalies" in raw:
        # A short-lived pre-release revision wrote this additive field under the
        # unchanged strict 0.1 token. Stop emitting that incompatible shape, but migrate
        # it on read so runs produced by that revision remain usable after upgrade.
        raw = dict(raw)
        inline_value: object = raw.pop("anomalies")
        if not isinstance(inline_value, list) or not all(
            isinstance(value, str) for value in inline_value
        ):
            raise ValueError(f"{attempt_path}: anomalies must be a list of strings")
        inline_anomalies = list(inline_value)
    record = TaskAttemptRecord.model_validate(raw)
    require_typed_id(record.attempt_id, "att")
    if record.attempt_id != attempt_id:
        raise ValueError(
            f"attempt directory {attempt_id!r} contains record for {record.attempt_id!r}"
        )
    if inline_anomalies:
        if record.disposition is not AttemptDisposition.succeeded:
            raise ValueError(
                f"attempt {attempt_id!r} is {record.disposition} but carries accepted anomalies"
            )
        record = record.with_anomalies(inline_anomalies)

    anomalies_path = attempt_path.with_name(ATTEMPT_ANOMALIES_FILE)
    if anomalies_path.exists() and record.disposition is not None:
        raw_anomalies: object = read_yaml_file(anomalies_path)
        anomaly_record = TaskAttemptAnomaliesRecord.model_validate(raw_anomalies)
        require_typed_id(anomaly_record.attempt_id, "att")
        if anomaly_record.attempt_id != attempt_id:
            raise ValueError(
                f"attempt directory {attempt_id!r} contains anomaly record for "
                f"{anomaly_record.attempt_id!r}"
            )
        if record.disposition is not AttemptDisposition.succeeded:
            raise ValueError(
                f"attempt {attempt_id!r} is {record.disposition} but carries accepted anomalies"
            )
        if inline_anomalies is not None and inline_anomalies != anomaly_record.anomalies:
            raise ValueError(
                f"attempt {attempt_id!r} carries conflicting inline and sidecar anomalies"
            )
        record = record.with_anomalies(anomaly_record.anomalies)
    return record


def read_attempt_history_at(state_dir: Path) -> tuple[TaskAttemptRecord, ...]:
    """Read every retained attempt for a task in deterministic launch order."""
    attempts_dir = state_dir / ATTEMPTS_SUBDIR
    if not attempts_dir.is_dir():
        return ()
    records: list[TaskAttemptRecord] = []
    for child in attempts_dir.iterdir():
        if not child.is_dir():
            continue
        record = read_task_attempt_at(state_dir, child.name)
        if record is None:
            raise ValueError(f"{child}: missing {ATTEMPT_FILE}")
        records.append(record)
    ordered = sorted(records, key=lambda record: (record.attempt_number, record.attempt_id))
    for previous, current in zip(ordered, ordered[1:], strict=False):
        if previous.attempt_number == current.attempt_number:
            raise ValueError(
                f"{state_dir}: duplicate attempt_number {current.attempt_number} in "
                f"{previous.attempt_id!r} and {current.attempt_id!r}"
            )
    return tuple(ordered)


def validate_result_attempt_identity_at(
    state_dir: Path,
    result: ResultRecord,
) -> TaskAttemptRecord | None:
    """Require a result to name the latest successful durable attempt, when present."""
    history = read_attempt_history_at(state_dir)
    if not history:
        if result.attempt_id is not None:
            raise ValueError(f"{state_dir}: result names missing attempt {result.attempt_id!r}")
        return None

    latest = history[-1]
    if result.attempt_id != latest.attempt_id:
        raise ValueError(f"{state_dir}: result does not name latest attempt {latest.attempt_id!r}")
    mismatches = [
        f"{field_name} ({result_value!r} against {attempt_value!r})"
        for field_name, result_value, attempt_value in (
            ("run_id", result.run_id, latest.run_id),
            ("step_id", result.step_id, latest.step_id),
        )
        if result_value != attempt_value
    ]
    if mismatches:
        raise ValueError(
            f"{state_dir}: result does not match latest attempt fields {', '.join(mismatches)}"
        )
    if latest.disposition is not AttemptDisposition.succeeded:
        raise ValueError(
            f"{state_dir}: result points to {latest.disposition or 'live'} attempt "
            f"{latest.attempt_id!r}"
        )
    return latest


def _write_task_attempt_at(state_dir: Path, record: TaskAttemptRecord) -> Path:
    return _write_record_at(
        attempt_state_dir(state_dir, record.attempt_id),
        ATTEMPT_FILE,
        record.model_dump(mode="json", by_alias=True, exclude_none=True),
    )


def _write_task_attempt_anomalies_at(
    state_dir: Path,
    *,
    attempt_id: str,
    anomalies: list[str],
) -> Path:
    return _write_record_at(
        attempt_state_dir(state_dir, attempt_id),
        ATTEMPT_ANOMALIES_FILE,
        TaskAttemptAnomaliesRecord(
            attempt_id=attempt_id,
            anomalies=anomalies,
        ).model_dump(mode="json", by_alias=True),
    )


def _clear_task_attempt_anomalies_at(state_dir: Path, attempt_id: str) -> None:
    """Remove a staged sidecar before finalizing an attempt without anomalies."""
    attempt_state_dir(state_dir, attempt_id).joinpath(ATTEMPT_ANOMALIES_FILE).unlink(
        missing_ok=True
    )


def start_attempt_at(
    state_dir: Path,
    *,
    run_id: str,
    step_id: str,
    item: dict[str, str],
    attempt_number: int | None = None,
    item_key: str | None = None,
    scope_path: tuple[str, ...] = (),
    generation: int = 1,
    fence_epoch: int = 0,
) -> TaskAttemptRecord:
    """Persist an attempt before launch and return its immutable identity."""
    history = read_attempt_history_at(state_dir)
    requested_scope = list(scope_path)
    for existing in history:
        mismatches = [
            field_name
            for field_name, existing_value, requested_value in (
                ("run_id", existing.run_id, run_id),
                ("step_id", existing.step_id, step_id),
                ("item_key", existing.item_key, item_key),
                ("scope_path", existing.scope_path, requested_scope),
            )
            if existing_value != requested_value
        ]
        if mismatches:
            raise ValueError(
                f"{state_dir}: attempt {existing.attempt_id!r} does not match "
                f"requested task fields {', '.join(mismatches)}"
            )
        if existing.disposition is None:
            raise ValueError(
                f"{state_dir}: attempt {existing.attempt_id!r} is still live; "
                "reconcile or finalize it before starting another"
            )
    next_number = max((record.attempt_number for record in history), default=0) + 1
    number = max(next_number, attempt_number or 1)
    task_item = history[0].item if history else item
    record = TaskAttemptRecord(
        attempt_id=new_timestamped_typed_id("att"),
        run_id=run_id,
        step_id=step_id,
        item_key=item_key,
        item=task_item,
        scope_path=requested_scope,
        generation=generation,
        fence_epoch=fence_epoch,
        attempt_number=number,
        started_at=_now_iso(),
    )
    _write_task_attempt_at(state_dir, record)
    return record


def end_attempt_at(
    state_dir: Path,
    *,
    attempt_id: str,
    disposition: AttemptDisposition,
    failure_class: str | None = None,
    error: str | None = None,
    output_failures: Sequence[OutputFailure] | None = None,
    anomalies: Sequence[str] | None = None,
) -> TaskAttemptRecord:
    """Finalize one attempt exactly once."""
    accepted_anomalies = list(anomalies or [])
    if accepted_anomalies and disposition is not AttemptDisposition.succeeded:
        raise ValueError("only a succeeded attempt can carry accepted anomalies")
    current = read_task_attempt_at(state_dir, attempt_id)
    if current is None:
        raise ValueError(f"{state_dir}: attempt {attempt_id!r} does not exist")
    if current.disposition is not None:
        same_terminal_fact = (
            current.disposition is disposition
            and current.failure_class == failure_class
            and current.error == error
            and current.output_failures == list(output_failures or [])
            and current.anomalies == accepted_anomalies
        )
        if same_terminal_fact:
            return current
        raise AttemptTerminalConflictError(
            f"attempt {attempt_id!r} already has a different terminal fact"
        )
    terminal = TaskAttemptRecord.model_validate(
        {
            **current.model_dump(mode="python", by_alias=True),
            "disposition": disposition,
            "ended_at": _now_iso(),
            "failure_class": failure_class,
            "error": error,
            "output_failures": list(output_failures or []),
        }
    )
    if accepted_anomalies:
        # Stage the separately versioned evidence before publishing the terminal fact.
        # A reader ignores the sidecar while attempt.yaml is still live, so a crash in
        # between leaves a recoverable live attempt rather than a false success.
        _write_task_attempt_anomalies_at(
            state_dir,
            attempt_id=attempt_id,
            anomalies=accepted_anomalies,
        )
    else:
        _clear_task_attempt_anomalies_at(state_dir, attempt_id)
    _write_task_attempt_at(state_dir, terminal)
    return terminal.with_anomalies(accepted_anomalies)


def end_status_attempt_at(
    state_dir: Path,
    status: StatusRecord,
    *,
    disposition: AttemptDisposition,
    failure_class: str | None = None,
    error: str | None = None,
    output_failures: Sequence[OutputFailure] | None = None,
    anomalies: Sequence[str] | None = None,
) -> TaskAttemptRecord | None:
    """Finalize the durable attempt named by a status record, if it has one."""
    if status.attempt_id is None:
        return None
    current = read_task_attempt_at(state_dir, status.attempt_id)
    if current is None:
        raise ValueError(f"{state_dir}: status names missing attempt {status.attempt_id!r}")
    _validate_attempt_matches_status(state_dir, current, status)
    return end_attempt_at(
        state_dir,
        attempt_id=status.attempt_id,
        disposition=disposition,
        failure_class=failure_class,
        error=error,
        output_failures=output_failures,
        anomalies=anomalies,
    )


def _validate_attempt_matches_status(
    state_dir: Path,
    attempt: TaskAttemptRecord,
    status: StatusRecord,
) -> None:
    mismatches: list[str] = []
    for field_name, attempt_value, status_value in (
        ("run_id", attempt.run_id, status.run_id),
        ("step_id", attempt.step_id, status.step_id),
        ("item", attempt.item, status.item),
        ("attempt_number", attempt.attempt_number, status.attempt),
        ("generation", attempt.generation, status.generation),
        ("fence_epoch", attempt.fence_epoch, status.fence_epoch),
    ):
        if attempt_value != status_value:
            mismatches.append(field_name)
    if mismatches:
        raise ValueError(
            f"{state_dir}: attempt {attempt.attempt_id!r} does not match status fields "
            f"{', '.join(mismatches)}"
        )


def validate_task_status_identity_at(
    state_dir: Path,
    status: StatusRecord,
    *,
    run_id: str,
    step_id: str,
    item_key: str | None,
) -> TaskAttemptRecord | None:
    """Validate a mutable task projection and return its latest durable attempt."""
    mismatches = [
        field_name
        for field_name, recorded_value, expected_value in (
            ("run_id", status.run_id, run_id),
            ("step_id", status.step_id, step_id),
        )
        if recorded_value != expected_value
    ]
    if mismatches:
        raise ValueError(
            f"{state_dir}: status does not match expected task fields {', '.join(mismatches)}"
        )

    history = read_attempt_history_at(state_dir)
    if not history:
        if status.attempt_id is not None:
            raise ValueError(f"{state_dir}: status names missing attempt {status.attempt_id!r}")
        return None

    for attempt in history:
        attempt_mismatches = [
            field_name
            for field_name, recorded_value, expected_value in (
                ("run_id", attempt.run_id, run_id),
                ("step_id", attempt.step_id, step_id),
                ("item_key", attempt.item_key, item_key),
            )
            if recorded_value != expected_value
        ]
        if attempt_mismatches:
            raise ValueError(
                f"{state_dir}: attempt {attempt.attempt_id!r} does not match expected "
                f"task fields {', '.join(attempt_mismatches)}"
            )

    latest = history[-1]
    if status.attempt_id != latest.attempt_id:
        raise ValueError(f"{state_dir}: status does not name latest attempt {latest.attempt_id!r}")
    _validate_attempt_matches_status(state_dir, latest, status)
    if status.state in {"completed", "cached"} and (
        latest.disposition is not AttemptDisposition.succeeded
    ):
        raise ValueError(
            f"{state_dir}: successful status points to {latest.disposition or 'live'} attempt "
            f"{latest.attempt_id!r}"
        )
    if status.state == "failed" and latest.disposition is AttemptDisposition.succeeded:
        raise ValueError(
            f"{state_dir}: failed status points to succeeded attempt {latest.attempt_id!r}"
        )
    return latest


def _terminal_status_from_attempt(attempt: TaskAttemptRecord) -> StatusRecord:
    """Build the canonical mutable projection of a terminal attempt."""
    if attempt.disposition is None or attempt.ended_at is None:
        raise ValueError(f"attempt {attempt.attempt_id!r} is not terminal")
    common: dict[str, object] = {
        "run_id": attempt.run_id,
        "step_id": attempt.step_id,
        "item": attempt.item,
        "attempt": attempt.attempt_number,
        "attempt_id": attempt.attempt_id,
        "generation": attempt.generation,
        "fence_epoch": attempt.fence_epoch,
        "started_at": attempt.started_at,
        "completed_at": attempt.ended_at,
    }
    if attempt.disposition is AttemptDisposition.succeeded:
        if _SELECTED_DESCENDANT_PARTIAL in attempt.anomalies:
            # The child leaf succeeded, but the enclosing mapped item did not
            # validate all of its outputs. Reconciliation must not promote it.
            common.pop("completed_at")
            return StatusRecord(state="deferred", **common)  # pyright: ignore[reportArgumentType]
        return StatusRecord(state="completed", **common)  # pyright: ignore[reportArgumentType]
    return StatusRecord(
        state="failed",
        error=attempt.error or f"attempt ended as {attempt.disposition.value}",
        failure_class=attempt.failure_class,
        output_failures=attempt.output_failures,
        **common,  # pyright: ignore[reportArgumentType]
    )


def _project_terminal_attempt_at(
    state_dir: Path,
    attempt: TaskAttemptRecord,
) -> StatusRecord:
    """Rebuild the mutable status projection from an accepted terminal attempt."""
    projected = _terminal_status_from_attempt(attempt)
    write_status_at(state_dir, projected)
    return projected


def read_result_at(state_dir: Path) -> ResultRecord | None:
    result_path = state_dir / RESULT_FILE
    if not result_path.exists():
        return None
    raw: object = read_yaml_file(result_path)
    return ResultRecord.model_validate(raw)


def read_collected_inputs_at(state_dir: Path) -> CollectedInputsRecord | None:
    """Read ``state_dir/collected-inputs.yaml``. Returns None if absent."""
    path = state_dir / COLLECTED_INPUTS_FILE
    if not path.exists():
        return None
    raw: object = read_yaml_file(path)
    return CollectedInputsRecord.model_validate(raw)


def read_manual_ack_at(state_dir: Path) -> ManualAckRecord | None:
    ack_path = state_dir / MANUAL_ACK_FILE
    if not ack_path.exists():
        return None
    raw: object = read_yaml_file(ack_path)
    return ManualAckRecord.model_validate(raw)


# ── Harness transition helpers ───────────────────────────────────


def _now_iso() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S")


def _validate_status_before_attempt_start(
    state_dir: Path,
    *,
    run_id: str,
    step_id: str,
) -> None:
    current_status = read_status_at(state_dir)
    history = read_attempt_history_at(state_dir)
    status_for_history = current_status
    resuming_invalidated_task = False
    if current_status is None and history:
        stale_status_path = (state_dir / STATUS_FILE).with_suffix(".yaml.stale")
        if stale_status_path.exists():
            status_for_history = StatusRecord.model_validate(read_yaml_file(stale_status_path))
            resuming_invalidated_task = True

    if status_for_history is not None:
        mismatches = [
            field_name
            for field_name, existing_value, requested_value in (
                ("run_id", status_for_history.run_id, run_id),
                ("step_id", status_for_history.step_id, step_id),
            )
            if existing_value != requested_value
        ]
        if mismatches:
            raise ValueError(
                f"{state_dir}: existing status does not match requested fields "
                f"{', '.join(mismatches)}"
            )
    if history:
        latest = history[-1]
        if status_for_history is None or status_for_history.attempt_id != latest.attempt_id:
            raise ValueError(
                f"{state_dir}: status does not name latest attempt {latest.attempt_id!r}; "
                "reconcile before starting another"
            )
        _validate_attempt_matches_status(state_dir, latest, status_for_history)
        if resuming_invalidated_task and latest.disposition is None:
            raise ValueError(f"{state_dir}: cannot invalidate live attempt {latest.attempt_id!r}")
    elif current_status is not None and current_status.attempt_id is not None:
        raise ValueError(f"{state_dir}: status names missing attempt {current_status.attempt_id!r}")


def mark_running_at(
    state_dir: Path,
    *,
    run_id: str,
    step_id: str,
    item: dict[str, str],
    attempt: int | None = None,
    item_key: str | None = None,
    scope_path: tuple[str, ...] = (),
    generation: int = 1,
    fence_epoch: int = 0,
) -> StatusRecord:
    """Write ``state_dir/status.yaml`` with state=running before launching agent."""
    _validate_status_before_attempt_start(
        state_dir,
        run_id=run_id,
        step_id=step_id,
    )
    durable_attempt = start_attempt_at(
        state_dir,
        run_id=run_id,
        step_id=step_id,
        item=item,
        attempt_number=attempt,
        item_key=item_key,
        scope_path=scope_path,
        generation=generation,
        fence_epoch=fence_epoch,
    )
    record = StatusRecord(
        run_id=run_id,
        step_id=step_id,
        item=durable_attempt.item,
        state="running",
        attempt=durable_attempt.attempt_number,
        attempt_id=durable_attempt.attempt_id,
        generation=generation,
        fence_epoch=fence_epoch,
        started_at=durable_attempt.started_at,
    )
    write_status_at(state_dir, record)
    return record


def _read_or_use_at(state_dir: Path, running_record: StatusRecord | None) -> StatusRecord:
    if running_record is not None:
        return running_record
    current = read_status_at(state_dir)
    if current is None:
        msg = f"{state_dir}: no status.yaml to transition"
        raise ValueError(msg)
    return current


def mark_completed_at(
    state_dir: Path,
    *,
    running_record: StatusRecord | None = None,
    anomalies: Sequence[str] | None = None,
) -> StatusRecord:
    """Transition ``state_dir/status.yaml`` from running to completed.

    *anomalies* records irregularities the harness accepted on the way to this success,
    so a step that passed only because a rule was relaxed says so in its attempt history
    rather than only in progress output.
    """
    current = _read_or_use_at(state_dir, running_record)
    terminal = end_status_attempt_at(
        state_dir, current, disposition=AttemptDisposition.succeeded, anomalies=anomalies
    )
    record = StatusRecord(
        run_id=current.run_id,
        step_id=current.step_id,
        item=current.item,
        state="completed",
        attempt=current.attempt,
        attempt_id=current.attempt_id,
        generation=current.generation,
        fence_epoch=current.fence_epoch,
        started_at=current.started_at,
        completed_at=terminal.ended_at if terminal is not None else _now_iso(),
    )
    write_status_at(state_dir, record)
    return record


def mark_deferred_at(
    state_dir: Path,
    *,
    running_record: StatusRecord | None = None,
) -> StatusRecord:
    """Finish a selected child attempt without accepting its whole mapped item.

    The selected descendant completed, but sibling outputs remain unevaluated.
    Fan-in and ordinary resume must see the mapped item as nonterminal.
    """
    current = _read_or_use_at(state_dir, running_record)
    record = StatusRecord(
        run_id=current.run_id,
        step_id=current.step_id,
        item=current.item,
        state="deferred",
        attempt=current.attempt,
        attempt_id=current.attempt_id,
        generation=current.generation,
        fence_epoch=current.fence_epoch,
        started_at=current.started_at,
    )
    end_status_attempt_at(
        state_dir,
        current,
        disposition=AttemptDisposition.succeeded,
        anomalies=[_SELECTED_DESCENDANT_PARTIAL],
    )
    write_status_at(state_dir, record)
    return record


def mark_failed_at(
    state_dir: Path,
    *,
    error: str,
    running_record: StatusRecord | None = None,
    output_failures: Sequence[OutputFailure] | None = None,
    failure_class: str | None = None,
    attempt_disposition: AttemptDisposition | None = AttemptDisposition.permanent,
) -> StatusRecord:
    """Transition ``state_dir/status.yaml`` from running to failed.

    ``output_failures`` records which invariant refused which declared output,
    so a reader does not have to recover that from ``error``.
    """
    current = _read_or_use_at(state_dir, running_record)
    terminal = (
        end_status_attempt_at(
            state_dir,
            current,
            disposition=attempt_disposition,
            failure_class=failure_class,
            error=error,
            output_failures=output_failures,
        )
        if attempt_disposition is not None
        else None
    )
    record = StatusRecord(
        run_id=current.run_id,
        step_id=current.step_id,
        item=current.item,
        state="failed",
        attempt=current.attempt,
        attempt_id=current.attempt_id,
        generation=current.generation,
        fence_epoch=current.fence_epoch,
        started_at=current.started_at,
        completed_at=terminal.ended_at if terminal is not None else _now_iso(),
        error=error,
        failure_class=failure_class,
        output_failures=list(output_failures or []),
    )
    write_status_at(state_dir, record)
    return record


def mark_failed_synthetic_at(
    state_dir: Path,
    *,
    run_id: str,
    step_id: str,
    item: dict[str, str],
    error: str,
    attempt: int = 1,
    item_key: str | None = None,
    scope_path: tuple[str, ...] = (),
    generation: int = 1,
    fence_epoch: int = 0,
    attempt_disposition: AttemptDisposition | None = AttemptDisposition.lost,
) -> StatusRecord:
    """Write failed status when launch failed before running status existed."""
    _validate_status_before_attempt_start(
        state_dir,
        run_id=run_id,
        step_id=step_id,
    )
    durable_attempt = start_attempt_at(
        state_dir,
        run_id=run_id,
        step_id=step_id,
        item=item,
        attempt_number=attempt,
        item_key=item_key,
        scope_path=scope_path,
        generation=generation,
        fence_epoch=fence_epoch,
    )
    if attempt_disposition is not None:
        durable_attempt = end_attempt_at(
            state_dir,
            attempt_id=durable_attempt.attempt_id,
            disposition=attempt_disposition,
            error=error,
        )
    record = StatusRecord(
        run_id=run_id,
        step_id=step_id,
        item=durable_attempt.item,
        state="failed",
        attempt=durable_attempt.attempt_number,
        attempt_id=durable_attempt.attempt_id,
        generation=durable_attempt.generation,
        fence_epoch=durable_attempt.fence_epoch,
        started_at=durable_attempt.started_at,
        completed_at=durable_attempt.ended_at or durable_attempt.started_at,
        error=error,
    )
    write_status_at(state_dir, record)
    return record


def compute_item_dir(
    output_paths: dict[str, IOSpec],
    variables: dict[str, str],
) -> Path | None:
    """Compute item directory from resolved output path templates.

    For ``kind: directory`` outputs, the resolved path IS the item directory.
    For file outputs, the parent directory is the item directory.
    """
    for io_spec in output_paths.values():
        if not io_spec.path:
            continue
        resolved = resolve_templates(io_spec.path, variables)
        path = Path(resolved)
        if io_spec.kind == "directory":
            return path
        return path.parent
    return None


# ── Stale-running reconciliation ────────────────────────────────


def _find_pool_status(run_dir: Path, step_id: str | None = None) -> RunPoolStatus | None:
    """Locate and read the pool status file for a run directory.

    Per-step pool status lives at ``<run_dir>/.state/steps/<step_id>/runpool-status.yaml``;
    the run-level pool (for run-parallel) lives at ``<run_dir>/.state/runpool-status.yaml``.
    """

    if step_id is not None:
        step_status = _step_state_dir(run_dir, step_id) / POOL_STATUS_FILE
        if step_status.exists():
            return read_status(step_status)

    status_path = run_dir / STATE_DIR / POOL_STATUS_FILE
    if not status_path.exists():
        return None
    return read_status(status_path)


def _task_address(tasks_root: Path, state_dir: Path) -> tuple[str, str | None]:
    parts = state_dir.relative_to(tasks_root).parts
    if len(parts) == 1:
        return parts[0], None
    if len(parts) == 2:
        return parts[0], parts[1]
    raise ValueError(f"{state_dir}: invalid task-state path")


def _validate_attempt_matches_task_address(
    state_dir: Path,
    attempt: TaskAttemptRecord,
    *,
    step_id: str,
    item_key: str | None,
) -> None:
    if attempt.step_id != step_id or attempt.item_key != item_key:
        raise ValueError(
            f"{state_dir}: attempt {attempt.attempt_id!r} identifies "
            f"{attempt.step_id}[{attempt.item_key}] instead of {step_id}[{item_key}]"
        )


def _invalidated_attempt_id(state_dir: Path) -> str | None:
    """The attempt an invalidated task's renamed ``status.yaml.stale`` names, if any."""
    stale_status_path = (state_dir / STATUS_FILE).with_suffix(".yaml.stale")
    if not stale_status_path.exists():
        return None
    try:
        return StatusRecord.model_validate(read_yaml_file(stale_status_path)).attempt_id
    except (OSError, ValueError, YAMLError) as exc:
        log.warning("unreadable invalidated status %s: %s", stale_status_path, exc)
        return None


def reconcile_stale_running(run_dir: Path) -> int:
    """Reconcile orphaned attempts and mutable task-status projections.

    A live pool owns its attempts. Once the relevant run-level or step-level pool is
    dead, any retained live attempt becomes ``lost``. The latest terminal attempt is
    then projected back into ``status.yaml``. Scanning attempt directories as well as
    status files covers both cross-file crash windows: attempt creation before status
    and attempt finalization before terminal status. A task invalidated by ``--force``
    or a cascade (``status.yaml`` renamed to ``status.yaml.stale`` over a terminal
    attempt) stays invalidated. Returns the number of tasks whose durable facts or
    status projection changed.
    """
    run_pool_status = _find_pool_status(run_dir)
    if run_pool_status is not None and is_pool_alive(run_pool_status):
        return 0

    tasks_root = run_dir / STATE_DIR / TASKS_SUBDIR
    if not tasks_root.exists():
        return 0

    task_dirs = {path.parent for path in tasks_root.rglob(STATUS_FILE)}
    task_dirs.update(path.parent for path in tasks_root.rglob(ATTEMPTS_SUBDIR) if path.is_dir())

    reset_count = 0
    step_pool_statuses: dict[str, RunPoolStatus | None] = {}
    for state_dir in sorted(task_dirs):
        step_id, item_key = _task_address(tasks_root, state_dir)
        if step_id not in step_pool_statuses:
            step_pool_statuses[step_id] = _find_pool_status(run_dir, step_id)
        step_pool_status = step_pool_statuses[step_id]
        if step_pool_status is not None and is_pool_alive(step_pool_status):
            continue

        record = read_status_at(state_dir)
        history = list(read_attempt_history_at(state_dir))
        if not history:
            if record is None or record.state != "running":
                continue
            mark_failed_at(
                state_dir,
                running_record=record,
                error="orphaned: pool process died while item was running",
                attempt_disposition=AttemptDisposition.lost,
            )
            reset_count += 1
            continue

        for attempt in history:
            _validate_attempt_matches_task_address(
                state_dir,
                attempt,
                step_id=step_id,
                item_key=item_key,
            )
        run_ids = {attempt.run_id for attempt in history}
        if len(run_ids) != 1:
            raise ValueError(f"{state_dir}: attempt history spans multiple run_id values")

        changed = False
        for index, attempt in enumerate(history[:-1]):
            if attempt.disposition is not None:
                continue
            history[index] = end_attempt_at(
                state_dir,
                attempt_id=attempt.attempt_id,
                disposition=AttemptDisposition.lost,
                error="orphaned: a later attempt exists without this attempt ending",
            )
            changed = True

        latest = history[-1]
        # ``--force`` or a cascade renamed this terminal attempt's projection aside so
        # the task re-runs. Projecting the attempt back would undo that invalidation;
        # the next attempt start accepts the renamed record instead.
        invalidated = (
            record is None
            and latest.disposition is not None
            and _invalidated_attempt_id(state_dir) == latest.attempt_id
        )
        status_names_latest = record is not None and record.attempt_id == latest.attempt_id
        if record is not None and status_names_latest:
            _validate_attempt_matches_status(state_dir, latest, record)
        elif record is not None and (
            latest.run_id != record.run_id
            or latest.step_id != record.step_id
            or latest.item != record.item
        ):
            raise ValueError(
                f"{state_dir}: latest attempt {latest.attempt_id!r} does not match prior status"
            )

        if latest.disposition is None:
            orphan_error = (
                "orphaned: pool process died while item was running"
                if status_names_latest
                else "orphaned: attempt persisted before status projection"
            )
            latest = end_attempt_at(
                state_dir,
                attempt_id=latest.attempt_id,
                disposition=AttemptDisposition.lost,
                error=orphan_error,
            )
            changed = True

        expected_status = _terminal_status_from_attempt(latest)
        if not invalidated and record != expected_status:
            write_status_at(state_dir, expected_status)
            changed = True

        if not changed:
            continue
        reset_count += 1
        log.info(
            "Reconciled orphaned task: %s (run_id=%s, attempt=%d)",
            state_dir,
            latest.run_id,
            latest.attempt_number,
        )

    if reset_count:
        log.info("Reconciled %d orphaned task(s) in %s", reset_count, run_dir)
    return reset_count
