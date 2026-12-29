"""Dep-graph runtime state helpers for ``metaproc deps``."""

from __future__ import annotations

import functools
import glob as glob_mod
import hashlib
import json
import logging
import os
import re
import stat as stat_mod
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError as PydanticValidationError
from ruamel.yaml import YAMLError as _RuamelYAMLError

from metaproc.engine.placeholders import TEMPLATE_PATTERN, resolve_templates
from metaproc.engine.repeat import repeat_finished
from metaproc.io import read_yaml_file
from metaproc.io.state_io import read_attempt_at, read_result_at, read_status_at
from metaproc.models.plan import Plan, ResolvedDep, ResolvedStep
from metaproc.models.runtime import (
    ITEM_INPUT_ABSENT,
    ITEM_INPUT_DIRECTORY,
    ITEM_INPUT_UNREADABLE,
    ItemInputDigests,
    StepState,
)
from metaproc.paths import STATE_DIR, STATUS_FILE, normalize_path_key, step_task_state_dir

_PROCESS_STATUS_FILE = "process-status.yaml"
_STALE_STATUS = STATUS_FILE + ".stale"

log = logging.getLogger(__name__)

# Broader exception tuple for read_attempt / read_result / read_item_status:
# a malformed or legacy-schema state file on disk must never crash the dep
# scan — these files come from arbitrary prior runs (different schema
# versions, or narrative strings with unquoted colons), so we log and skip
# rather than propagate the error up through the CLI. All YAML reads go
# through frontmatter_format (ruamel.yaml under the hood).
_STATE_READ_ERRORS = (
    PydanticValidationError,
    _RuamelYAMLError,
    ValueError,
)


@dataclass
class StepRuntimeSummary:
    """Observed runtime records for one producer step under a run directory."""

    started: bool = False
    running: bool = False
    attempt_step_hash: str | None = None
    result_step_hash: str | None = None


def fingerprint_step(step: ResolvedStep) -> str:
    """Return a stable fingerprint covering both the step contract and the
    bytes of any runbook/prompt file the step references.

    Editing a step's prompt content (the markdown a step's agent loads at
    runtime) flips the fingerprint, so a rerun against the same RUN_ID
    re-executes that step (and, via the orchestrator's cascade, anything
    downstream). The contract part — id, declared I/O, adapter, etc. —
    still participates via the resolved-model serialization.

    Referenced files: every entry in ``prompt_paths`` plus ``uses_path``
    (composite). Entries that still contain template placeholders
    (``{{ }}``) are skipped: they cannot be opened, and the literal
    template string is already in the model payload.

    A step's ``produced_refs`` — referenced files another step in the same plan
    writes during the run — are excluded from the content hash. A step may load
    a runbook an earlier step produces, so before the run starts that file is
    legitimately absent and the same authored step would otherwise hash
    differently before and after it lands. Those two hashes are compared: the
    run plan is published at launch and the runtime projection checks a recorded
    result against it, so a step whose hash moves on its own is reported as a
    mismatch and its outputs are rejected. Excluding these files loses no
    invalidation coverage — the producing step's own fingerprint covers the
    content, and the dep graph cascades downstream from there.

    An absolute path that does not exist on disk is a real misconfiguration and
    raises ``FileNotFoundError`` loudly. A relative path that cannot be resolved
    from the caller's CWD logs a warning and is skipped from the content hash —
    ``fingerprint_step`` runs in many contexts (dry-run, deps inspection,
    runtime) and not all of them know the process_dir needed to canonicalize a
    relative path. The contract part of the fingerprint still participates so
    the step id, I/O, and adapter changes are still detected; only the
    content-edit sensitivity is lost for that one entry.

    Runtime-discovered fan-out items and their filtered count are excluded.
    The same authored step may be fingerprinted before and after a generated
    roster exists, and discovery results are execution state rather than part
    of the step definition. What one item read is fingerprinted per item instead,
    by ``fingerprint_item_inputs``, so a resume re-runs exactly the mapped code
    items whose roster fields or input files changed under the same key.

    A path inside the step's ``checkout_root`` is hashed relative to that root,
    wherever it appears in the resolved step: a composite's ``uses_path``, its
    ``prompt_paths``, and any path a resolved field such as ``inputs``, ``env``
    or ``prompt_prefix`` carries. A plan resolves ``./`` and ``../`` references
    against its process file, so without this every composite and every step
    that loads a runbook would change fingerprint when the same revision is
    planned from a second checkout, and a resume from a fresh checkout would
    re-run them all. Where the checkout sits is not part of what a step is; the
    bytes it reads are, and those are still hashed. A path outside the checkout,
    such as a run directory or a launch input kept beside the runs, is hashed as
    it is.
    """
    # ``produced_refs`` is derived from the plan's deps rather than authored, and
    # excluding it keeps the contract hash of every step that has none exactly
    # what it was before the field existed. ``checkout_root`` is excluded because
    # it is where the step was planned from, which the hash must not depend on. The
    # declared item price (``spend``) and the dispatch breaker govern whether items
    # start, not what an item produces, so repricing a step or retuning its breaker
    # must not invalidate completed work.
    # ``sources`` and ``combines`` are authored lineage/visualization metadata
    # rather than execution inputs, so adding or editing them must never
    # invalidate completed runs or break resume reuse.
    payload = step.model_dump(
        mode="json",
        exclude_none=True,
        exclude={
            "fan_out": {"items", "filtered_count", "breaker"},
            "produced_refs": True,
            "checkout_root": True,
            "spend": True,
            "sources": True,
            "combines": True,
        },
    )
    root_pattern = _checkout_root_pattern(step.checkout_root) if step.checkout_root else None
    hashed: object = (
        payload if root_pattern is None else _relative_to_checkout(payload, root_pattern)
    )
    encoded = json.dumps(hashed, sort_keys=True, separators=(",", ":")).encode("utf-8")
    hasher = hashlib.sha256(encoded)
    for path_str in _referenced_runbook_paths(step):
        path = Path(path_str)
        try:
            content = path.read_bytes()
        except FileNotFoundError as err:
            if path.is_absolute():
                raise FileNotFoundError(
                    f"step '{step.step_id}': referenced runbook {path_str!r} does not "
                    f"exist — cannot compute step fingerprint"
                ) from err
            log.warning(
                "step %r: relative runbook path %r not readable from cwd %s; "
                "skipping its content from the fingerprint (contract part still hashed)",
                step.step_id,
                path_str,
                Path.cwd(),
            )
            continue
        hasher.update(b"\x00")
        hasher.update(content)
    return hasher.hexdigest()[:16]


def fingerprint_item_inputs(step: ResolvedStep, variables: Mapping[str, str]) -> ItemInputDigests:
    """Return the digests of what one fan-out item of *step* reads.

    Two parts, recorded separately so a resume can say which one changed:

    - the item's bound roster fields (``for_each.bind`` and ``bind_fields``), with
      paths inside the step's checkout made relative to it as ``fingerprint_step``
      does, so a resume from another checkout of the same revision reuses the item;
    - the content SHA-256 of each declared input file, resolved for this item.

    Left out: the fan-out source, since the item's own row already stands for it and
    a new roster row must not re-run every existing item; the step's own declared
    outputs, which a handler that updates a file in place both reads and writes;
    ``collect:`` inputs, which the collected-input rule owns; and streams. A directory
    input is recorded by kind only, because hashing a tree on every resume could cost
    more than the item, and a tree the step writes into would never compare equal.
    """
    fan_out = step.fan_out
    fields = list(dict.fromkeys([fan_out.bind, *fan_out.bind_fields])) if fan_out else []
    bound: object = {field: variables.get(field) for field in fields if field}
    root_pattern = _checkout_root_pattern(step.checkout_root) if step.checkout_root else None
    if root_pattern is not None:
        bound = _relative_to_checkout(bound, root_pattern)
    item_sha256 = hashlib.sha256(
        json.dumps(bound, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    excluded = {normalize_path_key(fan_out.source)} if fan_out and fan_out.source else set()
    for spec in step.outputs.values():
        if spec.path:
            excluded.add(normalize_path_key(resolve_templates(spec.path, variables)))

    inputs: dict[str, str] = {}
    for name, spec in sorted(step.inputs.items()):
        if spec.kind == "stream" or spec.collect or not spec.path:
            continue
        resolved = resolve_templates(spec.path, variables)
        if "{{" in resolved or normalize_path_key(resolved) in excluded:
            continue
        inputs[name] = _input_digest(Path(resolved))
    return ItemInputDigests(item_sha256=item_sha256, inputs=inputs)


def changed_item_inputs(recorded: ItemInputDigests, current: ItemInputDigests) -> list[str]:
    """Name what differs between two item digests: ``roster fields`` or input names."""
    changed = ["roster fields"] if recorded.item_sha256 != current.item_sha256 else []
    names = sorted(set(recorded.inputs) | set(current.inputs))
    changed.extend(
        f"input '{name}'" for name in names if recorded.inputs.get(name) != current.inputs.get(name)
    )
    return changed


def _input_digest(path: Path) -> str:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return ITEM_INPUT_ABSENT
    except OSError:
        return ITEM_INPUT_UNREADABLE
    if stat_mod.S_ISDIR(stat.st_mode):
        return ITEM_INPUT_DIRECTORY
    if not stat_mod.S_ISREG(stat.st_mode):
        raise ValueError(f"cannot fingerprint input {path}: expected a regular file or directory")
    try:
        return _file_sha256_cached(
            str(path.resolve()),
            stat.st_dev,
            stat.st_ino,
            stat.st_ctime_ns,
            stat.st_mtime_ns,
            stat.st_size,
        )
    except OSError:
        return ITEM_INPUT_UNREADABLE


@functools.lru_cache(maxsize=4096)
def _file_sha256_cached(
    path: str, device: int, inode: int, ctime_ns: int, mtime_ns: int, size: int
) -> str:
    """Hash a file once per version in this process; items often share one input.

    File identity, modification metadata, and size are part of the key only so that a
    rewritten or replaced file is hashed again. They never stand in for its content.
    """
    del device, inode, ctime_ns, mtime_ns, size
    # A regular path may be replaced between stat and open. Nonblocking open keeps
    # a replacement FIFO from waiting for a writer; fstat rejects it before reading.
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat_mod.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"cannot fingerprint input {path}: expected a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    finally:
        os.close(descriptor)


_CHECKOUT_TOKEN = "<checkout>"
"""What a checkout root is replaced with in a fingerprint payload."""

# A root is matched only where its name ends: at a separator, at whitespace or one of
# the delimiters a command or a path list puts after a path, or at the end of the value.
# So `/work/repo` never matches inside a sibling such as `/work/repo-2`.
_ROOT_END = r"(?=[/\s:;,=)\]}\"']|$)"


@functools.lru_cache(maxsize=64)
def _checkout_root_pattern(checkout_root: str) -> re.Pattern[str] | None:
    """Return the pattern matching *checkout_root*, or ``None`` for a filesystem root.

    A checkout at ``/`` would make every absolute path checkout-relative, so it is
    hashed as it is.
    """
    root = checkout_root.rstrip("/")
    if not root:
        return None
    return re.compile(re.escape(root) + _ROOT_END)


def _relative_to_checkout(value: object, pattern: re.Pattern[str]) -> object:
    """Return *value* with every occurrence of the checkout root replaced by one token.

    Walks the JSON payload and rewrites string values only; keys are field and input
    names, never paths.
    """
    if isinstance(value, str):
        return pattern.sub(_CHECKOUT_TOKEN, value)
    if isinstance(value, list):
        return [_relative_to_checkout(item, pattern) for item in value]
    if isinstance(value, dict):
        return {key: _relative_to_checkout(item, pattern) for key, item in value.items()}
    return value


def _referenced_runbook_paths(step: ResolvedStep) -> list[str]:
    """File-path fields on a ``ResolvedStep`` whose bytes participate in the
    fingerprint. Unresolved-template entries (containing ``{{ }}``) are
    filtered out — they cannot be opened, and their literal form is already
    captured by the model payload. Files the run itself produces are filtered
    out too; see ``fingerprint_step``.
    """
    candidates: list[str] = list(step.prompt_paths or [])
    if step.uses_path:
        candidates.append(step.uses_path)
    produced = {normalize_path_key(p) for p in step.produced_refs}
    referenced: list[str] = []
    for path_str in candidates:
        if not path_str or "{{" in path_str or "}}" in path_str:
            continue
        if normalize_path_key(path_str) in produced:
            log.debug(
                "step %r: referenced runbook %r is produced by this run; "
                "excluding its content from the fingerprint",
                step.step_id,
                path_str,
            )
            continue
        referenced.append(path_str)
    return referenced


def _repeat_complete(
    state_dir: Path, step: ResolvedStep, *, variables: Mapping[str, str] | None = None
) -> bool:
    try:
        status = read_status_at(state_dir)
    except _STATE_READ_ERRORS as exc:
        log.debug("skipping malformed status.yaml in %s: %s", state_dir, exc)
        return False
    return repeat_finished(state_dir, status, step, variables=variables)


def infer_dep_states(plan: Plan, run_dir: Path | None = None) -> dict[str, str]:
    """Infer runtime state for every resolved dep in *plan*."""
    step_hashes = {step.step_id: fingerprint_step(step) for step in plan.steps}
    runtime_index = build_step_runtime_index(run_dir) if run_dir and run_dir.exists() else {}

    unfinished: set[str] = set()
    if run_dir is not None:
        for step in plan.steps:
            if step.repeat is None:
                continue
            state_dir = step_task_state_dir(run_dir, step.step_id)
            if not _repeat_complete(state_dir, step, variables=plan.params):
                unfinished.add(step.step_id)

    states: dict[str, str] = {}
    for dep_name, dep in plan.deps.items():
        producer_step_id = dep.produced_by.split(".", 1)[0] if dep.produced_by else None
        runtime = runtime_index.get(producer_step_id or "")
        matches = resolve_dep_matches(dep.path)
        exists = bool(matches)
        current_hash = step_hashes.get(producer_step_id or "")
        recorded_hash = None
        if runtime is not None:
            recorded_hash = runtime.result_step_hash or runtime.attempt_step_hash

        if runtime is not None and runtime.running:
            states[dep_name] = "in-flight"
            continue
        if exists and current_hash and recorded_hash and current_hash != recorded_hash:
            states[dep_name] = "stale"
            continue
        if exists:
            states[dep_name] = "missing" if producer_step_id in unfinished else "present"
            continue
        if producer_step_id is None:
            states[dep_name] = "missing"
            continue
        if runtime is not None and runtime.started:
            states[dep_name] = "missing"
            continue
        states[dep_name] = "not-yet-due"
    return states


def build_dep_report(plan: Plan, run_dir: Path | None = None) -> dict[str, ResolvedDep]:
    """Return resolved deps annotated with inferred runtime state."""
    states = infer_dep_states(plan, run_dir)
    return {
        dep_name: dep.model_copy(update={"state": states.get(dep_name)})
        for dep_name, dep in plan.deps.items()
    }


def resolve_dep_matches(path_template: str) -> list[Path]:
    """Resolve a dep path, falling back to globbing unresolved placeholders."""
    if "{{" not in path_template:
        path = Path(path_template)
        return [path] if path.exists() else []
    pattern = TEMPLATE_PATTERN.sub("*", path_template)
    return [Path(match) for match in glob_mod.glob(pattern)]


def build_step_runtime_index(run_dir: Path) -> dict[str, StepRuntimeSummary]:
    """Scan a run directory for per-task status/attempt/result records.

    Walks ``<run>/.state/tasks/<step_id>/`` (non-fan-out steps) and
    ``<run>/.state/tasks/<step_id>/<item>/`` (fan-out items). Each task's
    state directory holds ``status.yaml`` / ``attempt.yaml`` / ``result.yaml``
    directly — there is no inner ``.state/`` subdir.
    """
    summaries: dict[str, StepRuntimeSummary] = {}
    tasks_root = run_dir / STATE_DIR / "tasks"
    if not tasks_root.exists():
        return summaries

    # Each subdir of tasks_root is a step_id; status.yaml may live directly
    # under <step_id>/ (non-fan-out) or under <step_id>/<item_key>/ (fan-out).
    for status_path in tasks_root.rglob(STATUS_FILE):
        state_dir = status_path.parent
        try:
            status = read_status_at(state_dir)
        except _STATE_READ_ERRORS as exc:
            log.debug("skipping malformed status.yaml in %s: %s", state_dir, exc)
            continue
        if status is None:
            continue
        summary = summaries.setdefault(status.step_id, StepRuntimeSummary())
        summary.started = True
        summary.running = summary.running or status.state == "running"

        # Defensive: a legacy-schema / malformed attempt.yaml or result.yaml
        # must not crash the whole scan. Skip the unreadable record and carry
        # on — the caller still gets status/fingerprint data from readable
        # siblings.
        try:
            attempt = read_attempt_at(state_dir)
        except _STATE_READ_ERRORS as exc:
            log.debug("skipping malformed attempt.yaml in %s: %s", state_dir, exc)
            attempt = None
        if attempt is not None and attempt.step_hash:
            summary.attempt_step_hash = attempt.step_hash

        try:
            result = read_result_at(state_dir)
        except _STATE_READ_ERRORS as exc:
            log.debug("skipping malformed result.yaml in %s: %s", state_dir, exc)
            result = None
        if result is not None and result.step_hash:
            summary.result_step_hash = result.step_hash

    return summaries


# ── Step-state computation ────────────────────────────────────────


def _read_process_status_raw(run_dir: Path) -> dict[str, object] | None:
    """Read ``.state/process-status.yaml`` as a raw dict, or ``None``.

    Shared by ``recorded_step_hash`` and ``compute_step_state``. A
    duplicate lives in ``commands/run_process.py`` for orchestrator code
    paths to avoid an import cycle through ``run_process``.
    """
    path = run_dir / STATE_DIR / _PROCESS_STATUS_FILE
    if not path.exists():
        return None
    try:
        data = read_yaml_file(path)
    except _RuamelYAMLError:
        return None
    return data if isinstance(data, dict) else None


def recorded_step_hash(run_dir: Path, step_id: str) -> str | None:
    """Return the step fingerprint recorded at the prior completion, or None.

    Reads from the step-level mirror in ``process-status.yaml`` first.
    Falls back to per-task ``result.yaml`` / ``attempt.yaml`` step_hash
    for completion records that lack the mirror entry. Returns ``None``
    when no source has a fingerprint on file — callers treat that as a
    legacy completion.
    """
    data = _read_process_status_raw(run_dir)
    if isinstance(data, dict):
        steps = data.get("steps")
        if isinstance(steps, dict):
            entry = steps.get(step_id)
            if isinstance(entry, dict):
                h = entry.get("recorded_step_hash")
                if isinstance(h, str) and h:
                    return h

    summary = build_step_runtime_index(run_dir).get(step_id)
    if summary is not None:
        return summary.result_step_hash or summary.attempt_step_hash
    return None


def _process_status_step_state(run_dir: Path, step_id: str) -> str | None:
    data = _read_process_status_raw(run_dir)
    if not isinstance(data, dict):
        return None
    steps = data.get("steps")
    if not isinstance(steps, dict):
        return None
    entry = steps.get(step_id)
    if not isinstance(entry, dict):
        return None
    state = entry.get("state")
    return state if isinstance(state, str) else None


def _scan_step_task_files(run_dir: Path, step_id: str) -> tuple[bool, bool, bool]:
    """Walk ``<run>/.state/tasks/<step_id>/`` and report observed signals.

    Returns ``(is_running, has_stale, has_completed_status_yaml)``:

    - ``is_running``: at least one ``status.yaml`` reports state=running.
    - ``has_stale``: at least one ``status.yaml.stale`` (renamed by ``--force``,
      the fingerprint cascade, or a changed collected input) has no ``status.yaml``
      beside it. The rename is pending until the task re-runs; once the re-run
      writes a new ``status.yaml``, the ``.stale`` left beside it is the record of
      a past invalidation and no longer counts.
    - ``has_completed_status_yaml``: at least one ``status.yaml`` reports
      state=completed. Used as a fallback when ``process-status.yaml`` is
      absent (single-step runs / legacy layouts).
    """
    is_running = False
    has_stale = False
    has_completed = False

    tasks_root = run_dir / STATE_DIR / "tasks" / step_id
    if not tasks_root.exists():
        return is_running, has_stale, has_completed

    for status_path in tasks_root.rglob(STATUS_FILE):
        try:
            rec = read_status_at(status_path.parent)
        except _STATE_READ_ERRORS as exc:
            log.debug("skipping malformed status.yaml in %s: %s", status_path.parent, exc)
            continue
        if rec is None:
            continue
        if rec.state == "running":
            is_running = True
        elif rec.state == "completed":
            has_completed = True

    for stale_path in tasks_root.rglob(_STALE_STATUS):
        if not stale_path.with_suffix("").exists():
            has_stale = True
            break

    return is_running, has_stale, has_completed


def compute_step_state(run_dir: Path, plan: Plan, step_id: str) -> StepState:
    """Return the single per-step ``StepState`` for *step_id* under *run_dir*.

    Single source of truth for "what state is this step in" — the text
    formatter, JSON formatter, and any future remote-status RPC all call
    here so the rules live in exactly one place. Decision order (first
    match wins):

    1. ``in_flight``: any per-task ``status.yaml`` reports ``running``, or
       the process-status mirror says ``running``.
    2. ``invalidated``: a ``status.yaml.stale`` under the step's task state
       dir (renamed by ``--force``, the fingerprint cascade, or a changed
       collected input) has no ``status.yaml`` beside it. A ``.stale`` beside a
       newer ``status.yaml`` records a past invalidation the re-run already
       answered, so the step is then judged by its new record.
    3. ``stale``: the step is otherwise considered completed AND a
       ``recorded_step_hash`` exists that differs from
       ``fingerprint_step(step)``.
    4. ``current``: the step is considered completed and either matches
       the current fingerprint or has no recorded fingerprint at all
       (legacy completion).
    5. ``missing``: anything else — never started, or started-and-failed
       without a completion record.
    """
    is_running, has_stale, has_completed_status = _scan_step_task_files(run_dir, step_id)
    ps_state = _process_status_step_state(run_dir, step_id)

    if is_running or ps_state == "running":
        return StepState.in_flight
    if has_stale:
        return StepState.invalidated

    is_completed = has_completed_status or ps_state == "completed"
    if not is_completed:
        return StepState.missing

    step = next((s for s in plan.steps if s.step_id == step_id), None)
    if step is None:
        # Plan no longer declares this step (e.g. renamed) — treat the
        # completion as legacy rather than inventing a fingerprint.
        return StepState.current

    if step.repeat is not None:
        state_dir = step_task_state_dir(run_dir, step_id)
        if not _repeat_complete(state_dir, step, variables=plan.params):
            return StepState.missing

    recorded = recorded_step_hash(run_dir, step_id)
    if recorded is None:
        return StepState.current
    if recorded == fingerprint_step(step):
        return StepState.current
    return StepState.stale
