"""metaproc run-process — orchestrate a full process spec DAG.

Walks the step dependency graph in topological order, dispatching each step
to the correct execution path based on its mode. Phase 1 executes steps
sequentially (one at a time); Phase 2 will add ``asyncio.gather()`` for
independent steps at the same topological level.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import json as _json
import logging
import os
import re
import shlex
import subprocess
import textwrap
import threading
import time
import traceback
from collections.abc import AsyncGenerator, Callable, Generator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Literal, cast

import typer
from prettyfmt import fmt_timedelta
from ruamel.yaml import YAMLError
from strif import atomic_write_text

from metaproc import paths as paths_mod
from metaproc.adapters.base import (
    AuthFailureClassification,
    agent_seed_env,
    validate_terminal_result_log,
)
from metaproc.adapters.registry import (
    ADAPTER_REGISTRY,
    UNRECORDED_NAMESPACE_DEFAULT_MODELS,
    current_default_models,
    derive_variant,
    get_adapter,
    get_auth_capable,
    recorded_namespace_default_models,
)
from metaproc.agent_errors import parse_quota_reset_at
from metaproc.cli import app, get_output
from metaproc.cloud.gcp.resolve_token import resolve_gcp_token
from metaproc.cloud.gcp.worker_dispatch import (
    WorkerDispatchConfig,
    build_gcp_config_from_env,
    dispatch_to_workers,
    reconcile_dispatched_workers,
)
from metaproc.commands.helpers import (
    enforce_no_unresolved_placeholders,
    load_process_spec,
    parse_adapter_config,
    parse_step_variant_args,
    parse_var_args,
    recorded_step_variants,
    refuse_changed_input_bindings,
    require_runtime_runs_dir,
    resolve_gcp_worker_runs_dir,
    resolve_process_path,
    resolve_record_output_paths,
    seed_runtime_vars,
    validate_gcp_worker_topology,
)
from metaproc.config.env_vars import MetaprocEnv
from metaproc.dispatch.auth_pool_flags import AuthPoolFlags
from metaproc.dispatch.credential_pool import (
    FallbackPolicy,
    SelectionPolicy,
    SelectionStrategy,
    gcp_backend,
    local_backend,
)
from metaproc.dispatch.pool_dispatch import (
    AuthOutcome,
    PoolAuthOverrideError,
    PoolDispatchConfig,
    PoolSlotUnavailableError,
    acquire_slot,
    auth_forces_abort,
    auth_override_refusal_keys,
    bind_pool_dispatch_scope,
    build_auth_lease_acquired,
    complete_slot,
    compose_slot_env,
)
from metaproc.dispatch.preflight import (
    GuardPosture,
    check_dispatch_auth_env,
    check_step_preflight,
    validate_guard_posture,
)
from metaproc.dispatch.repo_sync_payload import RepoSyncPayload
from metaproc.dispatch.slot_coordinator import SlotCoordinator, SlotLease
from metaproc.engine.build_plan import (
    build_plan,
    derive_run_artifact_namespace,
    load_profile_registry,
    merge_defaults,
    recorded_profile_model_overrides,
)
from metaproc.engine.code_handler import resolve_code_handler
from metaproc.engine.collected_inputs import (
    COLLECTED_INPUTS_UNREADABLE,
    changed_collected_inputs,
    collected_documents,
    declares_collected_inputs,
    read_collected_inputs,
    record_collected_inputs,
)
from metaproc.engine.command_diagnostics import (
    ExecutionFailure,
    command_failure_message,
    handler_failure_message,
    summarize_failure_causes,
)
from metaproc.engine.dep_state import (
    changed_item_inputs,
    fingerprint_item_inputs,
    fingerprint_step,
    recorded_step_hash,
)
from metaproc.engine.discovery import discover_items_from_source
from metaproc.engine.fan_in import collect_item_outcomes
from metaproc.engine.graph import (
    downstream,
    item_aligned_chains,
    propagate_failure,
    topo_sort,
)
from metaproc.engine.input_bindings import (
    InputBindingChanges,
    compare_input_bindings,
    declared_input_bindings,
    describe_bound_value,
    input_binding_refusal,
    recorded_input_bindings,
)
from metaproc.engine.input_validation import (
    validate_process_inputs,
    validate_process_outputs,
    validate_process_outputs_detailed,
)
from metaproc.engine.item_runner import (
    StepInvoker,
    run_aligned_chain,
    run_fan_out,
    with_retry,
)
from metaproc.engine.launch_validation import collect_launch_errors, format_launch_errors
from metaproc.engine.operations_summary import finalize_operations_summary
from metaproc.engine.pathing import (
    compute_logs_dir,
    compute_run_dir,
    compute_task_logs_dir,
    compute_task_state_dir,
    normalize_filestore_runs_path,
    resolve_item_key,
)
from metaproc.engine.placeholders import (
    collect_step_runtime_placeholders,
    resolve_runtime_config,
    resolve_templates,
    validate_spec_placeholders,
)
from metaproc.engine.preflight import run_preflight
from metaproc.engine.process_scope import expand_process_vars, is_dep_ref
from metaproc.engine.repeat import (
    DecisionStamp,
    bind_composite_pass,
    composite_evidence,
    decision_path,
    decision_stamp,
    format_repeat_summary,
    outputs_match,
    preservation_stamps,
    preserved_digests,
    repeat_decision,
    repeat_finished,
    repeat_step_variables,
    resumable_repeat,
    run_repeated,
    validate_repeat_outputs,
)
from metaproc.engine.resource_finalization import finalize_run_resources
from metaproc.engine.resource_sampling import (
    record_code_usage,
    run_sampled_step_command,
    sample_step_resources,
)
from metaproc.engine.resource_snapshot import build_resource_run_snapshot
from metaproc.engine.retry import (
    FailureClass,
    RetryVerdict,
    agent_reported_success,
    append_output_failure_feedback,
    classify_error,
    classify_failure,
    classify_output_failures,
    compute_backoff,
    extract_log_error,
    is_rate_quota,
    is_transient_failure,
    max_retries_for,
    retry_backoff_s,
)
from metaproc.engine.runtime import prepare_step, resolve_batch_size, validate_step_inputs_exist
from metaproc.engine.schema_conform import conform_declared_outputs
from metaproc.engine.spend_cap import (
    DispatchStop,
    DispatchStopped,
    MappedDispatch,
    SpendCeiling,
    SpendLedger,
    check_repeat_spend_cap,
    check_worst_case,
)
from metaproc.engine.validation import (
    repair_declared_outputs,
    validate_item_outputs,
    validate_item_outputs_detailed,
    validate_mapped_composite_reuse_policies,
)
from metaproc.engine.write_boundary import (
    WriteTarget,
    capture_repo_snapshot,
    collect_write_targets,
    filter_boundary_violations,
    repo_changes_since,
)
from metaproc.errors import AttemptTerminalConflictError, CLIError, ValidationError
from metaproc.io import from_yaml_string, read_yaml_file, to_yaml_string
from metaproc.io.digests import file_sha256
from metaproc.io.orchestrator_lease import (
    LeaseHeartbeat,
    LeaseLostError,
    acquire_lease,
    release_lease,
)
from metaproc.io.overrides import (
    OverridesDocument,
    is_step_overridden,
    is_step_satisfied_universally,
    overrides_for_step,
    read_overrides,
)
from metaproc.io.state_io import (
    compute_item_dir,
    end_status_attempt_at,
    invalidate_manual_ack_at,
    mark_completed_at,
    mark_deferred_at,
    mark_failed_at,
    mark_failed_synthetic_at,
    mark_running_at,
    read_manual_ack_at,
    read_repeat_at,
    read_result_at,
    read_run_plan,
    read_status_at,
    read_task_attempt_at,
    reconcile_stale_running,
    validate_task_status_identity_at,
    write_attempt_at,
    write_input_bindings,
    write_result_at,
    write_run_plan,
)
from metaproc.logutil.compaction import try_compact_log
from metaproc.models.authored import IOSpec, ProcessSpec, ProcessStep, RetryPolicy, StepContext
from metaproc.models.execution_profile import (
    REMOVED_EXECUTION_PROFILES,
    ExecutionProfile,
    recorded_execution_profiles,
    removed_profile_note,
)
from metaproc.models.lane import ExecutionLane, derive_lane_id
from metaproc.models.plan import Plan, ResolvedStep, RunPlanSnapshot, RunPlanStep
from metaproc.models.resource_budget import FinalizationState
from metaproc.models.resource_snapshot import ResourceRunSnapshot
from metaproc.models.runtime import (
    AttemptDisposition,
    AttemptRecord,
    InputBinding,
    InputBindingsRecord,
    ItemInputDigests,
    OutputFailure,
    ResultRecord,
    StatusRecord,
)
from metaproc.paths import (
    COLLECTED_INPUTS_FILE,
    LOGS_DIR,
    MANUAL_ACK_FILE,
    RUN_LAYOUT_VERSION,
    RUN_PLAN_FILE,
    STATE_DIR,
    STATUS_FILE,
)
from metaproc.paths import STATE_DIR as _STATE_DIR
from metaproc.paths import TASKS_SUBDIR as _TASKS_SUBDIR
from metaproc.runpool.backend import LocalBackend, PreparedLaunch, launch_and_supervise
from metaproc.runpool.events import EventLogger
from metaproc.runpool.kill import install_subprocess_reaper_signal_handlers
from metaproc.runpool.pool import (
    ProcessConfig,
    RunPool,
    RunPoolConfig,
    resolve_estimated_process_rss_bytes,
    resolve_host_max_concurrency,
    resolve_initial_memory_budget_fraction,
)
from metaproc.runpool.process_events import ProcessEventLogger
from metaproc.runpool.registry import get_backend
from metaproc.runpool.scalar_admission import (
    SCALAR_ACQUIRE_TIMEOUT_S,
    SCALAR_DEFAULT_HOST_LIMIT,
    admitted_launch,
)
from metaproc.settings import POOL_MAX_CONCURRENCY
from metaproc.utils.log_config import configure_logging
from metaproc.viz_loader import (
    PlanBundleLaunch,
    load_plan_bundle,
    validate_static_composite_specs,
)

log = logging.getLogger(__name__)

MANUAL_ACK_TIMEOUT_S = 24 * 3600
MANUAL_ACK_HEARTBEAT_S = 15 * 60
_MIN_SYNC_EXECUTOR_WORKERS = 32
_DEFAULT_MAPPED_SCOPE_CONCURRENCY = 32
_UNREADABLE_RECORD_DETAIL_WIDTH = 160
"""Columns of the read error an unreadable-record progress line quotes before it
shortens the rest to `` ...``."""


def _sync_executor_worker_count(max_concurrency: int | None) -> int:
    """Size supervision capacity so it never floors an explicit leaf ceiling."""
    return max(_MIN_SYNC_EXECUTOR_WORKERS, max_concurrency or 0)


def _mapped_scope_concurrency(max_concurrency: int | None) -> int:
    """How many item scopes of one mapped composite may be open at once.

    A scope holds no admission capacity of its own; its leaves acquire the run's, so
    the run's ceiling already bounds the work in flight. A fixed scope limit below that
    ceiling would keep the pool from ever filling, so scopes follow the ceiling, with
    `_DEFAULT_MAPPED_SCOPE_CONCURRENCY` as the floor for small or unset ceilings.
    """
    return max(_DEFAULT_MAPPED_SCOPE_CONCURRENCY, max_concurrency or 0)


@dataclasses.dataclass(frozen=True, slots=True)
class RunPoolResources:
    """The values a run-owned RunPool is sized from, as one execution profile resolves them.

    Each is the value the pool would use, so a `max_concurrency_hint` at or above the
    command-line ceiling and an explicit `host_max_concurrency` equal to the default
    compare equal to leaving them unset.
    """

    max_concurrency: int
    """The pool ceiling: `--max-concurrency` or the default maximum, lowered by the hint."""
    max_concurrency_hint: int | None
    host_max_concurrency: int
    """The host-slot limit: `host_max_concurrency` or the pool ceiling, lowered by
    `METAPROC_HOST_MAX_LOCAL_AGENTS`."""
    estimated_process_rss_bytes: int
    initial_memory_budget_fraction: float

    @classmethod
    def resolve(cls, resource_config: Mapping[str, object], *, ceiling: int) -> RunPoolResources:
        """Resolve one profile's resources under the run's command-line *ceiling*."""
        raw_hint = resource_config.get("max_concurrency_hint")
        hint = int(str(raw_hint)) if raw_hint is not None else None
        max_concurrency = min(ceiling, hint) if hint is not None else ceiling
        return cls(
            max_concurrency=max_concurrency,
            max_concurrency_hint=hint,
            host_max_concurrency=resolve_host_max_concurrency(
                resource_config, default=max_concurrency
            ),
            estimated_process_rss_bytes=resolve_estimated_process_rss_bytes(resource_config),
            initial_memory_budget_fraction=resolve_initial_memory_budget_fraction(resource_config),
        )

    def differences(self, other: RunPoolResources) -> list[tuple[str, object, object]]:
        """Return ``(field, own value, other value)`` for each pool-sizing value that differs.

        The raw hint is recorded for status only; its effect is `max_concurrency`.
        """
        return [
            (field.name, getattr(self, field.name), getattr(other, field.name))
            for field in dataclasses.fields(self)
            if field.name != "max_concurrency_hint"
            and getattr(self, field.name) != getattr(other, field.name)
        ]


@dataclasses.dataclass(slots=True)
class RunPoolOwner:
    """Lazily construct and close the one adaptive process pool for a run.

    The first agent leaf sizes the pool from its execution profile's resources. Each
    later profile joins as another status lane when its `RunPoolResources` resolve
    equal to the sizing profile's, and is refused when they differ: the pool sizes its
    startup concurrency, ceiling, and host-slot limit once and has no per-lane resource
    accounting.
    """

    run_dir: Path
    backend_name: str
    max_concurrency: int | None
    initial_concurrency: int | None
    pool: RunPool | None = None
    sizing_profile: str | None = None
    provisional_code_policy: bool = False
    sizing_resources: RunPoolResources | None = None
    lane_profiles: set[str] = dataclasses.field(default_factory=set)

    def get_pool(
        self,
        *,
        resource_config: Mapping[str, object],
        execution_profile: str,
        code_only: bool = False,
    ) -> RunPool:
        """Return the run pool with ``execution_profile`` registered as one of its lanes."""
        if self.pool is not None and code_only:
            return self.pool
        if self.pool is not None and execution_profile in self.lane_profiles:
            return self.pool

        resources = RunPoolResources.resolve(
            resource_config, ceiling=self.max_concurrency or POOL_MAX_CONCURRENCY
        )
        if self.pool is not None and not self.provisional_code_policy:
            differences = (
                self.sizing_resources.differences(resources)
                if self.sizing_resources is not None
                else []
            )
            if differences:
                detail = "; ".join(
                    f"{name} {sized!r} for {self.sizing_profile!r}, "
                    f"{requested!r} for {execution_profile!r}"
                    for name, sized, requested in differences
                )
                raise CLIError(
                    f"execution profile {execution_profile!r} cannot share the run-owned "
                    f"RunPool sized from {self.sizing_profile!r}: {detail}. A run-owned "
                    "RunPool serves several execution profiles only when they resolve "
                    "equal max_concurrency (the run's ceiling lowered by "
                    "max_concurrency_hint), host_max_concurrency, "
                    "estimated_process_rss_bytes, and initial_memory_budget_fraction, "
                    "because it sizes startup concurrency, its ceiling, and its host-slot "
                    "limit once and has no per-lane resource accounting. Align those "
                    "resources across the profiles, or run these steps in separate runs."
                )
            self.pool.register_lane(
                ExecutionLane(lane_id=execution_profile, execution_profile=execution_profile)
            )
            self.lane_profiles.add(execution_profile)
            return self.pool

        config = RunPoolConfig(
            max_concurrency=resources.max_concurrency,
            initial_concurrency=self.initial_concurrency or 0,
            min_concurrency=1,
            estimated_process_rss_bytes=resources.estimated_process_rss_bytes,
            initial_memory_budget_fraction=resources.initial_memory_budget_fraction,
            state_dir=paths_mod.run_state_dir(self.run_dir),
            logs_dir=paths_mod.runpool_logs_dir(self.run_dir),
            # Agents acquire the shared adaptive permit inside this pool; code
            # handlers use admit_code on that same controller.
            external_semaphore=None,
            # A leaf takes its host slot here, once the pool admits its process, so slots
            # count running agents rather than leaves queued behind adaptive capacity or
            # a hinted ceiling, and each lease records its child. Like the scalar gate, it
            # waits at most a minute and then launches without a slot.
            host_admission_enabled=True,
            host_admission_limit=resources.host_max_concurrency,
            host_admission_acquire_timeout_s=SCALAR_ACQUIRE_TIMEOUT_S,
            host_admission_fail_open=True,
            execution_profile=execution_profile,
            cli_max_concurrency=self.max_concurrency,
            profile_max_concurrency_hint=resources.max_concurrency_hint,
        )
        if self.pool is None:
            self.pool = RunPool(config, backend=get_backend(self.backend_name))
        else:
            self.pool.configure_first_process_profile(config)
        self.provisional_code_policy = code_only
        self.sizing_profile = execution_profile
        self.sizing_resources = resources
        self.lane_profiles = set() if code_only else {execution_profile}
        return self.pool

    async def close(self, *, immediate: bool = False, skip_status_write: bool = False) -> None:
        """Drain every submission before the parent run releases its lease."""
        if self.pool is not None:
            if skip_status_write:
                self.pool.suppress_status_writes()
            await self.pool.shutdown(timeout_s=0.0 if immediate else None)


_ACTIVE_COMPOSITE_PATHS: ContextVar[tuple[Path, ...]] = ContextVar(
    "_ACTIVE_COMPOSITE_PATHS", default=()
)


@contextmanager
def _track_composite_path(process_path: Path) -> Generator[None]:
    """Push *process_path* onto the task-local active composite ancestor stack."""
    canonical = process_path.resolve()
    token = _ACTIVE_COMPOSITE_PATHS.set((*_ACTIVE_COMPOSITE_PATHS.get(), canonical))
    try:
        yield
    finally:
        _ACTIVE_COMPOSITE_PATHS.reset(token)


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class _PlanningProfiles:
    """Child planning also runs before an executor exists, to check omitted ancestors."""

    profile_files: tuple[Path, ...]
    recorded_profiles: Mapping[str, ExecutionProfile] = dataclasses.field(
        default_factory=dict[str, ExecutionProfile]
    )
    namespace_default_models: Mapping[str, str] | None = None
    profile_model_overrides: Mapping[str, str] = dataclasses.field(default_factory=dict[str, str])
    mapped_composite_ancestor: tuple[Literal["mapped", "repeated"], str, str] | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class RunExecutionContext(_PlanningProfiles):
    """Run-owned policy and execution references shared by every scope.

    `cancellation_event` reflects cooperative asyncio cancellation, including the first
    SIGINT translated by ``asyncio.Runner``. SIGTERM retains the hard process-tree reaper
    for externally terminated orchestrators.
    """

    backend_name: str
    max_concurrency: int | None
    initial_concurrency: int | None
    num_workers: int
    machine_type: str
    spot: bool
    skip_steps: frozenset[str]
    force: bool
    only_scope_step: tuple[str, ...] | None
    only_scope_steps: tuple[tuple[str, ...], ...]
    scope_through_target: bool
    continue_on_error: bool
    continue_on_step_failure: bool
    pool_dispatch_template: PoolDispatchConfig | None
    auth_flags: AuthPoolFlags
    preflight_quota_guard: str
    leaf_semaphore: asyncio.Semaphore | None
    cancellation_event: asyncio.Event
    sync_executor: ThreadPoolExecutor
    run_pool_owner: RunPoolOwner | None
    spend_ledger: SpendLedger | None = None
    finish_pass_only: bool = False
    collected_input_paths: frozenset[str] = frozenset()
    lease_lost_event: threading.Event = dataclasses.field(default_factory=threading.Event)

    @classmethod
    def create(
        cls,
        *,
        backend_name: str = "local",
        max_concurrency: int | None,
        initial_concurrency: int | None = None,
        num_workers: int = 1,
        machine_type: str = "",
        spot: bool = False,
        profile_files: Sequence[Path] = (),
        skip_steps: set[str] | frozenset[str] = frozenset(),
        force: bool = False,
        only_scope_step: tuple[str, ...] | None = None,
        only_scope_steps: tuple[tuple[str, ...], ...] = (),
        scope_through_target: bool = False,
        continue_on_error: bool = True,
        continue_on_step_failure: bool = False,
        pool_dispatch_template: PoolDispatchConfig | None = None,
        auth_flags: AuthPoolFlags = AuthPoolFlags(),
        preflight_quota_guard: str = "warn",
        run_dir: Path | None = None,
        enable_run_pool: bool = False,
        spend_ledger: SpendLedger | None = None,
        recorded_profiles: Mapping[str, ExecutionProfile] | None = None,
        namespace_default_models: Mapping[str, str] | None = None,
        profile_model_overrides: Mapping[str, str] | None = None,
    ) -> RunExecutionContext:
        """Create the references that must remain identical through recursion."""
        if max_concurrency is not None and max_concurrency < 1:
            raise CLIError("max_concurrency must be at least 1")
        leaf_semaphore = asyncio.Semaphore(max_concurrency) if max_concurrency is not None else None
        return cls(
            backend_name=backend_name,
            max_concurrency=max_concurrency,
            initial_concurrency=initial_concurrency,
            num_workers=num_workers,
            machine_type=machine_type,
            spot=spot,
            profile_files=tuple(profile_files),
            skip_steps=frozenset(skip_steps),
            force=force,
            only_scope_step=only_scope_step,
            only_scope_steps=only_scope_steps,
            scope_through_target=scope_through_target,
            continue_on_error=continue_on_error,
            continue_on_step_failure=continue_on_step_failure,
            pool_dispatch_template=pool_dispatch_template,
            auth_flags=auth_flags,
            preflight_quota_guard=preflight_quota_guard,
            leaf_semaphore=leaf_semaphore,
            cancellation_event=asyncio.Event(),
            sync_executor=ThreadPoolExecutor(
                max_workers=_sync_executor_worker_count(max_concurrency),
                thread_name_prefix="metaproc-run",
            ),
            run_pool_owner=(
                RunPoolOwner(
                    run_dir=run_dir,
                    backend_name=backend_name,
                    max_concurrency=max_concurrency,
                    initial_concurrency=initial_concurrency,
                )
                if enable_run_pool and run_dir is not None
                else None
            ),
            spend_ledger=spend_ledger,
            recorded_profiles=dict(recorded_profiles or {}),
            namespace_default_models=namespace_default_models,
            profile_model_overrides=dict(profile_model_overrides or {}),
        )

    def agent_pool(
        self,
        *,
        resource_config: Mapping[str, object],
        execution_profile: str,
    ) -> RunPool | None:
        """Return the run-owned pool when this command enabled process pooling."""
        if self.run_pool_owner is None:
            return None
        return self.run_pool_owner.get_pool(
            resource_config=resource_config,
            execution_profile=execution_profile,
        )

    def close(self) -> None:
        """Drain started synchronous work before the run releases its lease."""
        self.sync_executor.shutdown(wait=True, cancel_futures=True)

    async def aclose(self) -> None:
        """Drain the adaptive pool, then the run-owned synchronous executor."""
        lease_lost = self.lease_lost_event.is_set()
        try:
            if self.run_pool_owner is not None:
                await self.run_pool_owner.close(
                    immediate=lease_lost,
                    skip_status_write=lease_lost,
                )
        finally:
            self.close()


@dataclasses.dataclass(frozen=True, slots=True)
class ScopeIdentity:
    """The path and durable identity assigned when entering a process scope."""

    record_id: str
    path_id: str
    scope_path: tuple[str, ...]
    run_dir: Path

    @classmethod
    def child(
        cls,
        *,
        parent_record_id: str,
        parent_path_id: str,
        parent_scope_path: tuple[str, ...],
        parent_run_dir: Path,
        components: tuple[str, ...],
    ) -> ScopeIdentity:
        """Derive every child identity field from the same path components."""
        return cls(
            record_id="/".join((parent_record_id, *components)),
            path_id="/".join((parent_path_id, *components)),
            scope_path=(*parent_scope_path, *components),
            run_dir=parent_run_dir.joinpath(*components),
        )

    def bind_variables(self, variables: dict[str, str]) -> dict[str, str]:
        """Bind flat and framework run placeholders to this scope."""
        bound = dict(variables)
        bound["RUN_ID"] = self.path_id
        bound["run.id"] = self.path_id
        bound["run.dir"] = str(self.run_dir.resolve())
        return bound


@dataclasses.dataclass(frozen=True, slots=True)
class _PreparedCompositeScope:
    """Resolved child process inputs, plan, and identity for one composite scope."""

    spec: ProcessSpec
    process_path: Path
    process_dir: Path
    plan: Plan
    variables: dict[str, str]
    identity: ScopeIdentity
    execution_profile: str | None
    """The profile override the child scope plans its own children and agent leaves with."""


def _composite_scope_execution_profile(
    step_def: ProcessStep,
    target: ResolvedStep,
    scope_execution_profile: str | None,
) -> tuple[str | None, bool]:
    """Return the profile override for a composite step's child scope, and whether it is pinned.

    A composite step that declares `execution_profile:` runs its whole subtree on that
    profile, in place of the one its own scope runs on. Without a pin the child inherits
    the enclosing scope's override: the launch `--variant` at the root, or the nearest
    pinned ancestor below it. Step-level pins inside the subtree still win for their steps.
    """
    if not step_def.execution_profile:
        return scope_execution_profile, False
    return target.execution_profile or step_def.execution_profile, True


async def _run_sync[SyncResult](
    execution_context: RunExecutionContext | None,
    function: Callable[[], SyncResult],
    *,
    on_cancelled_result: Callable[[SyncResult], object] | None = None,
) -> SyncResult:
    """Run synchronous work and retain its ownership through cancellation."""
    loop = asyncio.get_running_loop()
    executor = execution_context.sync_executor if execution_context is not None else None
    future = loop.run_in_executor(executor, function)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError as cancelled:
        if execution_context is not None:
            execution_context.cancellation_event.set()
        try:
            while not future.done():
                try:
                    await asyncio.shield(future)
                except asyncio.CancelledError:
                    continue
            result = future.result()
        except BaseException as cleanup_exc:
            log.exception(
                "Run-owned synchronous work failed while cancellation was draining",
            )
            raise cancelled from cleanup_exc

        if on_cancelled_result is not None:
            cleanup = loop.run_in_executor(
                executor,
                partial(on_cancelled_result, result),
            )
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            try:
                cleanup.result()
            except BaseException as cleanup_exc:
                log.exception(
                    "Run-owned cancellation cleanup failed while draining",
                )
                raise cancelled from cleanup_exc
        raise cancelled


@asynccontextmanager
async def _leaf_slot(
    execution_context: RunExecutionContext | None,
    target: ResolvedStep | None = None,
) -> AsyncGenerator[None]:
    """Admit code through the shared controller, with a fixed remote fallback."""
    if execution_context is None:
        yield
        return
    if execution_context.run_pool_owner is not None:
        pool = execution_context.run_pool_owner.get_pool(
            # Agent profile hints never governed code handlers. Bootstrap from the
            # run envelope; explicit code fan-out limits remain at the step gate.
            resource_config={},
            execution_profile=(target.execution_profile if target is not None else None) or "code",
            code_only=True,
        )
        async with pool.admit_code():
            yield
        return
    semaphore = execution_context.leaf_semaphore
    if semaphore is None:
        yield
        return
    async with semaphore:
        yield


# ── Helpers ──────────────────────────────────────────────────────


def _parse_duration(value: str) -> int:
    """Parse a duration string like '8h', '3600s', or '2h30m' into seconds."""

    if value.isdigit():
        return int(value)

    total = 0
    for match in re.finditer(r"(\d+)\s*(h|m|s)", value, re.IGNORECASE):
        num = int(match.group(1))
        unit = match.group(2).lower()
        if unit == "h":
            total += num * 3600
        elif unit == "m":
            total += num * 60
        elif unit == "s":
            total += num
    if total == 0:
        raise CLIError(f"Invalid duration: '{value}'. Use formats like '8h', '3600s', or '2h30m'.")
    return total


def _format_boundary_paths(
    violations: list[Path],
    *,
    base_dir: Path | None,
) -> str:
    formatted: list[str] = []
    for violation in violations:
        if base_dir is not None:
            try:
                formatted.append(str(violation.relative_to(base_dir)))
                continue
            except ValueError:
                pass
        formatted.append(str(violation))
    return ", ".join(formatted)


def _dedupe_write_targets(targets: list[WriteTarget]) -> list[WriteTarget]:
    deduped: list[WriteTarget] = []
    seen: set[tuple[Path, str]] = set()
    for target in targets:
        key = (target.path, target.kind)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(target)
    return deduped


def _step_concurrency_targets(
    *,
    target: ResolvedStep,
    step_def: ProcessStep,
    variables: dict[str, str],
    run_dir: Path,
) -> list[WriteTarget]:
    """Approximate a step's write surface for peer-boundary filtering.

    These peer targets are intentionally broader than a step's own strict
    boundary so concurrent sibling steps in the same topological level do not
    false-trigger each other's repo snapshots.
    """
    targets = collect_write_targets(
        step_def,
        target.outputs,
        variables,
        step_scope=target.fan_out is not None,
    )
    targets.append(
        WriteTarget(
            _resolve_step_item_dir(run_dir, target.step_id, target.outputs, variables),
            "tree",
        )
    )
    return _dedupe_write_targets(targets)


# ── Process-level status model ────────────────────────────────────


def _now_iso() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S")


StepState = str  # pending | running | completed | failed | cancelled | skipped | blocked


def _write_process_status(
    run_dir: Path,
    process_name: str,
    step_states: dict[str, dict[str, Any]],
    started_at: str,
    *,
    active_step_ids: set[str] | None = None,
    selected_scope_step: tuple[str, ...] | None = None,
    selected_scope_steps: tuple[tuple[str, ...], ...] = (),
    selected_scope_mode: str | None = None,
    clear_selected_scope_step: bool = False,
) -> Path:
    """Write derived process-status.yaml to {run_dir}/.state/."""
    state_dir = run_dir / STATE_DIR
    target = state_dir / "process-status.yaml"

    data: dict[str, Any] = {
        "process": process_name,
        "started_at": started_at,
        "steps": step_states,
    }
    if selected_scope_step is not None:
        data["selected_scope_step"] = "/".join(selected_scope_step)
        data["selected_scope_mode"] = selected_scope_mode or "downstream"
        if selected_scope_steps:
            data["selected_scope_steps"] = ["/".join(path) for path in selected_scope_steps]
    elif not clear_selected_scope_step:
        # A later --only/--from invocation cannot certify work left outside its
        # selected plan. Keep even an invalid marker so every reader fails closed
        # until an unrestricted successful evaluation replaces it.
        prior = _read_process_status_yaml(run_dir)
        if isinstance(prior, dict) and "selected_scope_step" in prior:
            # The YAML writer drops None values. Normalize a null marker to an
            # invalid retained value instead of silently restoring authority.
            prior_marker = prior["selected_scope_step"]
            data["selected_scope_step"] = "" if prior_marker is None else prior_marker
            if "selected_scope_steps" in prior:
                data["selected_scope_steps"] = prior["selected_scope_steps"]
            if "selected_scope_mode" in prior:
                # Preserve even malformed evidence while the scoped marker remains.
                prior_mode = prior["selected_scope_mode"]
                data["selected_scope_mode"] = "" if prior_mode is None else prior_mode

    # Determine overall state
    states = {
        state.get("state", "pending")
        for step_id, state in step_states.items()
        if active_step_ids is None or step_id in active_step_ids
    }
    if "running" in states:
        data["state"] = "running"
    elif "failed" in states:
        data["state"] = "failed"
        # A spend cap or breaker stop keeps the state `failed`, which every reader
        # already treats as unfinished and resumable; `stopped` says why and with
        # which numbers, so `metaproc status` can tell it apart from a crash.
        stops = [
            state["stopped"]
            for step_id, state in step_states.items()
            if (active_step_ids is None or step_id in active_step_ids)
            and state.get("state") == "failed"
            and isinstance(state.get("stopped"), dict)
        ]
        if stops:
            data["stopped"] = stops
    elif "cancelled" in states:
        data["state"] = "cancelled"
        data["completed_at"] = _now_iso()
    elif all(s in ("completed", "skipped") for s in states):
        data["state"] = "completed"
        data["completed_at"] = _now_iso()
    else:
        data["state"] = "running"

    atomic_write_text(target, to_yaml_string(data), make_parents=True)
    return target


# ── Run config (identity + resume validation) ────────────────────


def _get_git_sha() -> str:
    """Return the short git commit SHA of HEAD, or empty string on failure."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except FileNotFoundError, subprocess.TimeoutExpired:
        pass
    return ""


@dataclasses.dataclass(frozen=True, slots=True)
class _LaunchConfig:
    """The ``run-config.yaml`` fields the first write derives from a launch.

    ``_write_run_config`` records them when it creates a run. A resume passes the values
    it runs with to ``_apply_resume_config_changes``, which compares every field with the
    record, records each difference, and rewrites the fields that differ, so the config
    describes the launch the run last ran with: ``metaproc status`` rebuilds the plan
    from it, the operations summary reports its variant and profiles, and the next
    resume compares against it. An empty value is absent, as the first write omits it.
    """

    variables: Mapping[str, str]
    step_variants: Mapping[str, str]
    variant: str | None
    execution_profile: str | None
    artifact_namespace: str | None
    resolved_profiles: list[dict[str, object]]
    backend: str
    git_sha: str
    max_spend_usd: float | None = None
    default_models: Mapping[str, str] = dataclasses.field(default_factory=dict[str, str])
    profile_model_overrides: Mapping[str, str] = dataclasses.field(default_factory=dict[str, str])


_LAUNCH_CONFIG_FIELDS: tuple[str, ...] = tuple(
    field.name for field in dataclasses.fields(_LaunchConfig)
)
"""The launch-config fields of ``run-config.yaml``, which a resume compares, records, and
rewrites; ``_LaunchConfig`` declares them."""

_KEYED_LAUNCH_CONFIG_FIELDS = frozenset(
    {"variables", "step_variants", "default_models", "profile_model_overrides"}
)
"""The launch-config mappings compared key by key, as ``<field>.<KEY>``; every other
field is compared whole.

``default_models`` maps each adapter that runs a root agent step with no ``model`` to
the default model that step resolves to (``_plan_default_models``), so a default a later
release moves is recorded, and warned about, as ``default_models.<ADAPTER>``.

``profile_model_overrides`` maps each repaired profile to its operator-selected model.
"""

type _LaunchConfigValue = str | list[dict[str, object]] | dict[str, object] | None
"""One launch-config value as the run records it, ``None`` when absent.

``resolved_profiles`` is a list of profile mappings, an ``input_bindings.<NAME>`` value
is one ``InputBinding`` as a mapping (``{on_change, value}``), and every other value is
a string.
"""

type _LaunchConfigChanges = dict[str, tuple[_LaunchConfigValue, _LaunchConfigValue]]
"""What one resume changed in the launch config: ``field -> (recorded, current)``.

``None`` marks an absent side. A change to one of the ``_KEYED_LAUNCH_CONFIG_FIELDS`` is
named ``variables.<NAME>``, ``step_variants.<STEP>``, or ``default_models.<ADAPTER>``, a
change to any other
``_LAUNCH_CONFIG_FIELDS`` entry by the field itself, and a binding the resume adopts or
releases (``engine.input_bindings``) ``input_bindings.<NAME>``. The mapping is sorted by
field. A changed ``run_dir``, and a changed value of an input the process binds
``on_change: new_run``, are never one: ``_read_resumable_run_config`` refuses both.
"""


@dataclasses.dataclass(frozen=True, slots=True)
class _RunConfigWrite:
    """The ``run-config.yaml`` that ``_write_run_config`` wrote or validated a resume against.

    ``resumed`` is true when the config already existed, so the launch is a resume whose
    changes ``_apply_resume_config_changes`` finds and records once the orchestrator
    lease is held.
    """

    path: Path
    resumed: bool


def _write_run_config(  # noqa: PLR0913
    run_dir: Path,
    *,
    process_name: str,
    process_path: Path,
    run_id: str,
    variables: dict[str, str],
    backend: str,
    variant: str | None,
    execution_profile: str | None = None,
    artifact_namespace: str | None = None,
    resolved_profiles: list[dict[str, object]] | None = None,
    auth_flags: AuthPoolFlags | None = None,
    max_concurrency: int | None = None,
    resource_snapshot: ResourceRunSnapshot | None = None,
    step_variants: Mapping[str, str] | None = None,
    git_sha: str | None = None,
    spec: ProcessSpec | None = None,
    max_spend_usd: float | None = None,
    default_models: Mapping[str, str] | None = None,
    profile_model_overrides: Mapping[str, str] | None = None,
) -> _RunConfigWrite:
    """Write run-config.yaml at run creation time; validate a resume against it.

    Schema v2 adds an ``auth:`` block
    capturing the dispatch's auth-pool configuration and a
    ``concurrency:`` block capturing the operator's max-concurrency
    intent.

    The first write records the launch-config fields (``_LaunchConfig``) with the rest of
    the run's creation record, which includes ``namespace_default_models``: the adapter
    defaults the run's derived artifact namespaces compare against for its whole life
    (``derive_variant``), so a default a later release moves does not rename them. *git_sha* is the launch checkout's; ``None`` reads it here.
    It also binds the root scope's ``on_change: new_run`` inputs, when *spec* declares
    any, by writing ``input-bindings.yaml`` beside the config
    (``engine.input_bindings``); *spec* absent means a process declaring none.

    On resume this function writes nothing. It reads the recorded config
    (``_read_resumable_run_config``) only to refuse early, before auth preflight and the
    ancestor check, a resume that cannot continue: a corrupt config or bindings record,
    a process name other than the recorded one, since every task record carries
    ``<process>/<RUN_ID>`` as its run identity, a run directory other than the recorded
    one, since result records are anchored to it, or a value other than the recorded one
    for an input the root scope binds. ``_apply_resume_config_changes`` checks again and
    compares the launch config once ``run_process_command`` holds the orchestrator
    lease, and records what it finds there, because only under the lease is this resume
    the config's single writer. A launch refused before then, by the ``--from``/``--only``
    ancestor check or by another orchestrator's live lease, therefore never touches the
    config or the event log of a run that may still be executing. What re-runs is
    decided by step fingerprints, not here.

    Returns the config path and whether it already existed.
    """
    config_path = paths_mod.run_config_file(run_dir)
    if config_path.exists():
        _read_resumable_run_config(
            config_path,
            process_name=process_name,
            run_dir=run_dir,
            spec=spec,
            variables=variables,
        )
        return _RunConfigWrite(path=config_path, resumed=True)

    # Persist process_spec as an absolute path so consumers like
    # `metaproc status --steps` can rebuild the plan regardless of which
    # cwd they run from. A relative string would resolve against the
    # status command's cwd, not the launch cwd, and silently degrade to
    # "no plan available".
    data: dict[str, object] = {
        "metaproc_layout": RUN_LAYOUT_VERSION,
        "process": process_name,
        "process_spec": str(process_path.resolve()),
        "run_id": run_id,
        "run_dir": str(run_dir),
        "variables": variables,
        "backend": backend,
        "created_at": _now_iso(),
        "git_sha": _get_git_sha() if git_sha is None else git_sha,
    }
    if variant:
        data["variant"] = variant
    if execution_profile:
        data["execution_profile"] = execution_profile
    if artifact_namespace:
        data["artifact_namespace"] = artifact_namespace
    if resolved_profiles:
        data["resolved_profiles"] = resolved_profiles
    if step_variants:
        data["step_variants"] = dict(sorted(step_variants.items()))
    if default_models:
        data["default_models"] = dict(sorted(default_models.items()))
    if profile_model_overrides:
        data["profile_model_overrides"] = dict(sorted(profile_model_overrides.items()))
    data["namespace_default_models"] = current_default_models()
    if auth_flags is not None and auth_flags.is_pool_dispatch_enabled():
        data["auth"] = _serialize_auth_flags(auth_flags)
    if max_concurrency is not None:
        # Both fields are the same on first write; concurrency_adjust
        # events in the runpool event stream track in-flight scaling.
        data["concurrency"] = {
            "initial": int(max_concurrency),
            "effective": int(max_concurrency),
        }
    if max_spend_usd is not None:
        data["max_spend_usd"] = float(max_spend_usd)
    if resource_snapshot is not None:
        data["resources"] = resource_snapshot.model_dump(mode="json", by_alias=True)

    atomic_write_text(config_path, to_yaml_string(data), make_parents=True)
    log.info("Wrote run-config.yaml: %s", config_path)
    bindings = declared_input_bindings(spec, variables) if spec is not None else {}
    if bindings:
        write_input_bindings(
            run_dir,
            InputBindingsRecord(run_id=f"{process_name}/{run_id}", bindings=bindings),
        )
        log.info("Bound %d input(s): %s", len(bindings), paths_mod.input_bindings_file(run_dir))
    return _RunConfigWrite(path=config_path, resumed=False)


def _apply_resume_config_changes(
    run_dir: Path,
    run_config: _RunConfigWrite,
    *,
    process_name: str,
    launch: _LaunchConfig,
    auth_flags: AuthPoolFlags | None,
    max_concurrency: int | None,
    spec: ProcessSpec | None = None,
) -> _LaunchConfigChanges:
    """Find and record what a resume changes, once it holds the orchestrator lease.

    ``_validate_run_config`` compares the launch config with ``run-config.yaml`` as it
    stands now. That result is authoritative, not the check ``_write_run_config`` made
    before the lease: between the two, another resume may have finished and rewritten
    the config, and recording changes computed against the older config would give the
    event stale old values, or, when that list came out empty, leave the config naming
    another resume's values while this one runs with its own.
    ``_record_launch_config_changes`` then logs each change and appends them as one
    ``launch_config_change`` event, ``_rewrite_launch_config`` makes the config record
    the launch config (*launch*) this resume runs with, ``_rewrite_input_bindings``
    makes ``input-bindings.yaml`` hold the bindings the resume adopted or released, and
    ``_record_resume_config_change`` appends a ``dispatch_config_change`` event for any
    auth or concurrency change. Both events go to ``.logs/dispatch-config-changes.jsonl``;
    a log this resume cannot append to raises ``CLIError`` naming it.

    ``run_process_command`` calls this immediately after ``acquire_lease`` succeeds.
    Before that point the launch can still be refused, by the ``--from``/``--only``
    ancestor check or by a live lease another orchestrator holds, and a refused launch
    must leave a run that may still be executing exactly as it found it. Under the lease
    this resume is the run's only writer. The caller releases the lease when this raises,
    without finalizing the run: a resume refused here has run nothing, so the run's
    summaries stay as the last run left them.

    Returns the launch-config changes it recorded, for the operator's warnings: empty for
    a first write (``run_config.resumed`` false) and for a resume with the recorded
    values.
    """
    if not run_config.resumed:
        return {}
    changes = _validate_run_config(
        run_config.path,
        process_name=process_name,
        run_dir=run_dir,
        launch=launch,
        spec=spec,
    )
    _record_launch_config_changes(paths_mod.run_logs_dir(run_dir), changes)
    _rewrite_launch_config(run_config.path, changes, launch=launch)
    recorded_run_id = _recorded_str(_read_run_config(run_config.path).get("run_id"))
    _rewrite_input_bindings(
        run_dir,
        changes,
        record_id=f"{process_name}/{recorded_run_id or run_dir.name}",
        scope_path=(),
    )
    # Compute and record any auth/concurrency diff for the resume timeline that
    # `metaproc auth usage` renders.
    _record_resume_config_change(
        run_config.path,
        logs_dir=paths_mod.run_logs_dir(run_dir),
        new_auth_flags=auth_flags,
        new_max_concurrency=max_concurrency,
    )
    return changes


def _publish_run_plan(
    run_dir: Path,
    *,
    run_id: str,
    scope_path: tuple[str, ...],
    plan: Plan,
    spec: ProcessSpec,
    variables: Mapping[str, str],
) -> Path:
    """Publish the minimal exact plan projection used by one runtime scope."""
    step_defs = {step.id: step for step in spec.steps}
    return write_run_plan(
        run_dir,
        RunPlanSnapshot(
            run_id=run_id,
            scope_path=list(scope_path),
            steps=[
                RunPlanStep(
                    step_id=step.step_id,
                    mode=step.mode,
                    task_shape="mapped" if step.fan_out is not None else "scalar",
                    repeated=step.repeat is not None,
                    repeat_until=step.repeat.until if step.repeat else None,
                    item_keys=_resolved_run_plan_item_keys(
                        step,
                        step_def=step_defs.get(step.step_id),
                        variables=variables,
                    ),
                    outputs=step.outputs,
                    fingerprint=fingerprint_step(step),
                )
                for step in plan.steps
            ],
        ),
    )


def _resolved_run_plan_item_keys(
    step: ResolvedStep,
    *,
    step_def: ProcessStep | None,
    variables: Mapping[str, str],
) -> list[str]:
    """Return the canonical task keys for one resolved mapped step."""
    if step.fan_out is None:
        return []
    if step_def is None or step_def.for_each is None:
        raise ValueError(f"resolved mapped step {step.step_id!r} has no authored for_each")
    item_keys: list[str] = []
    for item in step.fan_out.items:
        item_variables = dict(variables)
        item_variables.update(item)
        item_keys.append(resolve_item_key(step_def.for_each, item_variables, step.step_id))
    return item_keys


def _refresh_run_plan_item_keys(
    run_dir: Path,
    *,
    target: ResolvedStep,
    step_def: ProcessStep,
    variables: Mapping[str, str],
    item_contexts: Sequence[Mapping[str, str]],
) -> None:
    """Refresh one mapped step after its runtime source becomes available.

    ``build_plan`` can run before an upstream-produced roster exists. Runtime
    discovery is therefore the first exact authority for that step's canonical item
    keys. The single orchestrator performs this synchronous atomic replacement before
    dispatch, under its existing lease.
    """
    snapshot = read_run_plan(run_dir)
    if snapshot is None:
        return
    if target.fan_out is None:
        raise ValueError(f"cannot refresh scalar step {target.step_id!r} item keys")
    resolved_contexts = [dict(context) for context in item_contexts]
    target.fan_out.items = resolved_contexts
    item_keys = _resolved_run_plan_item_keys(
        target,
        step_def=step_def,
        variables=variables,
    )
    matched = False
    updated_steps: list[RunPlanStep] = []
    for step in snapshot.steps:
        if step.step_id == target.step_id:
            matched = True
            updated_steps.append(step.model_copy(update={"item_keys": item_keys}))
        else:
            updated_steps.append(step)
    if not matched:
        raise ValueError(
            f"run-plan snapshot for {run_dir} does not declare step {target.step_id!r}"
        )
    write_run_plan(
        run_dir,
        RunPlanSnapshot(
            run_id=snapshot.run_id,
            scope_path=snapshot.scope_path,
            steps=updated_steps,
        ),
    )


def _serialize_auth_flags(flags: AuthPoolFlags) -> dict[str, object]:
    """Render an :class:`AuthPoolFlags` as the on-disk ``auth:`` block.

    Empty-string scalar fields and empty-tuple labels are omitted so
    the YAML stays compact for the no-flag baseline.
    """
    out: dict[str, object] = {}
    if flags.auth_account:
        out["account"] = flags.auth_account
    if flags.auth_backend:
        out["backend"] = flags.auth_backend
    if flags.auth_fallback_policy:
        out["fallback_policy"] = flags.auth_fallback_policy
    if flags.auth_policy:
        out["selection_policy"] = flags.auth_policy
    if flags.auth_include_labels:
        out["include_labels"] = list(flags.auth_include_labels)
    if flags.auth_exclude_labels:
        out["exclude_labels"] = list(flags.auth_exclude_labels)
    if not flags.auth_cross_quota_group:
        out["cross_quota_group"] = False
    return out


def _preflight_plan_adapters(plan: Plan, *, active_step_ids: set[str]) -> list[str]:
    """Collect harness-CLI version-drift warnings for the adapters the active
    steps use, before any step runs.

    Adapters expose a ``preflight()`` that returns a drift message (or ``None``)
    for their pinned CLI. Surfacing this at launch turns a would-be mid-DAG
    surprise — discovered only when the first step using that adapter runs, after
    minutes of upstream work — into an immediate, prominent heads-up. It is
    deliberately **non-blocking**: a drifted CLI may behave differently from the
    pin, but stopping the run outright would get in the way of debugging, so we
    warn loudly and proceed. Returns the drift messages (empty if none).
    """
    messages: list[str] = []
    for adapter_type in dict.fromkeys(
        step.adapter.type
        for step in plan.steps
        if step.step_id in active_step_ids and step.mode == "agent"
    ):
        preflight = getattr(get_adapter(adapter_type), "preflight", None)
        if preflight is None:
            continue
        message = preflight()
        if message:
            messages.append(message)
    return messages


def _validate_backend_topology(
    spec: ProcessSpec,
    *,
    active_step_ids: set[str],
    backend_name: str,
) -> None:
    """Reject authored combinations the selected backend cannot execute."""
    if backend_name != "gcp-worker":
        return
    unsupported = [
        step.id
        for step in spec.steps
        if step.id in active_step_ids and step.mode == "composite" and step.for_each is not None
    ]
    if unsupported:
        raise CLIError(
            "mapped composite steps do not yet support gcp-worker "
            f"({', '.join(unsupported)}); run the orchestrator on one host or use "
            "agent/code fan-out for partitioned work"
        )


def _cloud_active_step_ids(
    spec: ProcessSpec, *, from_step: str | None, only_step: str | None
) -> set[str]:
    """Resolve selection from authored graph edges without a profile or namespace."""
    if from_step:
        steps = [
            ResolvedStep(
                step_id=step.id,
                mode=step.mode,
                needs=[
                    *step.needs,
                    *(
                        io.ref.partition(".")[0]
                        for io in step.inputs.values()
                        if io.ref and not is_dep_ref(io.ref)
                    ),
                ],
            )
            for step in spec.steps
        ]
        return {from_step, *downstream(steps, from_step)}
    if only_step:
        return {only_step}
    return {step.id for step in spec.steps}


def _cloud_profile_digests(repo_root: Path, profile_files: Sequence[Path]) -> dict[str, str]:
    """Identify explicit profiles by workspace path and content, in precedence order."""
    if not profile_files:
        return {}
    source = RepoSyncPayload.from_env()
    uses_clone = bool(source.repo_url and source.run_branch and not source.workspace_gcs)
    sparse_dirs = tuple(
        Path(path.strip()) for path in source.sparse_paths.split(",") if path.strip()
    )
    digests: dict[str, str] = {}
    for profile_file in profile_files:
        resolved = profile_file.resolve()
        try:
            relative = resolved.relative_to(repo_root)
        except ValueError as exc:
            raise ValidationError(
                f"--cloud profile file {str(profile_file)!r} must be inside the repository checkout"
            ) from exc
        if (
            uses_clone
            and sparse_dirs
            and not any(
                relative.is_relative_to(directory) or relative.parent in directory.parents
                for directory in sparse_dirs
            )
        ):
            raise ValidationError(
                f"--cloud profile file {relative.as_posix()!r} is outside the sparse checkout"
            )
        key = relative.as_posix()
        # Repeating a file makes its definitions win over any intervening files.
        digests.pop(key, None)
        try:
            digests[key] = file_sha256(resolved)
        except OSError as exc:
            raise ValidationError(f"could not read --cloud profile file {key!r}") from exc
    return digests


def _validate_execution_lanes(lane_ids: Sequence[str]) -> None:
    """Refuse to run multiple lanes until the runner can route per-lane adapter config."""
    if len(lane_ids) > 1:
        raise CLIError(
            "process declares a lane_matrix with multiple lanes "
            f"({len(lane_ids)}: {', '.join(lane_ids)}), but same-runpool "
            "multi-lane execution is not implemented yet. The runner would "
            "launch one task per item under the single run profile, ignoring "
            "the other lanes. For multi-lane comparisons today, compile a "
            "dispatch plan with --execution-profiles (one sibling run per "
            "lane) — see "
            "src/metaproc/docs/metaproc-design.md "
            "§ Phase 2 follow-up."
        )


def _serialize_plan_profiles(plan: Plan) -> list[dict[str, object]]:
    """Render profile-related plan metadata for run-config.yaml."""
    profiles: dict[str, dict[str, object]] = {}
    for step in plan.steps:
        if not step.execution_profile:
            continue
        profiles.setdefault(
            step.execution_profile,
            {
                "name": step.execution_profile,
                "adapter": step.adapter.type,
                "config": step.adapter.config,
            },
        )
    return [profiles[name] for name in sorted(profiles)]


def _record_resume_config_change(
    config_path: Path,
    *,
    logs_dir: Path,
    new_auth_flags: AuthPoolFlags | None,
    new_max_concurrency: int | None,
) -> None:
    """Append a ``dispatch_config_change`` event when resume changes flags.

    Reads the persisted ``auth:`` + ``concurrency:`` blocks, computes
    the diff against the new args, and appends one event per change
    to ``.logs/dispatch-config-changes.jsonl``. No-op when nothing
    changed or when the new args carry no auth/concurrency context
    (legacy callers, tests).

    Per spec § Phase 3: emit events rather than mutating the original
    run-config so the aggregator sees the full timeline.
    """
    try:
        raw = read_yaml_file(config_path)
    except Exception:  # noqa: BLE001 — best-effort; never break resume
        return
    if not isinstance(raw, dict):
        return

    new_auth = (
        _serialize_auth_flags(new_auth_flags)
        if new_auth_flags is not None and new_auth_flags.is_pool_dispatch_enabled()
        else {}
    )
    saved_auth = raw.get("auth") or {}
    if not isinstance(saved_auth, dict):
        saved_auth = {}

    changes: list[dict[str, object]] = []
    auth_diff = _diff_dicts(saved_auth, new_auth)
    if auth_diff:
        changes.append({"field": "auth", "diff": auth_diff})

    if new_max_concurrency is not None:
        saved_conc = raw.get("concurrency") or {}
        saved_initial: int | None = None
        if isinstance(saved_conc, dict):
            saved_initial_raw = saved_conc.get("initial")
            if isinstance(saved_initial_raw, (int, str)) and saved_initial_raw not in ("", None):
                saved_initial = int(saved_initial_raw)
        if saved_initial != int(new_max_concurrency):
            changes.append(
                {
                    "field": "max_concurrency",
                    "diff": {"old": saved_initial, "new": int(new_max_concurrency)},
                }
            )

    if not changes:
        return

    _append_config_change_event(
        logs_dir,
        {
            "event": "dispatch_config_change",
            "ts": _now_iso(),
            "changes": changes,
        },
    )
    log.info("Recorded dispatch_config_change: %d field(s)", len(changes))


def _append_config_change_event(logs_dir: Path, event: Mapping[str, object]) -> None:
    """Append one event to ``.logs/dispatch-config-changes.jsonl``.

    The file is an append-only timeline, so each event is appended, never published by
    replacing the file. A resume calls this under the orchestrator lease
    (``_apply_resume_config_changes``), and a log it cannot write refuses the resume as
    a ``CLIError`` that names the file, with the ``OSError`` as its cause: the event is
    the run's only record of the values a resume replaces.
    """
    target = logs_dir / paths_mod.DISPATCH_CONFIG_CHANGES_FILE
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(_json_dumps(event) + "\n")
    except OSError as exc:
        raise CLIError(
            f"Cannot record this resume's {event['event']} event: appending to {target} "
            f"failed ({type(exc).__name__}: {exc}). Make it appendable and resume again."
        ) from exc


def _record_launch_config_changes(logs_dir: Path, changes: _LaunchConfigChanges) -> None:
    """Log each launch-config change of one resume and append them as one event.

    Each change is logged at INFO (``_describe_launch_config_change``), for the run's
    log; ``run_process_command`` shows the operator each one once, as a warning. The
    ``launch_config_change`` event goes to ``.logs/dispatch-config-changes.jsonl`` beside
    the ``dispatch_config_change`` events, so one timeline shows every resume change.
    It lists ``changes: [{field, diff}]`` with the flat ``{old, new}`` diff that the
    ``max_concurrency`` change of a ``dispatch_config_change`` event uses; that event's
    ``auth`` diff is instead keyed by subfield. The event is the run directory's record
    of the values a resume replaced, because ``_rewrite_launch_config`` then makes
    ``run-config.yaml`` hold the new ones. A resume that changes nothing writes nothing.
    A log it cannot append to refuses the resume before the config is rewritten
    (``_append_config_change_event``).
    """
    if not changes:
        return
    ordered = sorted(changes.items())
    for field, (old, new) in ordered:
        log.info("%s", _describe_launch_config_change(field, old, new))
    _append_config_change_event(
        logs_dir,
        {
            "event": "launch_config_change",
            "ts": _now_iso(),
            "changes": [
                {"field": field, "diff": {"old": old, "new": new}} for field, (old, new) in ordered
            ],
        },
    )


def _describe_launch_config_change(
    field: str, old: _LaunchConfigValue, new: _LaunchConfigValue
) -> str:
    """Render one launch-config change for the resume log and the operator's warning."""
    return f"Resume changes {field}: {_describe_config_value(old)} -> {_describe_config_value(new)}"


def _describe_config_value(value: _LaunchConfigValue) -> str:
    """Render a launch-config value, marking an absent one.

    A ``resolved_profiles`` list renders as its profile names; the event carries the
    whole profiles. An input binding renders as its policy and value, ``new_run 'v'``.
    """
    if value is None:
        return "<unset>"
    if isinstance(value, list):
        return repr([str(profile.get("name")) for profile in value])
    if isinstance(value, dict):
        bound = value.get("value")
        return f"{value.get('on_change')} {describe_bound_value(None if bound is None else str(bound))}"
    return repr(value)


def _rewrite_launch_config(
    config_path: Path,
    changes: _LaunchConfigChanges,
    *,
    launch: _LaunchConfig,
) -> None:
    """Make ``run-config.yaml`` record the launch config a resume runs with.

    Only the ``_LAUNCH_CONFIG_FIELDS`` that *changes* names are replaced, each whole
    (the ``variables`` mapping, not one variable), with this resume's value from
    *launch*, so the config describes the run as it now executes and the next resume
    compares against that. Every other field keeps its creation value, the resource
    snapshot the terminal finalizer reads above all. ``_record_launch_config_changes``
    has already recorded the values replaced. A field the resume leaves empty is
    dropped, as the first write omits it.

    ``_apply_resume_config_changes`` calls this once the orchestrator lease is held,
    which is after launch validation, the ``--from``/``--only`` ancestor check, and the
    lease itself have accepted the resume. A value the run cannot accept never reaches
    the config, and a resume refused because another orchestrator is live never rewrites
    that orchestrator's config.
    """
    changed = {field.split(".", 1)[0] for field in changes} & set(_LAUNCH_CONFIG_FIELDS)
    if not changed:
        return
    data = _read_run_config(config_path)
    for field, value in _recorded_launch_config(launch).items():
        if field not in changed:
            continue
        if value is None:
            data.pop(field, None)
        else:
            data[field] = value
    atomic_write_text(config_path, to_yaml_string(data))
    log.info("Rewrote run-config.yaml with this resume's launch config: %s", config_path)


_INPUT_BINDINGS_FIELD = "input_bindings"
"""The launch-config field under which a resume's adopted and released bindings are
recorded, as ``input_bindings.<NAME>``; ``input-bindings.yaml`` holds them, not
``run-config.yaml``."""


def _input_binding_launch_changes(changes: InputBindingChanges) -> _LaunchConfigChanges:
    """Render the bindings a launch adopts and releases as launch-config changes.

    An adopted binding is ``None -> {on_change, value}`` and a released one the reverse,
    so each is visible as a change whatever value it binds, an unset one included.
    """
    launch_changes: _LaunchConfigChanges = {}
    for name, binding in changes.released.items():
        launch_changes[f"{_INPUT_BINDINGS_FIELD}.{name}"] = (binding.model_dump(mode="json"), None)
    for name, binding in changes.adopted.items():
        launch_changes[f"{_INPUT_BINDINGS_FIELD}.{name}"] = (None, binding.model_dump(mode="json"))
    return launch_changes


def _rewrite_input_bindings(
    scope_dir: Path,
    changes: _LaunchConfigChanges,
    *,
    record_id: str,
    scope_path: Sequence[str],
) -> None:
    """Make ``input-bindings.yaml`` hold the bindings a resume adopted or released.

    The ``input_bindings.<NAME>`` entries of *changes* say which: a ``None`` new side
    drops the binding, a mapping binds it. Every other binding keeps its recorded value;
    a resume that changes a bound value never reaches here. The record is rewritten
    whole, an empty one included, so a scope that released every binding still shows it
    once bound some.
    """
    bound = {
        field.split(".", 1)[1]: new
        for field, (_old, new) in changes.items()
        if field.startswith(f"{_INPUT_BINDINGS_FIELD}.")
    }
    if not bound:
        return
    bindings = _recorded_input_bindings_or_refuse(scope_dir)
    for name, new in bound.items():
        if new is None:
            bindings.pop(name, None)
        else:
            bindings[name] = InputBinding.model_validate(new)
    write_input_bindings(
        scope_dir,
        InputBindingsRecord(run_id=record_id, scope_path=list(scope_path), bindings=bindings),
    )
    log.info("Rewrote input-bindings.yaml: %s", paths_mod.input_bindings_file(scope_dir))


def _recorded_input_bindings_or_refuse(scope_dir: Path) -> dict[str, InputBinding]:
    """Return the bindings *scope_dir* records, refusing a corrupt record with CLIError."""
    try:
        return recorded_input_bindings(scope_dir)
    except (YAMLError, UnicodeDecodeError, ValueError) as exc:
        raise CLIError(
            f"Corrupt input-bindings.yaml: {paths_mod.input_bindings_file(scope_dir)}: {exc}"
        ) from exc


def _enter_scope_input_bindings(  # noqa: PLR0913
    scope_dir: Path,
    *,
    record_id: str,
    scope_path: Sequence[str],
    spec: ProcessSpec,
    variables: Mapping[str, str],
    first_entry: bool,
    launch: str,
    out: Any,
) -> None:
    """Bind a composite child scope's ``new_run`` inputs on entry, or hold it to them.

    The scope's first entry writes ``input-bindings.yaml`` when *spec* binds an input,
    before the scope's plan is published. Every later entry compares the values
    *variables* resolve with the record, before anything in the scope is written: a
    changed value refuses with ``CLIError`` (``input_binding_refusal``), which the level
    walk records as the composite step's failure; a binding the child process no longer
    declares is released and one it newly declares adopted, each recorded as a
    ``launch_config_change`` event in the scope's own ``.logs/`` and shown to the
    operator as a warning, and the record rewritten. The orchestrator holds the run's
    lease throughout, so this entry is the scope's only writer.
    """
    if first_entry:
        bindings = declared_input_bindings(spec, variables)
        if bindings:
            write_input_bindings(
                scope_dir,
                InputBindingsRecord(
                    run_id=record_id, scope_path=list(scope_path), bindings=bindings
                ),
            )
        return
    recorded = _recorded_input_bindings_or_refuse(scope_dir)
    changes = compare_input_bindings(recorded, spec, variables)
    refusal = input_binding_refusal(
        changes, spec=spec, record_path=paths_mod.input_bindings_file(scope_dir), launch=launch
    )
    if refusal:
        raise CLIError(refusal)
    if not changes.rewrites:
        return
    launch_changes = _input_binding_launch_changes(changes)
    _record_launch_config_changes(paths_mod.run_logs_dir(scope_dir), launch_changes)
    for field, (old, new) in sorted(launch_changes.items()):
        out.warning(f"{launch}: {_describe_launch_config_change(field, old, new)}")
    _rewrite_input_bindings(scope_dir, launch_changes, record_id=record_id, scope_path=scope_path)


def _diff_dicts(old: dict[str, object], new: dict[str, object]) -> dict[str, object]:
    """Return a flat ``{key: {"old": ..., "new": ...}}`` for differing keys.

    Treats missing keys as ``None`` rather than dropping them — the
    aggregator needs to know "auth_policy was unset, now round-robin"
    just as much as "auth_policy was priority-order, now round-robin".
    """
    diff: dict[str, object] = {}
    for key in sorted(set(old) | set(new)):
        a, b = old.get(key), new.get(key)
        if a != b:
            diff[key] = {"old": a, "new": b}
    return diff


def _json_dumps(value: object) -> str:
    """Single-line JSON for jsonl writers; lazy import keeps top-level lean."""

    return _json.dumps(value, default=str)


def _resume_step_variants(run_dir: Path, requested: Mapping[str, str]) -> dict[str, str]:
    """Return the ``--step-variant`` overrides a launch or resume of *run_dir* runs with.

    A run records its overrides in ``run-config.yaml``. The plan, its step fingerprints,
    and ``metaproc status`` all follow that record, so a resume that passes no overrides
    re-applies it. A resume that passes overrides runs with exactly those. When they
    differ from the record, ``_apply_resume_config_changes`` records each difference as
    a ``step_variants.<STEP>`` launch-config change and rewrites the record to the set
    the resume runs with, once the resume holds the orchestrator lease. An override the
    run cannot accept never reaches the config.
    """
    config_path = paths_mod.run_config_file(run_dir)
    if requested or not config_path.exists():
        return dict(requested)
    return recorded_step_variants(_read_run_config(config_path))


def _recorded_default_models(raw: Mapping[object, object]) -> dict[str, str] | None:
    """Return the ``default_models`` a ``run-config.yaml`` records, ``None`` when absent.

    A config written before the field existed, or by a launch with no root agent step
    that left its model unset, has none.
    """
    recorded = raw.get("default_models")
    if not isinstance(recorded, Mapping):
        return None
    return {
        str(adapter_type): str(model)
        for adapter_type, model in cast("Mapping[object, object]", recorded).items()
        if isinstance(model, str) and model
    }


# The alias tokens still drive dispatch and namespace derivation. Record the targets
# served by the pinned clients so a release that moves an alias can report the change.
# move[1] is the pre-v0.7.0 baseline (used only when an older config wrote the raw alias
# or omitted default_models); v0.7.0+ configs record the concrete prior target directly.
_DEFAULT_MODEL_ALIAS_MOVES = {
    "claude-code-cli": ("opus", "claude-opus-5", "claude-opus-5-6"),
    "pi-cli": ("sonnet", "claude-sonnet-5", "claude-sonnet-5-6"),
}


def _plan_default_models(plan: Plan) -> dict[str, str]:
    """Return the default model each root agent step that sets no ``model`` resolves to.

    Keyed by adapter type. A step that names a model, a code step, and a composite's
    children (planned per scope) contribute nothing.
    """
    defaults: dict[str, str] = {}
    for step in plan.steps:
        if step.mode != "agent" or step.adapter.config.get("model"):
            continue
        adapter = ADAPTER_REGISTRY.get(step.adapter.type)
        if adapter is None or not adapter.default_model:
            continue
        model = adapter.default_model
        move = _DEFAULT_MODEL_ALIAS_MOVES.get(step.adapter.type)
        defaults[step.adapter.type] = move[2] if move is not None and model == move[0] else model
    return dict(sorted(defaults.items()))


@dataclasses.dataclass(frozen=True, slots=True)
class _ResumePlanRecord:
    """What a resumed run's ``run-config.yaml`` records that its plan must follow.

    ``recorded_profiles`` are the removed built-in profiles the run used, rebuilt from
    their former definitions (``recorded_execution_profiles``). ``namespace_default_models``
    are the adapter defaults its derived artifact namespaces compare against
    (``recorded_namespace_default_models``). ``default_models`` is what the last launch
    resolved for steps with no model, ``None`` when the config does not record it. A
    new run has no recorded profiles and derives against the current defaults.
    """

    resumed: bool
    recorded_profiles: dict[str, ExecutionProfile]
    namespace_default_models: dict[str, str]
    default_models: dict[str, str] | None
    has_resource_snapshot: bool


def _resume_plan_record(run_dir: Path) -> _ResumePlanRecord:
    """Read the planning record of the run at *run_dir*; a new run has an empty one."""
    config_path = paths_mod.run_config_file(run_dir)
    if not config_path.exists():
        return _ResumePlanRecord(
            resumed=False,
            recorded_profiles={},
            namespace_default_models=current_default_models(),
            default_models=None,
            has_resource_snapshot=False,
        )
    raw = _read_run_config(config_path)
    return _ResumePlanRecord(
        resumed=True,
        recorded_profiles=recorded_execution_profiles(raw),
        namespace_default_models=recorded_namespace_default_models(
            raw.get("namespace_default_models")
        ),
        default_models=_recorded_default_models(raw),
        has_resource_snapshot=raw.get("resources") is not None,
    )


def _resume_plan_warnings(
    plan: Plan,
    record: _ResumePlanRecord,
    *,
    process_path: Path,
    profile_files: Sequence[Path],
    variant: str | None,
    config_overrides: Mapping[str, str] | None,
    namespace_is_explicit: bool,
) -> list[str]:
    """Return what a resume's plan follows from its record rather than the current release.

    A removed built-in profile the run used, rebuilt from its former definition, and an
    artifact namespace derived against the defaults the run was created with when the
    current defaults would derive another. Neither refuses the resume; each is said.
    """
    if not record.resumed:
        return []
    warnings: list[str] = []
    used = {step.execution_profile for step in plan.steps if step.execution_profile}
    if plan.execution_profile:
        used.add(plan.execution_profile)
    used_recorded = used & record.recorded_profiles.keys()
    if used_recorded:
        registry = load_profile_registry(
            process_path, profile_files, recorded_profiles=record.recorded_profiles
        )
        for name in sorted(used_recorded):
            entry = registry.entries.get(name)
            if entry is None or entry.source.kind != "recorded":
                continue
            successor = REMOVED_EXECUTION_PROFILES[name].successor
            warnings.append(
                f"{removed_profile_note(name)}. This resume rebuilds it from the definition the "
                "run was created with, so completed steps it does not change are reused. "
                f"Select {successor!r} (--variant, --step-variant, or the process file) to move "
                "to the successor; the steps that changes re-run."
            )
    if not namespace_is_explicit and plan.artifact_namespace:
        current = derive_run_artifact_namespace(variant, config_overrides)
        if current is not None and current != plan.artifact_namespace and variant:
            earlier = record.namespace_default_models.get(variant)
            warnings.append(
                f"Artifact namespace stays {plan.artifact_namespace!r}: the run was created "
                f"when the {variant} default model was {earlier}, and a resume derives its "
                f"namespace as the run did. A new run with these flags would use "
                f"{current!r}; pass --artifact-namespace {current} to move this one."
            )
    return warnings


def _default_model_change_warnings(
    changes: _LaunchConfigChanges, record: _ResumePlanRecord
) -> list[str]:
    """Explain each ``default_models.<ADAPTER>`` change a resume records.

    Completed steps keep the results their earlier model produced, since a step's
    fingerprint covers the model it names, not a default it leaves unset; steps the
    resume runs use the new default. A config that does not record the earlier default
    names the default of the releases that wrote it, as the likely earlier model.
    """
    prefix = "default_models."
    warnings: list[str] = []
    for field, (old, new) in changes.items():
        if not field.startswith(prefix) or not isinstance(new, str):
            continue
        adapter_type = field.removeprefix(prefix)
        move = _DEFAULT_MODEL_ALIAS_MOVES.get(adapter_type)
        if (
            move is not None
            and new == move[2]
            and (old == move[0] or (old is None and record.default_models is None))
        ):
            alias, prior_target, _ = move
            earlier = (
                f"most likely ran {prior_target} through the {alias!r} alias at the former pin"
            )
        elif isinstance(old, str):
            earlier = f"ran {old}"
        elif record.default_models is None and (
            legacy := UNRECORDED_NAMESPACE_DEFAULT_MODELS.get(adapter_type)
        ):
            if legacy == new:
                continue
            earlier = (
                f"most likely ran {legacy}, the {adapter_type} default of the releases that "
                "did not record it"
            )
        else:
            continue
        warnings.append(
            f"{adapter_type} steps that set no model: those completed earlier {earlier} and "
            f"are reused; steps this resume runs use {new}. Set the model explicitly to run "
            "one model throughout (steps whose model changes re-run)."
        )
    return warnings


def _validate_run_config(
    config_path: Path,
    *,
    process_name: str,
    run_dir: Path,
    launch: _LaunchConfig,
    spec: ProcessSpec | None = None,
) -> _LaunchConfigChanges:
    """Compare a resume's launch config with the ``run-config.yaml`` it resumes.

    A resume may change every ``_LAUNCH_CONFIG_FIELDS`` entry: any resolved variable
    (including through an edited ``default:``, or an input added or removed) other than
    one the root scope binds ``on_change: new_run``, the ``--step-variant`` set, the
    variant, execution profile, artifact namespace, and resolved profiles, the backend,
    and the checkout's ``git_sha``. Each difference comes back as
    ``field -> (recorded, current)`` with ``None`` for an absent side, sorted by field
    (``_LaunchConfigChanges``). Both sides are compared as the file holds them
    (``_recorded_launch_config``), so a value that differs only in what the YAML writer
    omits is no change. A binding the resume adopts or releases (``engine.input_bindings``)
    comes back as ``input_bindings.<NAME>``. What re-runs is decided by step
    fingerprints, not here, and authentication and concurrency are compared by
    ``_record_resume_config_change``.

    ``_read_resumable_run_config`` first refuses a resume that cannot continue, a changed
    bound value among them, so no such change reaches the changes returned here.
    """
    raw, recorded_variables, binding_changes = _read_resumable_run_config(
        config_path,
        process_name=process_name,
        run_dir=run_dir,
        spec=spec,
        variables=launch.variables,
    )
    current = _recorded_launch_config(launch)
    changes: _LaunchConfigChanges = dict(_input_binding_launch_changes(binding_changes))

    for name in _changed_keys(
        _resume_variable_identity(recorded_variables), _resume_variable_identity(launch.variables)
    ):
        changes[f"variables.{name}"] = (recorded_variables.get(name), launch.variables.get(name))

    recorded_overrides = recorded_step_variants(raw)
    for step_id in _changed_keys(recorded_overrides, launch.step_variants):
        changes[f"step_variants.{step_id}"] = (
            recorded_overrides.get(step_id),
            launch.step_variants.get(step_id),
        )

    recorded_defaults = _recorded_default_models(raw) or {}
    for adapter_type in _changed_keys(recorded_defaults, launch.default_models):
        changes[f"default_models.{adapter_type}"] = (
            recorded_defaults.get(adapter_type),
            launch.default_models.get(adapter_type),
        )

    recorded_model_overrides = recorded_profile_model_overrides(raw)
    for profile in _changed_keys(recorded_model_overrides, launch.profile_model_overrides):
        changes[f"profile_model_overrides.{profile}"] = (
            recorded_model_overrides.get(profile),
            launch.profile_model_overrides.get(profile),
        )

    for field in _LAUNCH_CONFIG_FIELDS:
        if field in _KEYED_LAUNCH_CONFIG_FIELDS:
            continue
        recorded = _persisted_launch_value(raw.get(field))
        if recorded != current[field]:
            changes[field] = (recorded, cast(_LaunchConfigValue, current[field]))

    log.info("Resume validated against run-config.yaml (%s)", config_path)
    return dict(sorted(changes.items()))


def _read_resumable_run_config(
    config_path: Path,
    *,
    process_name: str,
    run_dir: Path,
    spec: ProcessSpec | None = None,
    variables: Mapping[str, str] | None = None,
) -> tuple[dict[object, object], dict[str, str], InputBindingChanges]:
    """Read the ``run-config.yaml`` a resume continues, refusing one it cannot continue.

    Returns the config, its recorded variables, and how this launch's values relate to
    the root scope's recorded input bindings (``compare_input_bindings``: what it
    adopts and releases; nothing it changes, since that refuses here).

    Three launch values refuse, because continuing would leave the run's durable state
    inconsistent:

    - The process name. Every task's status, attempts, and result carry the run
      identity ``<process>/<RUN_ID>``, and the state layer rejects a record whose
      identity differs from the one the orchestrator expects, as does the results
      projection, which reads the name from this config. A resume under another name
      could not reuse, or even read, a step the run completed.
    - The run directory. Result records are anchored to the recorded ``run_dir``: the
      results projection (``runtime_projection._rebase_portable_output_path``) rebases
      only recorded paths under it. A moved run re-runs every step whose outputs sit
      under ``{{run.dir}}``, since those paths are in its fingerprint, so continuing
      would write result records the projection cannot accept. A new ``RUN_ID`` costs
      the same work without the inconsistency. The recorded ``run_dir`` and the
      ``RUNS_DIR`` variable compare across the two Filestore mount aliases
      (``normalize_filestore_runs_path``), so two spellings of one mount are neither
      refused nor recorded. A config written without a ``run_dir`` has none to compare.
    - The bound inputs. ``input-bindings.yaml`` beside the config records the value the
      root scope bound each ``on_change: new_run`` input to, under its logical name;
      *spec* is the process this launch runs (absent means one binding nothing) and
      *variables* its resolved variables. A bound input holds one value for the life of
      the run, because the run's task state, results, and summaries all describe it, so
      a launch that resolves another is refused (``input_binding_refusal``), whether or
      not the process still declares the input; a binding is released only at its
      recorded value. Every other variable is recorded and continues.

    Raises CLIError for any of those mismatches, for a corrupt config (one
    ``_read_run_config`` refuses, one without a process name, or one whose ``variables``
    field is not a string-to-string mapping), and for a corrupt bindings record. Each
    refusal comes before the resume records or rewrites anything: ``_write_run_config``
    calls this before the orchestrator lease, and ``_validate_run_config`` again under
    it.
    """
    raw = _read_run_config(config_path)

    saved_process = _recorded_str(raw.get("process"))
    if not saved_process:
        raise CLIError(
            f"Corrupt run-config.yaml: {config_path}: process must be a non-empty string"
        )
    if saved_process != process_name:
        run_identity = f"{saved_process}/{_recorded_str(raw.get('run_id')) or '<RUN_ID>'}"
        raise CLIError(
            f"Resume refused: run-config.yaml records process {saved_process!r} but you "
            f"launched process {process_name!r}. Every task record in this run carries the "
            f"run identity {run_identity}, so a process with another name cannot reuse or "
            f"read them. Resume with the process spec named {saved_process!r}, or use a new "
            "RUN_ID for this process."
        )

    saved_run_dir = _recorded_str(raw.get("run_dir"))
    if saved_run_dir and _resume_run_dir_identity(str(run_dir)) != _resume_run_dir_identity(
        saved_run_dir
    ):
        raise CLIError(
            f"Resume refused: run-config.yaml records run directory {saved_run_dir!r} but "
            f"this launch resolves to {str(run_dir)!r}. The run's result records are "
            "anchored to the recorded directory, and a resume here would re-run every step "
            "whose outputs sit under {{run.dir}} and write results the run's projection "
            f"cannot accept. Resume at {saved_run_dir!r} (the RUNS_DIR and RUN_ID that "
            "created it), or start a new RUN_ID."
        )

    # The YAML serializer omits empty mappings, so an absent field is the
    # persisted representation of no resolved variables in existing run trees.
    if "variables" not in raw:
        saved_variables = {}
    else:
        saved_variables = raw["variables"]
    if not isinstance(saved_variables, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in saved_variables.items()
    ):
        raise CLIError(
            f"Corrupt run-config.yaml: {config_path}: variables must be a string-to-string mapping"
        )

    recorded_variables = cast(dict[str, str], saved_variables)
    process = spec if spec is not None else ProcessSpec(name=process_name)
    binding_changes = compare_input_bindings(
        _recorded_input_bindings_or_refuse(run_dir), process, variables or {}
    )
    refusal = input_binding_refusal(
        binding_changes,
        spec=process,
        record_path=paths_mod.input_bindings_file(run_dir),
        launch="Resume",
    )
    if refusal:
        raise CLIError(refusal)

    return raw, recorded_variables, binding_changes


def _recorded_launch_config(launch: _LaunchConfig) -> dict[str, object]:
    """Return *launch* as ``run-config.yaml`` records it: field -> value, ``None`` if absent.

    The keyed mappings keep their shape and sort as on first write. Every other
    field goes through ``_persisted_launch_value``.
    """
    record: dict[str, object] = {
        "variables": dict(launch.variables) or None,
        "step_variants": dict(sorted(launch.step_variants.items())) or None,
        "default_models": dict(sorted(launch.default_models.items())) or None,
        "profile_model_overrides": dict(sorted(launch.profile_model_overrides.items())) or None,
    }
    for field in _LAUNCH_CONFIG_FIELDS:
        if field not in _KEYED_LAUNCH_CONFIG_FIELDS:
            record[field] = _persisted_launch_value(getattr(launch, field))
    return record


def _persisted_launch_value(value: object) -> _LaunchConfigValue:
    """Return one whole launch-config value as ``run-config.yaml`` holds it.

    The YAML writer drops ``None`` and empty mappings, and the first write omits an empty
    variant, profile, namespace, or profile list. So a value passes through one
    serializer round trip, as a later read would return it, and an empty result reads as
    absent. Without this a resolved profile whose adapter config is empty would differ
    from its own record, which has no ``config`` key.
    """
    persisted = from_yaml_string(to_yaml_string({"value": value})).get("value")
    plain: object = _json.loads(_json_dumps(persisted))
    if plain is None or plain in ("", [], {}):
        return None
    if isinstance(plain, list):
        return cast(list[dict[str, object]], plain)
    return str(plain)


def _read_run_config(config_path: Path) -> dict[object, object]:
    """Read ``run-config.yaml`` as a mapping, refusing a corrupt one with CLIError.

    Corrupt means text that is not UTF-8, does not parse as YAML, or parses to something
    other than a mapping. Continuing would compare against, and then rewrite, a record
    that no longer says what the run is.
    """
    try:
        raw = read_yaml_file(config_path)
    except (YAMLError, UnicodeDecodeError) as exc:
        raise CLIError(f"Corrupt run-config.yaml: {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise CLIError(f"Corrupt run-config.yaml: {config_path}")
    return cast(dict[object, object], raw)


def _recorded_str(value: object) -> str | None:
    """Return a scalar ``run-config.yaml`` field as a string, or ``None`` when absent."""
    return None if value is None else str(value)


def _changed_keys(saved: Mapping[str, str], current: Mapping[str, str]) -> list[str]:
    """Return, sorted, every key added, removed, or given a different value."""
    return sorted(key for key in set(saved) | set(current) if saved.get(key) != current.get(key))


def _resume_run_dir_identity(run_dir: str) -> str:
    """Normalize run_dir for resume validation across Filestore mount aliases.

    Cloud images have used ``/mnt/disks/filestore`` and ``/mnt/filestore`` for
    the same share. Normalize those two root-level mount paths only. All other
    paths keep their full normalized form so workstation directories that happen
    to contain ``mnt/filestore`` cannot impersonate the cloud run tree.
    """
    return normalize_filestore_runs_path(run_dir)


def _resume_variable_identity(variables: Mapping[str, str]) -> dict[str, str]:
    """Return the variables a resume compares, with known topology aliases normalized.

    ``RUNS_DIR`` spelled through either Filestore mount alias compares as one value, so
    a resume on the other alias records no change.
    """
    identity = dict(variables)
    if runs_dir := identity.get("RUNS_DIR"):
        identity["RUNS_DIR"] = normalize_filestore_runs_path(runs_dir)
    return identity


# ── Completion detection ──────────────────────────────────────────


def _resolve_step_item_dir(
    run_dir: Path,
    step_id: str,
    outputs: dict[str, IOSpec] | None,
    variables: dict[str, str],
    *,
    step_def: ProcessStep | None = None,
) -> Path:
    """Resolve the per-task state directory that owns a step's runtime state.

    For fan-out steps the caller must pass *step_def* so the per-task
    item-key can be resolved from ``for_each.key``. For non-fan-out
    steps the per-task dir is ``<run>/.state/tasks/<step_id>/``.
    """
    del outputs  # no longer used; state dir is derived from step + variables
    if step_def is not None:
        return compute_task_state_dir(run_dir, step_def, variables)
    return paths_mod.step_task_state_dir(run_dir, step_id)


def _read_step_status(run_dir: Path, step_id: str) -> StatusRecord | None:
    """Read status.yaml for a step (non-fan-out)."""
    return read_status_at(paths_mod.step_task_state_dir(run_dir, step_id))


def _read_step_failure_error(
    run_dir: Path,
    target: ResolvedStep,
    *,
    upstream_chain: Sequence[str] = (),
) -> str:
    """Lift the durable causes received by this step into its failure summary."""
    try:
        if target.fan_out is not None:
            snapshot = read_run_plan(run_dir)
            step = (
                next((step for step in snapshot.steps if step.step_id == target.step_id), None)
                if snapshot is not None
                else None
            )
            keys = step.item_keys if step is not None else None
            if keys is None:
                return "item failure detail unavailable: current item roster not recorded"
            outcomes = collect_item_outcomes(
                run_dir, target.step_id, expected_keys=keys, upstream_chain=upstream_chain
            )
            # Retained directories outside the current published roster are history,
            # not members of this execution's denominator or failure population.
            current_keys = set(keys)
            failures = [o for o in outcomes if o["key"] in current_keys and not o["succeeded"]]
            if not failures:
                return "step failed without a recorded item failure"
            detail = summarize_failure_causes(
                o.get("error") or f"error not recorded (state: {o['state']})" for o in failures
            )
            return f"{len(failures)} of {len(keys)} items failed ({detail})"
        record = _read_step_status(run_dir, target.step_id)
    except Exception as exc:  # noqa: BLE001 -- status projection is best-effort
        log.warning(
            "could not read failure detail for step %r",
            target.step_id,
            exc_info=True,
        )
        return f"failure detail unavailable: {type(exc).__name__}: {exc}"
    if record is None or record.state != "failed" or not record.error:
        return "error not recorded"
    return record.error


def _process_step_errors(step_states: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """Preserve each failed step's cause, explicitly marking missing evidence."""
    return {
        step_id: state.get("error") or "error not recorded"
        for step_id, state in step_states.items()
        if state.get("state") == "failed"
    }


def _read_process_status_yaml(run_dir: Path) -> dict[str, Any] | None:
    """Read ``.state/process-status.yaml`` as a raw dict, or ``None``.

    Authoritative step-level state lives here for every step — including
    fan-out steps, which do not write a canonical ``<step>/.state/status.yaml``
    of their own. Consumers that only consult the canonical path cannot
    detect a completed fan-out step. Use this as a fallback.
    """
    path = run_dir / STATE_DIR / "process-status.yaml"
    if not path.exists():
        return None
    try:
        data = read_yaml_file(path)
    except YAMLError:
        return None
    return data if isinstance(data, dict) else None


def _record_process_output_failure(run_dir: Path, error: CLIError) -> None:
    """Persist a process-boundary refusal after its child steps have completed."""
    data = _read_process_status_yaml(run_dir) or {}
    data.update(state="failed", error=str(error), completed_at=_now_iso())
    if error.output_failures:
        data["output_failures"] = [
            failure.model_dump(mode="json", exclude_none=True) for failure in error.output_failures
        ]
    path = run_dir / STATE_DIR / "process-status.yaml"
    atomic_write_text(path, to_yaml_string(data), make_parents=True)


def _read_recorded_step_hash(run_dir: Path, step_id: str) -> str | None:
    """Compat shim — defer to the engine-layer ``recorded_step_hash``."""
    return recorded_step_hash(run_dir, step_id)


def _declared_output_errors(
    outputs: dict[str, IOSpec] | None,
    variables: dict[str, str] | None,
    run_dir: Path,
) -> list[str]:
    """Validate completed-step outputs that can be resolved now."""
    if not outputs or variables is None:
        return []
    resolvable: dict[str, IOSpec] = {}
    for name, spec in outputs.items():
        path_template = spec.path
        if path_template is None:
            continue
        rendered = resolve_templates(path_template, variables)
        if "{{" in rendered or "}}" in rendered:
            continue
        resolvable[name] = spec
    if not resolvable:
        return []
    return validate_item_outputs(run_dir, resolvable, variables=variables)


def _is_step_completed(
    run_dir: Path,
    step_id: str,
    outputs: dict[str, IOSpec] | None = None,
    variables: dict[str, str] | None = None,
    *,
    is_fan_out: bool = False,
    step: ResolvedStep | None = None,
    expected_run_id: str | None = None,
    child_current: Callable[[ResolvedStep, int], bool] | None = None,
) -> bool:
    """Check if a step has completed.

    Checks, in order:

    1. The canonical step dir ``run_dir/<step_id>/.state/status.yaml``.
    2. ``run_dir/.state/process-status.yaml``, which is authoritative for
       step-level state and is written for every step transition —
       including fan-out steps that do not produce a step-level status
       file of their own.

    The fallback at (2) fixes ``--from`` / ``--only`` resumes after a
    completed fan-out ancestor; without it, `_verify_ancestors` reports
    "no completion record" even when the step succeeded.

    For non-fan-out steps, a completed verdict is also checked against
    declared outputs on disk. Fan-out item outputs require per-item context,
    so step-level fan-out completion is validated by process state.

    When *step* is provided (the resolved step from the current plan), the
    step's current fingerprint is compared to the persisted
    ``recorded_step_hash``. A mismatch demotes a completed verdict back to
    False so editing a runbook and rerunning against the same RUN_ID
    re-executes that step.
    A completion with no recorded fingerprint at all is treated as a
    legacy completion and kept as completed — old runs that pre-date the
    fingerprint mirror do NOT auto-rerun on upgrade.
    """
    decision: str | None = None

    # Check canonical per-task state dir at <run>/.state/tasks/<step_id>/.
    record = _read_step_status(run_dir, step_id)
    if record is not None and expected_run_id is not None:
        validate_task_status_identity_at(
            paths_mod.step_task_state_dir(run_dir, step_id),
            record,
            run_id=expected_run_id,
            step_id=step_id,
            item_key=None,
        )
    effective_vars = (
        repeat_step_variables(step, variables)
        if step is not None and (step.repeat is not None or step.pass_key is not None)
        else variables
    )
    if (
        step is not None
        and step.repeat is not None
        and not repeat_finished(
            paths_mod.step_task_state_dir(run_dir, step_id),
            record,
            target=step,
            variables=effective_vars,
        )
    ):
        return False
    if step is not None and step.pass_key is not None:
        # Child steps can reuse a result within a pass only. A stale status from
        # the previous pass (or a changed shared file) must not suppress the writer.
        prior = read_result_at(paths_mod.step_task_state_dir(run_dir, step_id))
        if (
            not record
            or record.state != "completed"
            or not prior
            or not prior.validated
            or prior.state != "completed"
            or prior.attempt_id != record.attempt_id
            or prior.step_hash != fingerprint_step(step)
            or not outputs_match(step, effective_vars or {}, prior)
        ):
            return False
    if record is not None and record.state == "completed":
        decision = "step status.yaml"

    # Fallback: process-status.yaml is authoritative for fan-out steps.
    if decision is None:
        ps = _read_process_status_yaml(run_dir)
        if ps is not None:
            steps = ps.get("steps") if isinstance(ps.get("steps"), dict) else None
            if steps is not None:
                step_entry = steps.get(step_id)
                if isinstance(step_entry, dict) and step_entry.get("state") == "completed":
                    decision = "process-status.yaml"

    if decision is None:
        return False

    output_errors = [] if is_fan_out else _declared_output_errors(outputs, effective_vars, run_dir)
    if output_errors:
        log.warning(
            "step '%s' marked completed via %s but declared outputs do not validate; "
            "treating as not completed and re-running. Errors: %s",
            step_id,
            decision,
            "; ".join(output_errors),
        )
        return False

    if step is not None:
        recorded = _read_recorded_step_hash(run_dir, step_id)
        if recorded is None:
            log.info(
                "step '%s' marked completed via %s but has no recorded fingerprint; "
                "treating as legacy completion (will not auto-rerun on upgrade)",
                step_id,
                decision,
            )
        else:
            current = fingerprint_step(step)
            if recorded != current:
                log.info(
                    "step '%s' marked completed via %s but fingerprint changed "
                    "(was %s, now %s); treating as not completed and re-running",
                    step_id,
                    decision,
                    recorded,
                    current,
                )
                return False
    if step and step.repeat and step.mode == "composite":
        checkpoint = read_repeat_at(paths_mod.step_task_state_dir(run_dir, step_id))
        return bool(checkpoint and child_current and child_current(step, checkpoint.completed))
    return True


def _maybe_cascade_for_fingerprint(
    run_dir: Path,
    plan: Plan,
    step: ResolvedStep,
    *,
    variables: dict[str, str] | None,
    out: Any,
) -> list[str]:
    """Invalidate *step* and everything downstream when its fingerprint has
    changed since the prior completion.

    No-op when no fingerprint was ever recorded (legacy completion) or when
    the recorded fingerprint still matches. Returns the list of step IDs
    whose per-task ``status.yaml`` was renamed to ``.stale`` (empty when
    nothing was invalidated).

    Companion to the fingerprint check inside ``_is_step_completed``: the
    in-process check returns False so the changed step itself re-runs;
    this helper renames the downstream per-task status files so descendants
    also re-execute.
    """
    recorded = _read_recorded_step_hash(run_dir, step.step_id)
    if recorded is None:
        return []
    current = fingerprint_step(step)
    if recorded == current:
        return []
    invalidated = _invalidate_downstream(run_dir, step.step_id, plan, variables=variables)
    if invalidated:
        out.progress(
            f"  Step '{step.step_id}': fingerprint changed (was {recorded}, now {current})"
            f" — invalidated: {', '.join(invalidated)}"
        )
    return invalidated


def _invalidate_downstream(
    run_dir: Path,
    root_step_id: str,
    plan: Plan,
    *,
    variables: dict[str, str] | None = None,
    invalidate_root_children: bool = False,
    keep_downstream_mapped_items: bool = False,
) -> list[str]:
    """Rename status.yaml to .stale for root and all downstream steps.

    Walks all per-task state dirs under ``<run>/.state/tasks/<step_id>/``
    (covers both the non-fan-out ``status.yaml`` and the per-item
    fan-out ``<key>/status.yaml`` files). A composite step invalidated this way is
    re-entered and reuses its completed child steps, so a downstream mapped
    composite re-does no work for an item whose inputs did not change.

    *invalidate_root_children* also renames every per-task record inside a composite
    root's child scopes (``<run>/<root>/``, or one scope per mapped item), nested
    scopes included, whether or not the task reads the root's changed input. Only the
    collected-input cascade asks for it: the root's children read the changed fan-in
    document through ``with:`` paths, so reusing them would reuse work computed over
    the old outcomes. Downstream composites keep their children either way; a
    downstream collector is judged by its own digest check when the walk reaches it.

    *keep_downstream_mapped_items* keeps the per-item records of every mapped
    non-composite step downstream of the root, renaming only such a step's own
    non-fan-out record. For a mapped composite the per-item record is a parent level
    whose completed children are reused, but for a mapped ``code`` (handler or
    command), ``agent``, or ``manual`` step the per-item record is the work itself, so
    renaming it re-runs every completed item. The step is still re-entered, so its
    roster's new items are discovered and run. Only the collected-input cascade asks for
    it; ``--force`` and
    the fingerprint cascade fire on an explicit force or an operator edit, where
    re-doing completed item work is the intent.
    """
    del variables  # state dirs are keyed by step_id, not by output template
    dep_ids = downstream(plan.steps, root_step_id)
    all_ids = [root_step_id, *dep_ids]
    steps_by_id = {step.step_id: step for step in plan.steps}
    root_step = steps_by_id.get(root_step_id)
    root_is_composite = root_step is not None and root_step.mode == "composite"
    invalidated: list[str] = []

    for step_id in all_ids:
        step_state = paths_mod.step_task_state_dir(run_dir, step_id)
        step = steps_by_id.get(step_id)
        keep_items = (
            keep_downstream_mapped_items
            and step_id != root_step_id
            and step is not None
            and step.fan_out is not None
            and step.mode != "composite"
        )
        status_paths: list[Path] = []
        non_fan_out_status = step_state / STATUS_FILE
        if non_fan_out_status.exists():
            status_paths.append(non_fan_out_status)
        if step_state.exists() and not keep_items:
            for sub in step_state.iterdir():
                if sub.is_dir():
                    fan_out_status = sub / STATUS_FILE
                    if fan_out_status.exists():
                        status_paths.append(fan_out_status)
        child_scope_root = run_dir / step_id
        if invalidate_root_children and root_is_composite and step_id == root_step_id:
            status_paths.extend(_child_scope_progress_paths(child_scope_root))

        step_invalidated = False
        repeat_file = step_state / paths_mod.REPEAT_FILE
        if repeat_file.exists():
            status_paths.append(repeat_file)
        for status_path in status_paths:
            if status_path.name == STATUS_FILE:
                is_never_manual = (
                    step is not None and step.mode == "manual" and step.reuse_policy == "never"
                )
                is_root_child = (
                    invalidate_root_children
                    and root_is_composite
                    and step_id == root_step_id
                    and status_path.is_relative_to(child_scope_root)
                )
                if is_never_manual or is_root_child:
                    prior_status = read_status_at(status_path.parent)
                    if prior_status is not None and prior_status.state == "completed":
                        invalidate_manual_ack_at(status_path.parent)
            stale_path = status_path.with_suffix(".yaml.stale")
            status_path.rename(stale_path)
            step_invalidated = True
        if step_invalidated:
            invalidated.append(step_id)

    return invalidated


def _child_scope_progress_paths(scope_root: Path) -> list[Path]:
    """Invalidate status and loop progress at every depth under a composite.

    An interrupted child can have a checkpoint even before it writes its first status.
    Only match records directly in scalar and mapped task directories.
    """
    if not scope_root.is_dir():
        return []
    matches: list[Path] = []
    for status_path in scope_root.rglob("*.yaml"):
        if status_path.name not in (STATUS_FILE, paths_mod.REPEAT_FILE):
            continue
        parts = status_path.relative_to(scope_root).parts
        for index in range(len(parts) - 3):
            if (
                parts[index] == _STATE_DIR
                and parts[index + 1] == _TASKS_SUBDIR
                and len(parts) - index in (4, 5)
            ):
                matches.append(status_path)
                break
    return sorted(matches)


# ── Ancestor verification ─────────────────────────────────────────


def _read_overrides_for_verify(run_dir: Path) -> OverridesDocument | None:
    """Read overrides once for ancestor verification. Swallowed on error."""
    try:
        return read_overrides(run_dir)
    except Exception:
        log.debug("Could not read overrides for %s", run_dir, exc_info=True)
        return None


def _verify_ancestors(
    run_dir: Path,
    plan: Plan,
    active_step_ids: set[str],
    spec: ProcessSpec,
    variables: dict[str, str],
    *,
    expected_run_id: str | None = None,
    child_current: Callable[[ResolvedStep, int], bool] | None = None,
) -> list[str]:
    """Verify omitted ancestors of active steps have completed.

    Returns list of error messages for unsatisfied ancestors.
    Checks the overrides document once: if an ancestor is overridden
    for the requesting downstream, the error is suppressed.
    """
    all_step_ids = {s.step_id for s in plan.steps}
    omitted = all_step_ids - active_step_ids
    step_map = {s.step_id: s for s in plan.steps}
    errors: list[str] = []

    # Read overrides once for the whole verification pass
    overrides_doc = _read_overrides_for_verify(run_dir)

    # Build needs for active steps that reference omitted steps
    for step in plan.steps:
        if step.step_id not in active_step_ids:
            continue
        for dep in step.needs:
            if dep in omitted:
                dep_target = step_map.get(dep)
                dep_outputs = dep_target.outputs if dep_target else None
                dep_is_fan_out = dep_target.fan_out is not None if dep_target else False
                if not _is_step_completed(
                    run_dir,
                    dep,
                    outputs=dep_outputs,
                    variables=variables,
                    is_fan_out=dep_is_fan_out,
                    step=dep_target,
                    expected_run_id=expected_run_id,
                    child_current=child_current,
                ):
                    # Check override before recording the error
                    if overrides_doc is not None and is_step_overridden(
                        overrides_doc, dep, step.step_id
                    ):
                        _ov_entries = overrides_for_step(overrides_doc, dep)
                        _ov_note = _ov_entries[0].note if _ov_entries else ""
                        log.info(
                            "Ancestor %s satisfied via override: %r",
                            dep,
                            _ov_note,
                        )
                        continue
                    record = _read_step_status(run_dir, dep)
                    state = record.state if record else "no completion record"
                    errors.append(f"  {dep}: {state}")

    return errors


# ── Step execution dispatch ───────────────────────────────────────


def _complete_step(
    state_dir: Path,
    running: StatusRecord,
    target: ResolvedStep,
    variables: dict[str, str],
    step_hash: str,
    *,
    before_decision: DecisionStamp | None = None,
    before_outputs: dict[str, tuple[Path, DecisionStamp | None]] | None = None,
    anomalies: Sequence[str] | None = None,
    item_inputs: ItemInputDigests | None = None,
    child: _PreparedCompositeScope | None = None,
) -> None:
    """Publish one validated result after checking the writer's own attempt."""
    output_paths = resolve_record_output_paths(target.outputs, variables)
    producers = None
    try:
        if child:
            producers, digests = composite_evidence(
                target, variables, child.plan, child.identity.run_dir, child.variables
            )
        else:
            digests = preserved_digests(before_outputs or {})
        signal = repeat_decision(decision_path(target, variables), before_decision)
    except (CLIError, OSError, ValueError) as exc:
        mark_failed_at(state_dir, running_record=running, error=str(exc))
        raise
    completed = mark_completed_at(state_dir, running_record=running, anomalies=anomalies)
    write_result_at(
        state_dir,
        ResultRecord(
            run_id=running.run_id,
            step_id=target.step_id,
            attempt_id=completed.attempt_id,
            state="completed",
            validated=True,
            outputs=output_paths,
            step_hash=step_hash,
            published_at=_now_iso(),
            item_inputs=item_inputs,
            repeat_digests=digests,
            repeat_done=signal.done if signal else None,
            repeat_latest_start=signal.latest_start if signal else None,
            repeat_producers=producers,
        ),
    )


async def _execute_code_step(
    *,
    spec: ProcessSpec,
    step_def: ProcessStep,
    target: ResolvedStep,
    variables: dict[str, str],
    process_dir: Path,
    run_dir: Path,
    run_id: str,
    execution_context: RunExecutionContext | None = None,
    out: Any,
) -> bool:
    """Execute a mode:code step. Returns True on success."""
    step_id = target.step_id
    step_hash = fingerprint_step(target)
    try:
        validate_step_inputs_exist(target.inputs, variables, context=f"step '{step_id}'")
        # Digest what this code task reads before it runs, so the record names the
        # inputs the attempt saw rather than whatever they hold once it has finished.
        item_inputs = fingerprint_item_inputs(
            target,
            variables,
            extra_excluded_paths=(
                execution_context.collected_input_paths if execution_context is not None else ()
            ),
        )
    except ValueError as exc:
        raise CLIError(str(exc)) from exc
    handler_ref = target.handler
    command_ref = target.command

    if not handler_ref and not command_ref:
        raise CLIError(f"step '{step_id}' is mode:code but has no handler or command")

    effective_outputs = target.outputs
    state_dir = compute_task_state_dir(run_dir, step_def, variables)
    artifact_dir = compute_item_dir(effective_outputs, variables)
    decision = decision_path(target, variables)
    before_decision = decision_stamp(decision, label="repeat.until output", allow_unreadable=True)
    before_outputs = preservation_stamps(target, variables, allow_unreadable=True)

    state_dir.mkdir(parents=True, exist_ok=True)
    item_record = {"step": step_id}
    item_key = state_dir.name if step_def.for_each is not None else None
    running_record = mark_running_at(
        state_dir,
        run_id=run_id,
        step_id=step_id,
        item=item_record,
        item_key=item_key,
    )

    # Captured code stdout/stderr is a task log, not a run-level stream.
    logs_dir = compute_task_logs_dir(run_dir, step_def, variables)
    logs_dir.mkdir(parents=True, exist_ok=True)
    # Name the log for its attempt, as run-step and run-parallel do: attempts started in
    # the same second must not overwrite the file their durable errors point at.
    log_file = logs_dir / f"process_{running_record.attempt_id}.log"
    env = dict(os.environ)
    # A declared for_each.retry budget owns re-attempts; without one, every failure is
    # this task's last attempt, as it always was.
    retry_is_owned = target.fan_out is not None and target.fan_out.retry is not None

    def _operational_disposition(failure: ExecutionFailure) -> AttemptDisposition:
        """Record a transient failure as retryable when a declared budget will retry it.

        ``_contract_retry_decision`` reads this disposition back, so the decision is
        made once, here, from the classification of the full diagnostic.
        """
        if retry_is_owned and is_transient_failure(failure.failure_class, failure.verdict):
            return AttemptDisposition.retryable
        return AttemptDisposition.permanent

    try:
        handler_fn = resolve_code_handler(handler_ref, process_dir) if handler_ref else None
        if handler_fn is not None:
            process_step = step_def.model_copy(
                deep=True,
                update={"inputs": target.inputs, "outputs": target.outputs},
            )

            def _run_handler() -> None:
                with sample_step_resources(
                    run_dir=run_dir,
                    run_id=run_id,
                    step_node_id=step_id,
                ):
                    handler_fn(
                        StepContext(
                            dict(variables),
                            cancel_requested=(
                                execution_context.cancellation_event.is_set
                                if execution_context is not None
                                else None
                            ),
                            attempt=running_record.attempt,
                            item_key=item_key,
                            usage_recorder=partial(
                                record_code_usage,
                                run_dir=run_dir,
                                run_id=run_id,
                                step_node_id=step_id,
                                item_key=item_key,
                            ),
                        ),
                        process_step,
                    )

            await _run_sync(execution_context, _run_handler)
        elif command_ref is not None:
            resolved_cmd = resolve_templates(command_ref, variables)
            if target.env:
                env.update({k: resolve_templates(v, variables) for k, v in target.env.items()})
            result = await _run_sync(
                execution_context,
                partial(
                    run_sampled_step_command,
                    shlex.split(resolved_cmd),
                    env=env,
                    cwd=process_dir,
                    run_dir=run_dir,
                    run_id=run_id,
                    step_node_id=step_id,
                    cancel_requested=(
                        execution_context.cancellation_event.is_set
                        if execution_context is not None
                        else None
                    ),
                ),
            )
            # Capture stdout/stderr to log file
            output = ""
            if result.stdout:
                output += result.stdout
            if result.stderr:
                output += result.stderr
            if output:
                atomic_write_text(log_file, output)
    except subprocess.CalledProcessError as exc:
        # Capture output even on failure
        output = ""
        if exc.stdout:
            output += exc.stdout
        if exc.stderr:
            output += exc.stderr
        if output:
            atomic_write_text(log_file, output)
        command_failure = command_failure_message(
            exc.returncode,
            stdout=exc.stdout,
            stderr=exc.stderr,
            env=env,
            log_path=str(log_file.relative_to(run_dir)),
        )
        mark_failed_at(
            state_dir,
            error=command_failure.error,
            running_record=running_record,
            failure_class=str(command_failure.failure_class),
            attempt_disposition=_operational_disposition(command_failure),
        )
        return False
    except (asyncio.CancelledError, KeyboardInterrupt) as exc:
        cancellation_error = f"{type(exc).__name__}: {str(exc) or 'code step cancelled'}"
        mark_failed_at(
            state_dir,
            error=cancellation_error,
            running_record=running_record,
            attempt_disposition=AttemptDisposition.cancelled,
        )
        raise
    except Exception as exc:
        tb = traceback.format_exc()
        atomic_write_text(log_file, tb)
        handler_failure = handler_failure_message(
            exc,
            env=env,
            log_path=str(log_file.relative_to(run_dir)),
        )
        mark_failed_at(
            state_dir,
            error=handler_failure.error,
            running_record=running_record,
            failure_class=str(handler_failure.failure_class),
            attempt_disposition=_operational_disposition(handler_failure),
        )
        return False
    except BaseException as exc:
        tb = traceback.format_exc()
        atomic_write_text(log_file, tb)
        abort_error = f"{type(exc).__name__}: {str(exc) or 'code step aborted'}"
        mark_failed_at(
            state_dir,
            error=abort_error,
            running_record=running_record,
            failure_class=str(classify_failure(abort_error)),
            attempt_disposition=AttemptDisposition.lost,
        )
        raise

    if effective_outputs and artifact_dir is not None:
        output_failures = validate_item_outputs_detailed(
            artifact_dir, effective_outputs, variables=variables
        )
        if output_failures:
            output_errors = [f.summary() for f in output_failures]
            disposition = (
                AttemptDisposition.retryable
                if classify_output_failures(output_failures, effective_outputs)
                is RetryVerdict.RETRY
                and retry_is_owned
                else AttemptDisposition.permanent
            )
            mark_failed_at(
                state_dir,
                error=f"output validation failed: {'; '.join(output_errors)}",
                running_record=running_record,
                output_failures=output_failures,
                failure_class=str(FailureClass.INVALID_OUTPUT),
                attempt_disposition=disposition,
            )
            return False

    _complete_step(
        state_dir,
        running_record,
        target,
        variables,
        step_hash,
        before_decision=before_decision,
        before_outputs=before_outputs,
        item_inputs=item_inputs,
    )
    return True


def _contract_retry_decision(
    *,
    step_map: dict[str, ResolvedStep],
    step_def_map: dict[str, ProcessStep],
    run_dir: Path,
) -> Callable[[str, dict[str, str]], bool]:
    """Decide retryability from what refused the output, or from the recorded attempt.

    Nothing here interprets a failure. The producing output declares what its contract
    failure costs through ``on_invalid``, and ``classify_output_failures`` resolves that
    by reading the refusing invariant rather than the sentence describing it. Keeping the
    decision on the contract is what stops every consumer from re-deciding it.

    A failure with no structured record is operational, and a code step has no adapter
    retry beneath it. ``_execute_code_step`` classified that failure from the full
    diagnostic and recorded the attempt ``retryable`` when it is positively transient (a
    rate limit, a per-minute quota refusal, a 5xx, a timeout, or a connection reset); this
    reads that disposition back rather than classifying the clipped message again. A
    hard quota, an unclassified handler error, or a bare nonzero exit is permanent.
    """

    def _should_retry(step_id: str, item_vars: dict[str, str]) -> bool:
        state_dir = compute_task_state_dir(run_dir, step_def_map[step_id], item_vars)
        try:
            status = read_status_at(state_dir)
        except ValueError, TypeError, ValidationError:
            return False
        if status is None:
            return False
        if status.output_failures:
            return (
                classify_output_failures(status.output_failures, step_map[step_id].outputs)
                == RetryVerdict.RETRY
            )
        if status.attempt_id is None:
            return False
        try:
            attempt = read_task_attempt_at(state_dir, status.attempt_id)
        except ValueError, TypeError, ValidationError:
            return False
        return attempt is not None and attempt.disposition is AttemptDisposition.retryable

    return _should_retry


def _with_declared_retry(
    invoke: StepInvoker,
    *,
    step_map: dict[str, ResolvedStep],
    step_def_map: dict[str, ProcessStep],
    run_dir: Path,
) -> StepInvoker:
    """Apply each step's own declared retry budget.

    Resolved per step rather than once for the caller, because a chain runs several
    steps and the budget is declared on the step that has a reason to retry. Applying
    the first step's policy to the whole walk would give a stage a budget nobody
    declared for it, and silently withhold one that was.
    """

    def _budget(step_id: str) -> tuple[int, Callable[[int], float]] | None:
        fan_out = step_map[step_id].fan_out
        policy = fan_out.retry if fan_out else None
        if policy is None:
            return None
        return (policy.max_retries + 1, lambda attempt: compute_backoff(attempt, policy))

    return with_retry(
        invoke,
        should_retry=_contract_retry_decision(
            step_map=step_map, step_def_map=step_def_map, run_dir=run_dir
        ),
        budget_for=_budget,
    )


def _item_task_is_done(
    *,
    target: ResolvedStep,
    step_def: ProcessStep,
    item_vars: dict[str, str],
    run_dir: Path,
    run_id: str,
    extra_excluded_paths: frozenset[str] = frozenset(),
    out: Any = None,
) -> bool:
    """Whether one fan-out item of one step is already satisfied.

    Reuse is earned by a completed task record *and* a valid declared output, not by
    either alone: a status file whose artifact has since been removed describes work that
    no longer exists. The status record is checked against this run, step, and item
    before it is trusted, so state addressed elsewhere cannot authorize a skip.

    Reuse also follows content. A result that recorded the item's input digests is
    reused only while they still match, so an item whose roster fields or input files
    changed under the same key re-runs, and *out* is told which part changed. A
    result written before those digests existed keeps its key-based reuse.
    """
    state_dir = compute_task_state_dir(run_dir, step_def, item_vars)
    prior = read_status_at(state_dir)
    if prior is None or prior.state not in ("completed", "cached"):
        return False
    validate_task_status_identity_at(
        state_dir,
        prior,
        run_id=run_id,
        step_id=target.step_id,
        item_key=state_dir.name,
    )
    outputs = target.outputs
    artifact_dir = compute_item_dir(outputs, item_vars)
    if outputs and artifact_dir is not None:
        output_errors = validate_item_outputs(artifact_dir, outputs, variables=item_vars)
        if output_errors:
            return False
    changed = _changed_item_inputs(
        target=target,
        state_dir=state_dir,
        item_vars=item_vars,
        extra_excluded_paths=extra_excluded_paths,
    )
    if changed:
        message = (
            f"  Step '{target.step_id}' item '{state_dir.name}': "
            f"{', '.join(changed)} changed since it completed; re-running"
        )
        log.info(message.strip())
        if out is not None:
            out.progress(message)
        return False
    return True


def _changed_item_inputs(
    *,
    target: ResolvedStep,
    state_dir: Path,
    item_vars: dict[str, str],
    extra_excluded_paths: frozenset[str] = frozenset(),
) -> list[str]:
    """What changed in a completed ``mode: code`` task's inputs since its result recorded them.

    Empty when nothing changed or a valid legacy result predates input digests.
    A malformed result cannot establish unchanged inputs and forces another attempt.
    """
    if target.mode != "code":
        return []
    try:
        result = read_result_at(state_dir)
    except ValueError, TypeError, YAMLError, OSError:
        log.warning("cannot validate completed item result in %s; re-running item", state_dir)
        return ["unverifiable input digests"]
    if result is None or result.item_inputs is None:
        return []
    try:
        current = fingerprint_item_inputs(
            target, item_vars, extra_excluded_paths=extra_excluded_paths
        )
    except ValueError as exc:
        raise CLIError(str(exc)) from exc
    return changed_item_inputs(result.item_inputs, current)


def _discover_chain_items(
    *,
    target: ResolvedStep,
    step_def: ProcessStep,
    variables: dict[str, str],
    run_dir: Path,
    run_id: str,
) -> list[dict[str, str]]:
    """Every item of a fan-out source, whether or not it has already run.

    Reuse is decided per item per step by the caller rather than here, because an item
    that finished one step of a chain but not a later one is still actionable and
    filtering it out at discovery would drop it from the chain entirely.
    """
    assert target.fan_out is not None
    source_path = Path(target.fan_out.source)
    if not source_path.exists():
        raise CLIError(f"source file not found: {source_path}")
    try:
        discovery = discover_items_from_source(
            source_path,
            step_def,
            output_paths=None,
            params=variables,
            validate_outputs=False,
            run_dir=run_dir,
            expected_run_id=run_id,
        )
    except ValueError as exc:
        raise CLIError(str(exc)) from exc
    return discovery.nonterminal_contexts()


async def _execute_mapped_code_item(
    *,
    spec: ProcessSpec,
    step_def: ProcessStep,
    target: ResolvedStep,
    variables: dict[str, str],
    process_dir: Path,
    run_dir: Path,
    run_id: str,
    execution_context: RunExecutionContext | None,
    out: Any,
) -> bool:
    """Execute one item of a mapped code step, keeping a prelaunch refusal on that item.

    ``_execute_code_step`` raises ``CLIError`` only before its attempt starts, for
    example when an input is missing. A scalar step lets that reach the orchestrator,
    which records the step failure. For a mapped step the refusal is this item's
    failure: raising it would leave the item without a status, attributing the cause
    to the whole step, while its siblings finish.
    """
    try:
        async with _leaf_slot(execution_context, target):
            return await _execute_code_step(
                spec=spec,
                step_def=step_def,
                target=target,
                variables=variables,
                process_dir=process_dir,
                run_dir=run_dir,
                run_id=run_id,
                execution_context=execution_context,
                out=out,
            )
    except CLIError as exc:
        state_dir = compute_task_state_dir(run_dir, step_def, variables)
        state_dir.mkdir(parents=True, exist_ok=True)
        mark_failed_synthetic_at(
            state_dir,
            run_id=run_id,
            step_id=target.step_id,
            item={"step": target.step_id},
            item_key=state_dir.name,
            error=str(exc),
            attempt_disposition=AttemptDisposition.permanent,
        )
        out.progress(f"  Step '{target.step_id}' item '{state_dir.name}': refused ({exc})")
        return False


async def _execute_code_fan_out_step(
    *,
    spec: ProcessSpec,
    step_def: ProcessStep,
    target: ResolvedStep,
    variables: dict[str, str],
    process_dir: Path,
    run_dir: Path,
    run_id: str,
    max_concurrency: int | None,
    execution_context: RunExecutionContext | None = None,
    out: Any,
) -> bool:
    """Execute a mode:code step with for_each, one handler invocation per item."""
    step_id = target.step_id
    assert target.fan_out is not None

    item_contexts = _discover_chain_items(
        target=target,
        step_def=step_def,
        variables=variables,
        run_dir=run_dir,
        run_id=run_id,
    )
    # The run-plan roster is the full source-authorized set. Execution is not: discovery
    # returns every non-terminal item, so an item that completed in this run is still in
    # the list. The aligned-chain executor decides reuse per item through its `is_done`
    # guard; this one has no such hook on `run_fan_out`, so it filters here instead.
    # Without this a bare resume re-invokes every completed handler.
    _refresh_run_plan_item_keys(
        run_dir,
        target=target,
        step_def=step_def,
        variables=variables,
        item_contexts=item_contexts,
    )
    discovered_count = len(item_contexts)
    item_contexts = [
        item_context
        for item_context in item_contexts
        if not _item_task_is_done(
            target=target,
            step_def=step_def,
            item_vars={**variables, **item_context},
            run_dir=run_dir,
            run_id=run_id,
            extra_excluded_paths=(
                execution_context.collected_input_paths
                if execution_context is not None
                else frozenset()
            ),
            out=out,
        )
    ]
    reused_count = discovered_count - len(item_contexts)
    if not item_contexts:
        out.progress(f"  Step '{step_id}': no actionable items ({reused_count} already complete)")
        return True

    out.progress(
        f"  Step '{step_id}': {len(item_contexts)} actionable items ({reused_count} reused)"
    )
    dispatch = _prepare_mapped_dispatch(
        spec=spec,
        step_def=step_def,
        target=target,
        actionable_items=len(item_contexts),
        execution_context=execution_context,
        out=out,
    )

    async def _invoke(_step_id: str, item_vars: dict[str, str]) -> bool:
        return await _execute_mapped_code_item(
            spec=spec,
            step_def=step_def,
            target=target,
            variables=item_vars,
            process_dir=process_dir,
            run_dir=run_dir,
            run_id=run_id,
            execution_context=execution_context,
            out=out,
        )

    succeeded, total = await run_fan_out(
        item_contexts=item_contexts,
        variables=variables,
        invoke=_with_declared_retry(
            _invoke,
            step_map={step_id: target},
            step_def_map={step_id: step_def},
            run_dir=run_dir,
        ),
        step_id=step_id,
        max_concurrency=(
            None
            if execution_context is not None and execution_context.run_pool_owner is not None
            else max_concurrency
        ),
        step_concurrency=target.fan_out.max_concurrency,
        dispatch=dispatch,
    )
    if succeeded != total:
        out.progress(f"  Step '{step_id}': {total - succeeded} of {total} items failed")
    if dispatch is not None:
        dispatch.raise_if_stopped()
    return succeeded == total


async def _execute_item_aligned_chain(
    *,
    spec: ProcessSpec,
    chain: list[str],
    step_map: dict[str, ResolvedStep],
    step_def_map: dict[str, ProcessStep],
    variables: dict[str, str],
    process_dir: Path,
    run_dir: Path,
    run_id: str,
    max_concurrency: int | None,
    execution_context: RunExecutionContext,
    out: Any,
) -> dict[str, bool]:
    """Run an item-aligned chain once per item, and report success per step."""
    head = step_map[chain[0]]
    assert head.fan_out is not None

    item_contexts = _discover_chain_items(
        target=head,
        step_def=step_def_map[chain[0]],
        variables=variables,
        run_dir=run_dir,
        run_id=run_id,
    )
    for step_id in chain:
        _refresh_run_plan_item_keys(
            run_dir,
            target=step_map[step_id],
            step_def=step_def_map[step_id],
            variables=variables,
            item_contexts=item_contexts,
        )
    if not item_contexts:
        out.progress(f"  Chain '{' -> '.join(chain)}': no items")
        return dict.fromkeys(chain, True)

    out.progress(f"  Chain '{' -> '.join(chain)}': {len(item_contexts)} items, item-aligned")

    async def _invoke(step_id: str, item_vars: dict[str, str]) -> bool:
        return await _execute_mapped_code_item(
            spec=spec,
            step_def=step_def_map[step_id],
            target=step_map[step_id],
            variables=item_vars,
            process_dir=process_dir,
            run_dir=run_dir,
            run_id=run_id,
            execution_context=execution_context,
            out=out,
        )

    def _is_done(step_id: str, item_vars: dict[str, str]) -> bool:
        return _item_task_is_done(
            target=step_map[step_id],
            step_def=step_def_map[step_id],
            item_vars=item_vars,
            run_dir=run_dir,
            run_id=run_id,
            extra_excluded_paths=execution_context.collected_input_paths,
            out=out,
        )

    def _step_concurrency(step_id: str) -> int | None:
        fan_out = step_map[step_id].fan_out
        return fan_out.max_concurrency if fan_out else None

    tallies = await run_aligned_chain(
        chain=chain,
        item_contexts=item_contexts,
        variables=variables,
        invoke=_with_declared_retry(
            _invoke,
            step_map=step_map,
            step_def_map=step_def_map,
            run_dir=run_dir,
        ),
        is_done=_is_done,
        max_concurrency=None if execution_context.run_pool_owner is not None else max_concurrency,
        step_concurrency=_step_concurrency,
    )

    results: dict[str, bool] = {}
    for step_id, (succeeded, reached) in tallies.items():
        results[step_id] = reached > 0 and succeeded == reached
        if not results[step_id]:
            out.progress(f"  Step '{step_id}': {reached - succeeded} of {reached} items failed")
    return results


async def _run_agent_subprocess(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: Path | None,
    log_path: Path,
    timeout_s: float | None,
    use_filter: bool,
    execution_context: RunExecutionContext | None = None,
) -> int:
    """Run one adapter subprocess under the existing local backend supervisor."""
    backend = LocalBackend()
    try:
        return await launch_and_supervise(
            backend,
            PreparedLaunch(
                command=tuple(cmd),
                env=env,
                cwd=cwd,
                log_path=log_path,
                filter_log=use_filter,
            ),
            timeout_s=timeout_s,
            on_cancel=(
                execution_context.cancellation_event.set if execution_context is not None else None
            ),
        )
    except TimeoutError as exc:
        if timeout_s is None:
            raise
        raise subprocess.TimeoutExpired(cmd, timeout_s) from exc


@dataclasses.dataclass(frozen=True, slots=True)
class _ScalarLaunchResult:
    """How one scalar adapter process ended."""

    exit_code: int
    kill_reason: str | None
    admitted_at: float | None
    """The run pool's :attr:`ProcessResult.admitted_at`; ``None`` when no pool ran it."""


async def _run_scalar_agent_subprocess(  # noqa: PLR0913
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: Path | None,
    log_path: Path,
    timeout_s: int | None,
    use_filter: bool,
    execution_context: RunExecutionContext | None,
    pool: RunPool | None,
    run_id: str,
    step_id: str,
    execution_profile: str,
) -> _ScalarLaunchResult:
    """Run one scalar adapter through the run pool, with a legacy fallback."""
    if pool is None:
        exit_code = await _run_agent_subprocess(
            cmd,
            env=env,
            cwd=cwd,
            log_path=log_path,
            timeout_s=timeout_s,
            use_filter=use_filter,
            execution_context=execution_context,
        )
        return _ScalarLaunchResult(exit_code=exit_code, kill_reason=None, admitted_at=None)

    future = pool.submit(
        ProcessConfig(
            launch=PreparedLaunch(
                command=tuple(cmd),
                env=env,
                cwd=cwd,
                log_path=log_path,
                filter_log=use_filter,
                metadata={
                    "run_id": run_id,
                    "step": step_id,
                    "execution_profile": execution_profile,
                },
            ),
            timeout_s=timeout_s,
            label=f"{run_id}/{step_id}",
            lane_id=execution_profile,
            execution_profile=execution_profile,
        )
    )
    try:
        result = await asyncio.shield(future)
    except asyncio.CancelledError:
        if execution_context is not None:
            execution_context.cancellation_event.set()
        await pool.cancel_submission(future)
        raise
    if result.kill_reason == "timeout":
        raise subprocess.TimeoutExpired(cmd, timeout_s or 0)
    return _ScalarLaunchResult(
        exit_code=result.exit_code if result.exit_code is not None else 1,
        kill_reason=result.kill_reason,
        admitted_at=result.admitted_at,
    )


def _bind_pool_dispatch(
    template: PoolDispatchConfig | None,
    *,
    adapter_type: str,
    run_dir: Path,
    step_id: str,
    out: Any,
) -> PoolDispatchConfig | None:
    """Bind one matching agent step to a path-relative credential scope."""
    if template is None:
        return None
    if adapter_type != template.adapter:
        message = (
            f"Step '{step_id}' uses adapter {adapter_type!r}, but the credential pool "
            f"is configured for {template.adapter!r}; the pool is not applied and the "
            "step uses its ambient adapter authentication."
        )
        out.warning(message)
        log.warning(message)
        with EventLogger(paths_mod.runpool_step_events(run_dir, step_id)) as events:
            events.auth_skipped(
                step_id=step_id,
                step_adapter=adapter_type,
                configured_adapter=template.adapter,
            )
        return None

    # Keep containment lexical. Run trees may intentionally be symlinked to larger
    # volumes, and following the final symlink would reject their logical RUNS_DIR scope.
    try:
        return bind_pool_dispatch_scope(template, run_dir=run_dir, step=step_id)
    except ValueError as exc:
        raise CLIError(f"step '{step_id}': {exc}") from exc


def _report_scalar_failure(
    pool: RunPool | None,
    failure_class: FailureClass,
    error: str,
    *,
    admitted_at: float | None,
) -> None:
    """Report one classified scalar-leaf failure to the run pool's governors.

    The pool reads scalar leaves exactly as it reads mapped ones: a per-minute quota
    refusal here lowers the ceiling that admits this step's siblings, not only this
    step's own retry, and a quota failure that names its reset time pauses their
    submissions until then.
    """
    if pool is None:
        return
    is_quota = failure_class == FailureClass.QUOTA_EXHAUSTED
    pool.record_failure_class(
        failure_class,
        quota_reset_at=parse_quota_reset_at(error) if is_quota else None,
        rate_quota=is_quota and is_rate_quota(error),
        admitted_at=admitted_at,
    )


async def _wait_scalar_retry_backoff(
    pool: RunPool | None, label: str, *, attempt: int, backoff_s: float
) -> None:
    """Wait out one scalar retry's backoff as a pending retry of the run pool.

    Mapped retries wait on the scheduler's heap, where the pool counts them; a scalar
    retry waits here, so it registers itself for ``pool status`` and for the provider
    governor's growing-retries signal, and deregisters however the wait ends.
    """
    if pool is not None:
        pool.record_retry_scheduled(label, attempt, backoff_s)
    try:
        await asyncio.sleep(backoff_s)
    finally:
        if pool is not None:
            pool.record_retry_consumed(label)


def _mark_scalar_prelaunch_failure_after_retry(state_dir: Path, *, error: str) -> None:
    """Make a previously launched attempt terminal when its retry cannot launch."""
    current = read_status_at(state_dir)
    if current is not None and current.state == "running":
        mark_failed_at(
            state_dir,
            error=error,
            running_record=current,
            attempt_disposition=None,
        )


async def _execute_agent_step(
    *,
    spec: ProcessSpec,
    step_def: ProcessStep,
    target: ResolvedStep,
    variables: dict[str, str],
    process_dir: Path,
    run_dir: Path,
    run_id: str,
    variant_override: str | None = None,
    peer_allowed_targets: list[WriteTarget] | None = None,
    backend_name: str = "local",
    execution_context: RunExecutionContext | None = None,
    out: Any,
) -> bool:
    """Execute a mode:agent step (no for_each). Returns True on success."""

    step_id = target.step_id
    step_hash = fingerprint_step(target)
    merged = merge_defaults(step_def, spec.defaults)

    adapter_type = target.adapter.type
    merged_config = dict(target.adapter.config)
    if merged.get("max_budget_usd") is not None:
        merged_config.setdefault("max_budget_usd", merged["max_budget_usd"])
    runtime_config = cast("dict[str, object]", resolve_runtime_config(merged_config, variables))

    derived_variant = derive_variant(
        adapter_type,
        runtime_config,
        default_models=(
            execution_context.namespace_default_models if execution_context is not None else None
        ),
    )
    effective_execution_profile = (
        target.execution_profile
        or step_def.execution_profile
        or variant_override
        or derived_variant
    )
    effective_variant = (
        target.artifact_namespace
        or step_def.artifact_namespace
        or step_def.variant
        or variant_override
        or derived_variant
    )
    step_vars = dict(variables)
    step_vars["EXECUTION_PROFILE"] = effective_execution_profile
    step_vars["ARTIFACT_NAMESPACE"] = effective_variant
    step_vars["VARIANT"] = effective_variant

    effective_outputs = target.outputs
    adapter_obj = get_adapter(adapter_type)

    try:
        validate_step_inputs_exist(target.inputs, step_vars, context=f"step '{step_id}'")
    except ValueError as exc:
        raise CLIError(str(exc)) from exc

    resolved_prompt, logs_dir, log_path = prepare_step(
        spec,
        step_def,
        step_vars,
        process_dir,
        effective_outputs or None,
        prompt_paths=target.prompt_paths,
    )

    if target.repeat or target.pass_key:
        log_path = log_path.with_name(
            f"{log_path.stem}-pass{step_vars['step.iteration']}{log_path.suffix}"
        )
    allowed_runtime = collect_step_runtime_placeholders(step_def)
    optional_unset = {name for name in spec.optional_input_names if name not in step_vars}
    enforce_no_unresolved_placeholders(
        resolved_prompt,
        context=f"step '{step_id}' prompt",
        allowed=allowed_runtime | optional_unset,
    )

    allowed_targets = _dedupe_write_targets(
        collect_write_targets(
            step_def,
            effective_outputs,
            step_vars,
            step_scope=False,
        )
        + list(peer_allowed_targets or [])
    )
    ignored_targets = _dedupe_write_targets(
        [
            WriteTarget(logs_dir, "tree"),
            WriteTarget(run_dir / LOGS_DIR, "tree"),
            # The run-owned pool updates its own durable controller snapshots while
            # an agent is active. They are framework state, not writes made by the
            # agent, and must not fail the agent's process write boundary.
            WriteTarget(
                paths_mod.run_state_dir(run_dir) / paths_mod.POOL_STATUS_FILE,
                "exact",
            ),
            WriteTarget(
                paths_mod.run_state_dir(run_dir) / paths_mod.SCALE_STATE_FILE,
                "exact",
            ),
        ]
    )

    # State for a non-for_each agent step lives at <run>/.state/tasks/<step_id>/,
    # keyed by step_id. Two non-for_each steps that share an output parent
    # directory keep their state separate because the state dir does not
    # depend on the output path.
    state_dir = compute_task_state_dir(run_dir, step_def, step_vars)
    artifact_dir = compute_item_dir(effective_outputs, step_vars)
    decision = decision_path(target, step_vars)
    state_dir.mkdir(parents=True, exist_ok=True)

    item_record = {"step": step_id}
    from metaproc.commands.run_parallel import (  # noqa: PLC0415 -- circular-import guard
        _resolve_retry_policy,
    )

    # An output that fails its contract is not always terminal: a stochastic producer
    # may get it right on a second pass. The ``on_invalid`` clause on the output says
    # which failures are worth another call, and the content-failure cap bounds how
    # many. Transient exit-code failures are classified below and draw the full
    # retry budget, as do subprocess timeouts. Boundary violations stay terminal.
    retry_policy = _resolve_retry_policy(step_def, spec.defaults)
    content_retry_cap = max_retries_for(FailureClass.INVALID_OUTPUT, retry_policy.max_retries)
    attempt = 1
    output_failure_feedback: Sequence[OutputFailure] = ()
    content_retry_prev = False
    prev_failed_outputs: set[str] = set()
    before_decision: DecisionStamp | None = None
    before_outputs: dict[str, tuple[Path, DecisionStamp | None]] = {}
    try:
        pool_dispatch = _bind_pool_dispatch(
            execution_context.pool_dispatch_template if execution_context is not None else None,
            adapter_type=adapter_type,
            run_dir=run_dir,
            step_id=step_id,
            out=out,
        )
    except CLIError as exc:
        out.warning(str(exc))
        log.warning("Step %s credential-pool binding failed: %s", step_id, exc)
        raise
    auth_events = EventLogger(paths_mod.runpool_step_events(run_dir, step_id))
    retry_exclude: list[tuple[str, str]] = []
    auth_events.open()

    try:
        if (
            pool_dispatch is not None
            and execution_context is not None
            and execution_context.preflight_quota_guard == "refuse"
        ):
            quota_verdict = await _run_sync(
                execution_context,
                partial(
                    check_step_preflight,
                    pool_dispatch.coordinator.backend,
                    adapter=pool_dispatch.adapter,
                    step_id=step_id,
                    fan_out_size=1,
                    posture=cast(GuardPosture, execution_context.preflight_quota_guard),
                ),
            )
            if quota_verdict.status == "refuse":
                error = (
                    f"Step '{step_id}': scalar quota gate refused launch: {quota_verdict.message}"
                )
                out.warning(error)
                raise CLIError(error)
        while True:
            # Capture repeat freshness baselines before launch. Within-pass content
            # retries keep baselines anchored for outputs that already succeeded on the
            # prior clean attempt, while re-snapshotting any output that failed (so the
            # retry must rewrite it). Operational/crash retries always reset every
            # baseline so partial bytes from a crashed attempt can never satisfy freshness.
            if not content_retry_prev:
                before_decision = decision_stamp(
                    decision, label="repeat.until output", allow_unreadable=True
                )
                before_outputs = preservation_stamps(target, step_vars, allow_unreadable=True)
            else:
                decision_name = target.repeat.until if target.repeat else target.decision_output
                if decision_name is not None and decision_name in prev_failed_outputs:
                    before_decision = decision_stamp(
                        decision, label="repeat.until output", allow_unreadable=True
                    )
                for failed_name in prev_failed_outputs:
                    if failed_name in before_outputs:
                        failed_path = before_outputs[failed_name][0]
                        before_outputs[failed_name] = (
                            failed_path,
                            decision_stamp(
                                failed_path,
                                label=f"preserved output '{failed_name}'",
                                allow_unreadable=True,
                            ),
                        )
            # Reset per attempt: an anomaly accepted on an attempt that went on to fail
            # describes that attempt, not the retry that replaced it.
            accepted_anomalies: list[str] = []
            # When the run pool admitted this attempt's process, when a pool ran it.
            process_admitted_at: float | None = None
            # Each retry keeps its own log, so the attempt that failed its contract stays
            # readable beside the one that replaced it.
            attempt_log_path = (
                log_path
                if attempt == 1
                else log_path.with_name(f"{log_path.stem}-attempt{attempt}{log_path.suffix}")
            )

            # Write the prompt before asking the adapter to build its command. Adapters that
            # inline prompt contents (notably codex-cli) must receive a real, readable path;
            # a synthetic placeholder makes the run fail before dispatch.
            ts = datetime.now(tz=UTC).strftime("%H%M%S")
            if target.repeat or target.pass_key:
                ts += f"-pass{step_vars['step.iteration']}"
            prompt_file = logs_dir / f"prompt-{step_id}-attempt{attempt}-{ts}.txt"
            attempt_prompt = append_output_failure_feedback(
                resolved_prompt, output_failure_feedback
            )
            atomic_write_text(prompt_file, attempt_prompt)

            cmd = adapter_obj.build_command(prompt_file, runtime_config, step_vars)
            env = adapter_obj.prepare_env(agent_seed_env(), runtime_config)
            if target.env:
                env.update({k: resolve_templates(v, step_vars) for k, v in target.env.items()})
            cwd = adapter_obj.working_directory(runtime_config)
            timeout_s = runtime_config.get("timeout_s")
            timeout_val = int(str(timeout_s)) if timeout_s is not None else None

            lease = None
            running_record: StatusRecord | None = None

            async def _complete_auth_attempt(
                error_str: str | None,
                session_log_path: Path = attempt_log_path,
                attempt_number: int = attempt,
            ) -> AuthFailureClassification | None:
                nonlocal lease
                if lease is None or pool_dispatch is None:
                    return None
                completed_lease = lease
                lease = None
                event_logger = auth_events

                def _emit_cancelled_outcome(
                    result: tuple[AuthFailureClassification | None, AuthOutcome],
                ) -> None:
                    _classification, cancelled_outcome = result
                    event_logger.auth_outcome(dataclasses.asdict(cancelled_outcome))

                classification, outcome = await _run_sync(
                    execution_context,
                    partial(
                        complete_slot,
                        pool_dispatch,
                        completed_lease,
                        error_str=error_str,
                        session_log_path=session_log_path,
                        retry_count=attempt_number - 1,
                        retry_exclude=retry_exclude,
                    ),
                    on_cancelled_result=_emit_cancelled_outcome,
                )
                event_logger.auth_outcome(dataclasses.asdict(outcome))
                return classification

            try:
                use_filter = adapter_type == "pi-cli"
                # A step without for_each still launches a real agent process, so it takes a
                # host slot like any pool-launched attempt. Without this, N orchestrators on
                # one machine cannot see each other's scalar launches at all.
                scalar_resource_config = target.resources or runtime_config
                scalar_pool = (
                    execution_context.agent_pool(
                        resource_config=scalar_resource_config,
                        execution_profile=effective_execution_profile,
                    )
                    if execution_context is not None
                    else None
                )
                # A leaf under the run-owned pool takes its host slot inside the pool once
                # the pool admits its process; any other local leaf takes one here.
                host_limit = (
                    resolve_host_max_concurrency(
                        scalar_resource_config, default=SCALAR_DEFAULT_HOST_LIMIT
                    )
                    if scalar_pool is None
                    else 0
                )
                pool_kill_reason: str | None = None
                timed_out = False
                boundary_before = None
                try:
                    async with _leaf_slot(execution_context if scalar_pool is None else None):
                        async with admitted_launch(
                            event_logger=auth_events,
                            enabled=backend_name == "local" and scalar_pool is None,
                            limit=host_limit,
                            label=f"{run_id}/{step_id}",
                            pool_id=f"run-process:{run_id}",
                            metadata={
                                "backend": backend_name,
                                "step_id": step_id,
                                "mode": "agent",
                            },
                        ):
                            if pool_dispatch is not None:

                                def _complete_cancelled_acquisition(
                                    cancelled_lease: SlotLease,
                                    *,
                                    session_log_path: Path = attempt_log_path,
                                    attempt_number: int = attempt,
                                ) -> None:
                                    counts = pool_dispatch.coordinator.active_counter.snapshot()
                                    active_for_adapter = {
                                        label: count
                                        for (adapter, label), count in counts.items()
                                        if adapter == cancelled_lease.adapter
                                    }
                                    acquired_event = build_auth_lease_acquired(
                                        cancelled_lease,
                                        policy=str(pool_dispatch.strategy.policy),
                                        active_lease_count=active_for_adapter,
                                    )
                                    _classification, cancelled_outcome = complete_slot(
                                        pool_dispatch,
                                        cancelled_lease,
                                        error_str="CancelledError: cancelled before launch",
                                        session_log_path=session_log_path,
                                        retry_count=attempt_number - 1,
                                        retry_exclude=retry_exclude,
                                    )
                                    auth_events.auth_lease_acquired(acquired_event)
                                    auth_events.auth_outcome(dataclasses.asdict(cancelled_outcome))

                                try:
                                    lease = await _run_sync(
                                        execution_context,
                                        partial(
                                            acquire_slot,
                                            pool_dispatch,
                                            item=state_dir.name,
                                            attempt=attempt,
                                            item_exclude=tuple(retry_exclude),
                                            session_log_path=attempt_log_path,
                                        ),
                                        on_cancelled_result=_complete_cancelled_acquisition,
                                    )
                                except PoolSlotUnavailableError as exc:
                                    error = f"Step '{step_id}': {exc}"
                                    out.warning(error)
                                    _mark_scalar_prelaunch_failure_after_retry(
                                        state_dir, error=str(exc)
                                    )
                                    raise CLIError(str(exc)) from exc
                                counts = pool_dispatch.coordinator.active_counter.snapshot()
                                active_for_adapter = {
                                    label: count
                                    for (adapter, label), count in counts.items()
                                    if adapter == lease.adapter
                                }
                                auth_events.auth_lease_acquired(
                                    build_auth_lease_acquired(
                                        lease,
                                        policy=str(pool_dispatch.strategy.policy),
                                        active_lease_count=active_for_adapter,
                                    )
                                )
                                try:
                                    env = compose_slot_env(
                                        env,
                                        lease=lease,
                                        refuse_on_keys=auth_override_refusal_keys(lease.adapter),
                                    )
                                except PoolAuthOverrideError as exc:
                                    await _complete_auth_attempt(str(exc))
                                    out.warning(f"Step '{step_id}': {exc}")
                                    _mark_scalar_prelaunch_failure_after_retry(
                                        state_dir, error=str(exc)
                                    )
                                    raise CLIError(str(exc)) from exc
                                auth_adapter = get_auth_capable(lease.adapter)
                                if auth_adapter is not None:
                                    cmd = [
                                        *cmd,
                                        *auth_adapter.debug_capture_args(lease.slot_dir),
                                    ]

                            # Capacity and credentials can wait or fail before this point.
                            # Only a launchable attempt becomes durable task history.
                            running_record = mark_running_at(
                                state_dir,
                                run_id=run_id,
                                step_id=step_id,
                                item=item_record,
                                attempt=attempt,
                            )
                            write_attempt_at(
                                state_dir,
                                AttemptRecord(
                                    run_id=run_id,
                                    step_id=step_id,
                                    item=item_record,
                                    params=dict(step_vars),
                                    outputs=resolve_record_output_paths(
                                        effective_outputs, step_vars
                                    ),
                                    runtime={
                                        "adapter_type": adapter_type,
                                        "execution_profile": effective_execution_profile,
                                        "artifact_namespace": effective_variant,
                                        "variant": effective_variant,
                                        "command": cmd,
                                    },
                                    step_hash=step_hash,
                                ),
                            )
                            boundary_before = capture_repo_snapshot(
                                process_dir, observation_zone=[run_dir]
                            )
                            launch = await _run_scalar_agent_subprocess(
                                cmd,
                                env=env,
                                cwd=cwd,
                                log_path=attempt_log_path,
                                timeout_s=timeout_val,
                                use_filter=use_filter,
                                execution_context=execution_context,
                                pool=scalar_pool,
                                run_id=run_id,
                                step_id=step_id,
                                execution_profile=effective_execution_profile,
                            )
                            exit_code = launch.exit_code
                            pool_kill_reason = launch.kill_reason
                            process_admitted_at = launch.admitted_at
                except subprocess.TimeoutExpired:
                    if running_record is None:
                        raise
                    timed_out = True
                    exit_error = f"timeout after {timeout_s}s"
                else:
                    # Read the log before compacting it: the exit code alone says nothing
                    # about why the agent died, and the answer is in the last few lines.
                    # A bare "exit code 1" also classifies as a crash, so without this the
                    # transient failures below look like a prompt that always fails.
                    exit_error: str | None = None
                    if pool_kill_reason is not None:
                        exit_error = f"RunPool killed process: {pool_kill_reason}"
                    elif exit_code != 0:
                        exit_error = f"exit code {exit_code}"
                        log_error = extract_log_error(attempt_log_path)
                        if log_error:
                            exit_error = f"{exit_error} (log: {log_error})"

                terminal_contract_error = (
                    None
                    if timed_out
                    else validate_terminal_result_log(
                        adapter_obj,
                        attempt_log_path,
                        runtime_config,
                    )
                )
                if terminal_contract_error is not None:
                    exit_error = terminal_contract_error

                # An exit code is one signal among three, and the least trustworthy of
                # them. Some adapters emit a terminal success record, write every declared
                # output, and then exit non-zero while shutting down; failing the step on
                # that discards finished work. Measured over one night: 45 attempts
                # reported success with all outputs present, and 37 steps failed
                # permanently with their completed artifacts on disk, each retry also
                # consuming a durable agent-call reservation.
                #
                # The override is deliberately narrow. The agent must claim success AND
                # the step's declared outputs must validate, so a lying adapter cannot
                # manufacture a pass, and a step with no declared outputs is never
                # rescued -- there would be nothing to check the claim against. The exit
                # code is preserved as a durable anomaly so the signal is not lost.
                #
                # A supervisor kill is never rescued. The evidence above is about exit
                # codes an adapter produces while shutting itself down, and says nothing
                # about a process this harness decided to terminate. RunPool kills for
                # reasons the agent does not get a vote on -- capacity, cancellation, a
                # breached ceiling -- and a killed process that happens to have written
                # its outputs first is still a step the harness stopped on purpose.
                # Overriding that would let the pool lose an argument with the thing it
                # supervises.
                if (
                    exit_error is not None
                    and not timed_out
                    and terminal_contract_error is None
                    and pool_kill_reason is None
                    and effective_outputs
                    and artifact_dir is not None
                    and agent_reported_success(attempt_log_path)
                ):
                    # Same sequence and same bindings as the ordinary completion path
                    # below -- repair, then conform, then validate, all against
                    # step_vars. A precheck that asked a different question than the
                    # check it stands in for would answer for a different step: only
                    # step_vars binds VARIANT and the artifact namespace, so with the
                    # parent variables an output path containing {{run.variant}} renders
                    # with the literal placeholder and validates against a path nothing
                    # writes. That misreads both ways -- it fails a rescue the evidence
                    # supports, and passes one on a file that is not the step's output.
                    for repaired in repair_declared_outputs(
                        artifact_dir, effective_outputs, variables=step_vars
                    ):
                        out.progress(f"  Step '{step_id}': repaired YAML in {repaired.name}")
                    for conformed in conform_declared_outputs(
                        artifact_dir, effective_outputs, variables=step_vars
                    ):
                        out.progress(f"  Step '{step_id}': conformed scalars in {conformed.name}")
                    if not validate_item_outputs_detailed(
                        artifact_dir, effective_outputs, variables=step_vars
                    ) and not validate_repeat_outputs(
                        target,
                        step_vars,
                        before_decision=before_decision,
                        before_outputs=before_outputs,
                    ):
                        anomaly = (
                            f"agent reported success and all declared outputs validate; "
                            f"accepted {exit_error} as a shutdown warning"
                        )
                        out.progress(f"  Step '{step_id}': {anomaly}")
                        accepted_anomalies.append(anomaly)
                        exit_error = None

                if exit_error is not None:
                    auth_classification = await _complete_auth_attempt(exit_error)
                    # Credential classification must read the sealed, original log before
                    # compaction can rewrite or gzip it. Fan-out follows the same ordering.
                    try_compact_log(attempt_log_path)
                    failure_class = classify_failure(exit_error)
                    _report_scalar_failure(
                        scalar_pool, failure_class, exit_error, admitted_at=process_admitted_at
                    )
                    # A response-body timeout returns no tokens at all and is the most
                    # retryable failure an agent produces. classify_error checks the
                    # permanent patterns first, so hard quota caps, OOM, and permission
                    # failures still fail on the first attempt; a per-minute quota
                    # refusal retries after at least one quota window.
                    verdict = classify_error(exit_error)
                    cap = max_retries_for(failure_class, retry_policy.max_retries)
                    if (
                        not auth_forces_abort(auth_classification)
                        and verdict == RetryVerdict.RETRY
                        and attempt <= cap
                    ):
                        end_status_attempt_at(
                            state_dir,
                            running_record,
                            disposition=AttemptDisposition.retryable,
                            failure_class=str(failure_class),
                            error=exit_error,
                        )
                        backoff = retry_backoff_s(failure_class, attempt, retry_policy)
                        out.progress(
                            f"  Step '{step_id}': retryable ({exit_error}), "
                            f"retry in {backoff:.0f}s (attempt {attempt}/{cap + 1})"
                        )
                        await _wait_scalar_retry_backoff(
                            scalar_pool,
                            f"{run_id}/{step_id}",
                            attempt=attempt + 1,
                            backoff_s=backoff,
                        )
                        content_retry_prev = False
                        prev_failed_outputs = set()
                        output_failure_feedback = ()
                        attempt += 1
                        continue
                    mark_failed_at(
                        state_dir,
                        error=exit_error,
                        running_record=running_record,
                        failure_class=str(failure_class),
                        attempt_disposition=(
                            AttemptDisposition.retryable
                            if verdict is RetryVerdict.RETRY
                            and not auth_forces_abort(auth_classification)
                            else AttemptDisposition.permanent
                        ),
                    )
                    return False

                if boundary_before is not None and allowed_targets:
                    boundary_after = capture_repo_snapshot(process_dir, observation_zone=[run_dir])
                    violations = filter_boundary_violations(
                        repo_changes_since(boundary_before, boundary_after),
                        allowed=allowed_targets,
                        ignored=ignored_targets,
                        base_dir=boundary_after.repo_root if boundary_after else None,
                    )
                    if violations:
                        boundary_error = (
                            "write boundary violated: "
                            f"{_format_boundary_paths(violations, base_dir=boundary_after.repo_root if boundary_after else None)}"
                        )
                        await _complete_auth_attempt(boundary_error)
                        try_compact_log(attempt_log_path)
                        mark_failed_at(
                            state_dir,
                            error=boundary_error,
                            running_record=running_record,
                        )
                        return False

                if effective_outputs and artifact_dir is not None:
                    # A freshly-emitted LLM artifact is the one input yaml_repair is scoped
                    # to: a single unquoted colon in a note should not cost the whole step.
                    for repaired in repair_declared_outputs(
                        artifact_dir, effective_outputs, variables=step_vars
                    ):
                        out.progress(f"  Step '{step_id}': repaired YAML in {repaired.name}")
                    # Then the question repair cannot ask, because it has no schema: does
                    # each scalar say the type its contract asks for? An agent writing YAML
                    # by hand has no serializer in the path, so a name like `1850` arrives
                    # as an integer.
                    for conformed in conform_declared_outputs(
                        artifact_dir, effective_outputs, variables=step_vars
                    ):
                        out.progress(f"  Step '{step_id}': conformed scalars in {conformed.name}")
                    # step_vars (not variables): only step_vars has VARIANT bound to
                    # effective_variant. Without it, output paths containing
                    # {{run.variant}} render with the literal placeholder and fpath.exists()
                    # reports false even when the agent wrote the artifact at the correct
                    # path.
                    output_failures = validate_item_outputs_detailed(
                        artifact_dir, effective_outputs, variables=step_vars
                    )
                    output_failures.extend(
                        validate_repeat_outputs(
                            target,
                            step_vars,
                            before_decision=before_decision,
                            before_outputs=before_outputs,
                            skip_outputs={f.output for f in output_failures},
                        )
                    )
                    if output_failures:
                        output_errors = [f.summary() for f in output_failures]
                        error_str = f"output validation failed: {'; '.join(output_errors)}"
                        auth_classification = await _complete_auth_attempt(error_str)
                        try_compact_log(attempt_log_path)
                        _report_scalar_failure(
                            scalar_pool,
                            FailureClass.INVALID_OUTPUT,
                            error_str,
                            admitted_at=process_admitted_at,
                        )
                        verdict = classify_output_failures(output_failures, effective_outputs)
                        if (
                            not auth_forces_abort(auth_classification)
                            and verdict == RetryVerdict.RETRY
                            and attempt <= content_retry_cap
                        ):
                            end_status_attempt_at(
                                state_dir,
                                running_record,
                                disposition=AttemptDisposition.retryable,
                                failure_class=str(FailureClass.INVALID_OUTPUT),
                                error=error_str,
                                output_failures=output_failures,
                            )
                            output_failure_feedback = output_failures
                            content_retry_prev = True
                            prev_failed_outputs = {f.output for f in output_failures}
                            backoff = compute_backoff(attempt, retry_policy)
                            out.progress(
                                f"  Step '{step_id}': retryable ({error_str}), "
                                f"retry in {backoff:.0f}s "
                                f"(attempt {attempt}/{content_retry_cap + 1})"
                            )
                            await _wait_scalar_retry_backoff(
                                scalar_pool,
                                f"{run_id}/{step_id}",
                                attempt=attempt + 1,
                                backoff_s=backoff,
                            )
                            attempt += 1
                            continue
                        mark_failed_at(
                            state_dir,
                            error=error_str,
                            running_record=running_record,
                            output_failures=output_failures,
                            failure_class=str(FailureClass.INVALID_OUTPUT),
                            attempt_disposition=(
                                AttemptDisposition.retryable
                                if verdict is RetryVerdict.RETRY
                                and not auth_forces_abort(auth_classification)
                                else AttemptDisposition.permanent
                            ),
                        )
                        return False

                await _complete_auth_attempt(None)
                try_compact_log(attempt_log_path)
                break
            except BaseException as exc:
                detail = str(exc) or type(exc).__name__
                terminal_error = f"{type(exc).__name__}: {detail}"
                if lease is not None:
                    try:
                        await _complete_auth_attempt(terminal_error)
                    except BaseException as cleanup_exc:
                        exc.add_note(
                            "credential teardown also failed: "
                            f"{type(cleanup_exc).__name__}: {cleanup_exc}"
                        )
                        log.exception(
                            "Credential teardown failed after scalar step failure for %s",
                            step_id,
                        )
                if running_record is not None:
                    disposition = (
                        AttemptDisposition.cancelled
                        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt))
                        else AttemptDisposition.lost
                    )
                    try:
                        mark_failed_at(
                            state_dir,
                            error=terminal_error,
                            running_record=running_record,
                            attempt_disposition=disposition,
                        )
                    except AttemptTerminalConflictError:
                        # A cancellation can arrive during retry backoff, after the
                        # attempt was already finalized as retryable. Preserve that
                        # immutable fact while making the mutable status projection
                        # terminal.
                        try:
                            mark_failed_at(
                                state_dir,
                                error=terminal_error,
                                running_record=running_record,
                                attempt_disposition=None,
                            )
                        except BaseException as state_exc:
                            exc.add_note(
                                "scalar status finalization also failed: "
                                f"{type(state_exc).__name__}: {state_exc}"
                            )
                            log.exception(
                                "Scalar status finalization failed for %s",
                                step_id,
                            )
                    except BaseException as state_exc:
                        exc.add_note(
                            "scalar attempt finalization also failed: "
                            f"{type(state_exc).__name__}: {state_exc}"
                        )
                        log.exception(
                            "Scalar attempt finalization failed for %s",
                            step_id,
                        )
                raise
    finally:
        auth_events.close()

    _complete_step(
        state_dir,
        running_record,
        target,
        step_vars,
        step_hash,
        before_decision=before_decision,
        before_outputs=before_outputs,
        anomalies=accepted_anomalies,
    )
    return True


def _repeat_child_current(
    target: ResolvedStep,
    iteration: int,
    *,
    spec: ProcessSpec,
    variables: dict[str, str],
    run_dir: Path,
    run_id: str,
    scope_path: tuple[str, ...],
    profiles: _PlanningProfiles,
    scope_execution_profile: str | None,
) -> bool:
    """Compare the same pass with its saved plan without replacing any child evidence."""
    child = _prepare_composite_scope(
        step_def=next(s for s in spec.steps if s.id == target.step_id),
        target=target,
        variables={**variables, "step.iteration": str(iteration)},
        run_dir=run_dir,
        run_id=run_id,
        scope_path=scope_path,
        execution_context=profiles,
        scope_execution_profile=scope_execution_profile,
        announce=False,
        out=None,
        check_only=True,
    )
    prior = read_run_plan(child.identity.run_dir)
    return (
        prior is not None
        and prior.run_id == child.identity.record_id
        and tuple(prior.scope_path) == child.identity.scope_path
        and {step.step_id: step.fingerprint for step in prior.steps}
        == {step.step_id: fingerprint_step(step) for step in child.plan.steps}
    )


def _prepare_composite_scope(
    *,
    step_def: ProcessStep,
    target: ResolvedStep,
    variables: dict[str, str],
    run_dir: Path,
    run_id: str,
    scope_path: tuple[str, ...],
    execution_context: _PlanningProfiles,
    scope_execution_profile: str | None,
    mapped_item_key: str | None = None,
    announce: bool,
    out: Any,
    check_only: bool = False,
) -> _PreparedCompositeScope:
    """Resolve one child scope through the same identity and planning path."""
    step_id = step_def.id
    child_execution_profile, profile_pinned = _composite_scope_execution_profile(
        step_def, target, scope_execution_profile
    )

    if not target.uses_path:
        raise CLIError(f"step '{step_id}': composite mode requires a resolved child process")

    child_spec_path = Path(target.uses_path)
    if not child_spec_path.exists():
        raise CLIError(f"step '{step_id}': child spec not found: {child_spec_path}")

    canonical_child_path = child_spec_path.resolve()
    active_paths = _ACTIVE_COMPOSITE_PATHS.get()
    if canonical_child_path in active_paths:
        chain = " -> ".join(path.name for path in (*active_paths, canonical_child_path))
        raise ValidationError(f"composite process cycle detected: {chain}")

    if announce:
        out.progress(f"  Step '{step_id}': loading child spec from {child_spec_path}")

    child_spec = load_process_spec(child_spec_path)
    child_process_dir = child_spec_path.parent

    mapped_ancestor = execution_context.mapped_composite_ancestor
    if mapped_ancestor is None:
        root_step_id = scope_path[0] if scope_path else step_id
        if step_def.for_each is not None:
            mapped_ancestor = ("mapped", step_id, root_step_id)
        elif step_def.repeat is not None:
            mapped_ancestor = ("repeated", step_id, root_step_id)
    if mapped_ancestor is not None:
        reuse_errors = validate_mapped_composite_reuse_policies(
            child_spec,
            enclosing_kind=mapped_ancestor[0],
            enclosing_composite=mapped_ancestor[1],
            root_step_id=mapped_ancestor[2],
        )
        if reuse_errors:
            raise ValidationError("invalid reuse policies:\n  " + "\n  ".join(reuse_errors))

    # Build child variables: start with parent variables, overlay with_ mappings.
    child_vars = dict(variables)
    if step_def.with_:
        for key, template in step_def.with_.items():
            child_vars[key] = resolve_templates(template, variables)
    if profile_pinned and child_execution_profile is not None:
        # The pinned scope answers `{{run.execution_profile}}` with its own profile, as a
        # run launched with that `--variant` would, and its descendants inherit it.
        child_vars["EXECUTION_PROFILE"] = child_execution_profile

    if step_def.for_each is not None and mapped_item_key is None:
        raise CLIError(f"mapped composite step '{step_id}' requires its canonical task item key")
    item_key = mapped_item_key
    child_components = (step_id,) if item_key is None else (step_id, item_key)
    parent_path_id = variables.get("run.id") or variables.get("RUN_ID") or run_dir.name
    child_identity = ScopeIdentity.child(
        parent_record_id=run_id,
        parent_path_id=parent_path_id,
        parent_scope_path=scope_path,
        parent_run_dir=run_dir,
        components=child_components,
    )
    child_vars = child_identity.bind_variables(child_vars)
    child_vars = expand_process_vars(child_spec, child_vars, process_dir=child_process_dir)

    child_placeholder_errors = validate_spec_placeholders(child_spec, child_vars)
    if child_placeholder_errors:
        raise CLIError(
            "child process placeholder validation failed:\n  "
            + "\n  ".join(child_placeholder_errors)
        )

    child_input_errors = validate_process_inputs(child_spec, child_vars, child_process_dir)
    if child_input_errors:
        raise CLIError(
            "child process input validation failed:\n  " + "\n  ".join(child_input_errors)
        )

    child_plan = build_plan(
        child_spec,
        child_vars,
        process_path=child_spec_path,
        adapter_override=child_execution_profile,
        artifact_namespace=target.artifact_namespace,
        profile_files=execution_context.profile_files,
        profile_model_overrides=execution_context.profile_model_overrides,
        recorded_profiles=execution_context.recorded_profiles,
        namespace_default_models=execution_context.namespace_default_models,
    )
    if target.repeat is not None:
        bind_composite_pass(target, variables, run_dir, child_plan, child_vars)
    if profile_pinned and child_plan.artifact_namespace:
        child_vars.setdefault("ARTIFACT_NAMESPACE", child_plan.artifact_namespace)
        child_vars.setdefault("VARIANT", child_plan.artifact_namespace)
    prepared = _PreparedCompositeScope(
        spec=child_spec,
        process_path=child_spec_path,
        process_dir=child_process_dir,
        plan=child_plan,
        variables=child_vars,
        identity=child_identity,
        execution_profile=child_execution_profile,
    )
    if check_only:
        refuse_changed_input_bindings(
            child_identity.run_dir, child_spec, child_vars, launch=f"Step '{step_id}'"
        )
        return prepared

    # The scope's bound inputs are checked before its first write, the plan below. A
    # scope that has published a plan has been entered before; one that has not is
    # entered for the first time and binds its inputs now.
    _enter_scope_input_bindings(
        child_identity.run_dir,
        record_id=child_identity.record_id,
        scope_path=child_identity.scope_path,
        spec=child_spec,
        variables=child_vars,
        first_entry=not (paths_mod.run_state_dir(child_identity.run_dir) / RUN_PLAN_FILE).exists(),
        launch=f"Step '{step_id}'",
        out=out,
    )
    _publish_run_plan(
        child_identity.run_dir,
        run_id=child_identity.record_id,
        scope_path=child_identity.scope_path,
        plan=child_plan,
        spec=child_spec,
        variables=child_vars,
    )

    return prepared


async def _execute_composite_step(
    *,
    step_def: ProcessStep,
    target: ResolvedStep,
    variables: dict[str, str],
    process_dir: Path,
    run_dir: Path,
    run_id: str,
    scope_path: tuple[str, ...],
    execution_context: RunExecutionContext,
    scope_execution_profile: str | None,
    mapped_item_key: str | None = None,
    out: Any,
) -> bool:
    """Execute a composite child in-process under the shared run context."""
    del process_dir
    step_id = step_def.id
    prepared = _prepare_composite_scope(
        step_def=step_def,
        target=target,
        variables=variables,
        run_dir=run_dir,
        run_id=run_id,
        scope_path=scope_path,
        execution_context=execution_context,
        scope_execution_profile=scope_execution_profile,
        mapped_item_key=mapped_item_key,
        announce=True,
        out=out,
    )

    # A scalar composite owns one child scope. A mapped composite owns one child
    # scope per item, while every child still shares the parent's execution context.
    prepared.identity.run_dir.mkdir(parents=True, exist_ok=True)
    child_context = execution_context
    if child_context.mapped_composite_ancestor is None:
        root_step_id = scope_path[0] if scope_path else step_id
        if step_def.for_each is not None:
            child_context = dataclasses.replace(
                child_context,
                mapped_composite_ancestor=("mapped", step_id, root_step_id),
            )
        elif step_def.repeat is not None:
            child_context = dataclasses.replace(
                child_context,
                mapped_composite_ancestor=("repeated", step_id, root_step_id),
            )
    selection = execution_context.only_scope_step
    child_path = prepared.identity.scope_path
    if (
        selection is not None
        and child_path != selection
        and selection[: len(child_path)] != child_path
    ):
        # This composite is downstream of the selected step, not on the path
        # toward it. The parent already selected this branch; force its child
        # descendants without applying the path selector inside that child.
        child_context = dataclasses.replace(
            child_context,
            only_scope_step=None,
            force=not execution_context.scope_through_target,
        )

    if not target.repeat:
        return await _run_child_scope(prepared, child_context, out, step_id)

    state_dir = paths_mod.step_task_state_dir(run_dir, step_id)
    running = mark_running_at(
        state_dir, run_id=run_id, step_id=step_id, item={"step": step_id}, scope_path=scope_path
    )
    try:
        await _run_child_scope(prepared, child_context, out, step_id)
        errors = _declared_output_errors(target.outputs, variables, run_dir)
        if errors:
            raise CLIError(f"Step '{step_id}': invalid composite outputs: " + "; ".join(errors))
    except asyncio.CancelledError:
        mark_failed_at(
            state_dir,
            running_record=running,
            error="child process cancelled",
            attempt_disposition=AttemptDisposition.cancelled,
        )
        raise
    except Exception as exc:
        mark_failed_at(state_dir, running_record=running, error=str(exc))
        raise
    _complete_step(state_dir, running, target, variables, fingerprint_step(target), child=prepared)
    return True


async def _run_child_scope(
    prepared: _PreparedCompositeScope, child_context: RunExecutionContext, out: Any, step_id: str
) -> bool:
    child_path = prepared.identity.scope_path
    try:
        with (
            _track_composite_path(prepared.process_path),
            ProcessEventLogger(paths_mod.process_events_log(prepared.identity.run_dir)) as events,
        ):
            await _orchestrate(
                spec=prepared.spec,
                plan=prepared.plan,
                variables=prepared.variables,
                process_path=prepared.process_path,
                process_dir=prepared.process_dir,
                run_dir=prepared.identity.run_dir,
                run_id=prepared.identity.record_id,
                scope_path=prepared.identity.scope_path,
                execution_context=child_context,
                scope_execution_profile=prepared.execution_profile,
                out=out,
                events=events,
            )
    except CLIError as exc:
        # Surface the inner failure message; otherwise the operator sees only
        # `Step '<composite>': FAILED` with no actionable reason.
        out.progress(f"  Step '{step_id}': inner CLIError — {exc}")
        raise

    # A selected descendant evaluates only part of this child. Its unselected
    # siblings may own declared process outputs, so validate those outputs only
    # after a whole-child invocation. Selected steps still validate their own ports.
    selected_descendant = (
        child_context.only_scope_step is not None
        and len(child_context.only_scope_step) > len(child_path)
        and child_context.only_scope_step[: len(child_path)] == child_path
    )
    validation = (
        validate_process_outputs_detailed(
            prepared.spec,
            prepared.variables,
            prepared.process_dir,
            plan=prepared.plan,
        )
        if not selected_descendant
        else None
    )
    if validation is not None and validation.errors:
        error = CLIError(
            f"Step '{step_id}': child process output validation failed:\n  "
            + "\n  ".join(validation.errors),
            output_failures=validation.output_failures,
        )
        _record_process_output_failure(prepared.identity.run_dir, error)
        raise error

    return True


def _declared_attempts(spec: ProcessSpec, step: ProcessStep) -> int:
    """Most attempts one run of an agent step makes: one plus its resolved retries.

    Exit-code and invalid-output retries share one attempt counter, so neither class can
    take a step past ``1 + max_retries`` attempts.
    """
    policy = (
        (step.for_each.retry if step.for_each is not None else None)
        or spec.defaults.retry
        or RetryPolicy()
    )
    return 1 + max(0, policy.max_retries)


def _composite_item_attempts(
    child_path: Path, *, step_id: str, seen: frozenset[Path] = frozenset()
) -> int:
    """Most attempts any agent step in one pass of a composite child can make.

    The declared per-item price is one pass with no retries; every agent step in the
    child retrying to its limit multiplies that pass by at most this number.
    """
    resolved = child_path.resolve()
    if resolved in seen:
        return 1
    child = load_process_spec(resolved)
    attempts = 1
    for child_step in child.steps:
        if child_step.mode == "agent":
            attempts = max(attempts, _declared_attempts(child, child_step))
            continue
        if child_step.mode != "composite" or child_step.uses is None:
            continue
        dep = child.deps.get(child_step.uses.removeprefix("deps."))
        if dep is None or "{{" in dep.path:
            raise CLIError(
                f"step '{step_id}': cannot derive the attempts of nested child "
                f"'{child_step.id}' in {resolved.name}; declare spend.max_attempts"
            )
        nested = Path(dep.path)
        nested = nested if nested.is_absolute() else resolved.parent / nested
        attempts = max(
            attempts,
            _composite_item_attempts(nested, step_id=step_id, seen=seen | {resolved}),
        )
    return attempts


def _prepare_mapped_dispatch(
    *,
    spec: ProcessSpec | None,
    step_def: ProcessStep,
    target: ResolvedStep,
    actionable_items: int,
    execution_context: RunExecutionContext | None,
    out: Any,
) -> MappedDispatch | None:
    """Check a priced step's worst case against the cap, then gate its dispatch.

    Runs after reuse has decided which items are actionable and before any of them
    starts, so a refusal costs nothing and a resume is priced only for the work it will
    actually do. Returns the per-item gate the in-run stop and the breaker share, or
    ``None`` when the run has no cap and the step no breaker.
    """
    ledger = execution_context.spend_ledger if execution_context is not None else None
    breaker = target.fan_out.breaker if target.fan_out is not None else None
    spend = target.spend
    if spend is not None and actionable_items > 0:
        if spend.max_attempts is not None:
            attempts = spend.max_attempts
        elif target.mode == "composite":
            if not target.uses_path:
                raise CLIError(f"step '{target.step_id}': composite has no resolved child")
            attempts = _composite_item_attempts(Path(target.uses_path), step_id=target.step_id)
        elif spec is not None:
            attempts = _declared_attempts(spec, step_def)
        else:
            attempts = 1
        worst = SpendCeiling(
            actionable_items=actionable_items,
            max_attempts=attempts,
            per_item_usd=spend.per_item_usd,
        )
        if ledger is None:
            out.warning(
                f"Step '{target.step_id}': worst case {worst.usd:.2f} USD "
                f"({actionable_items} items x {attempts} attempts x "
                f"{spend.per_item_usd:g} USD) is not capped; pass --max-spend-usd to cap it"
            )
        else:
            check_worst_case(ledger, step_id=target.step_id, worst=worst, source=spend.source)
            out.progress(
                f"  Step '{target.step_id}': worst case {worst.usd:.2f} USD plus "
                f"{ledger.measured_usd:.2f} USD measured is within the "
                f"{ledger.cap_usd:.2f} USD spend cap"
            )
    if ledger is None and breaker is None:
        return None
    return MappedDispatch(step_id=target.step_id, ledger=ledger, breaker=breaker)


def _recorded_spend_cap(value: object) -> float | None:
    """Read ``max_spend_usd`` as ``run-config.yaml`` holds it: a number, or its string."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    try:
        return float(str(value))
    except ValueError as exc:
        raise CLIError(f"run-config.yaml records an unreadable max_spend_usd: {value!r}") from exc


def _resolve_spend_cap(
    spec: ProcessSpec,
    *,
    run_dir: Path,
    flag: float | None,
    cloud: bool,
) -> float | None:
    """Return the cap this launch runs with, or refuse a launch that needs one.

    The flag wins; a resume without it keeps the cap its run recorded; a run with
    neither takes the process's declared default. A process that declares the cap
    required refuses a launch left with none, before any step runs. A cloud
    submission leaves this decision to the orchestrator and its run record.
    """
    if flag is not None and flag <= 0:
        raise ValidationError(f"--max-spend-usd must be positive, got {flag:g}")
    if cloud:
        if flag is not None:
            raise ValidationError(
                "--max-spend-usd is not forwarded to a --cloud orchestrator; launch the "
                "orchestrator on this host or run without a cap"
            )
        return None
    cap = flag
    config_path = paths_mod.run_config_file(run_dir)
    if cap is None and config_path.exists():
        cap = _recorded_spend_cap(_read_run_config(config_path).get("max_spend_usd"))
    policy = spec.spend_cap
    if cap is None and policy is not None:
        cap = policy.default_usd
    if cap is None and policy is not None and policy.required:
        raise ValidationError(
            f"process '{spec.name}' requires a spend cap: pass --max-spend-usd, "
            "or resume a run that recorded one"
        )
    return cap


def _observe_spend(ledger: SpendLedger, root: Path, *, out: Any) -> None:
    """Count the spend a finished task left under *root* toward the run's cap.

    A failure to read a log must not replace the task's own outcome, so it is reported
    rather than raised; the ledger then undercounts that task until a later scan.
    """
    try:
        _ = ledger.observe(root)
    except Exception as exc:  # noqa: BLE001 - measurement cannot replace the task outcome
        log.exception("spend ledger could not read %s", root)
        out.warning(f"Spend ledger could not read {root}: {exc}")


async def _execute_composite_fan_out_step(
    *,
    step_def: ProcessStep,
    target: ResolvedStep,
    variables: dict[str, str],
    process_dir: Path,
    run_dir: Path,
    run_id: str,
    scope_path: tuple[str, ...],
    execution_context: RunExecutionContext,
    scope_execution_profile: str | None,
    events: ProcessEventLogger | None = None,
    out: Any,
) -> bool:
    """Map one child process scope per item without launching child orchestrators."""
    step_id = step_def.id
    fan_out = target.fan_out
    assert fan_out is not None
    for_each = step_def.for_each
    assert for_each is not None
    if execution_context.backend_name == "gcp-worker":
        raise CLIError(
            f"mapped composite step '{step_id}' does not yet support gcp-worker; "
            "run the orchestrator on one host or use agent/code fan-out for partitioned work"
        )

    source_path = Path(fan_out.source)
    if not source_path.exists():
        raise CLIError(f"source file not found: {source_path}")
    try:
        discovery = discover_items_from_source(
            source_path,
            step_def,
            output_paths=target.outputs or None,
            params=variables,
            validate_outputs=True,
            run_dir=run_dir,
            expected_run_id=run_id,
        )
    except (TypeError, ValueError) as exc:
        raise CLIError(str(exc)) from exc

    _refresh_run_plan_item_keys(
        run_dir,
        target=target,
        step_def=step_def,
        variables=variables,
        item_contexts=discovery.nonterminal_contexts(),
    )

    item_contexts = list(discovery.actionable_contexts)
    retained_count = sum(item.reason != "terminal" for item in discovery.filtered_items)
    selection = execution_context.only_scope_step
    batch_paths = execution_context.only_scope_steps if not scope_path else ()
    batch_by_key = {path[1]: path for path in batch_paths}
    selected_item: str | None = None
    if (
        selection is not None
        and selection[: len(scope_path) + 1] == (*scope_path, step_id)
        and len(selection) > len(scope_path) + 1
    ):
        selected_item = selection[len(scope_path) + 1]
        candidates = [(item_context, None) for item_context in discovery.actionable_contexts] + [
            (item.context, item.reason) for item in discovery.filtered_items
        ]
        matches = [
            (item_context, reason)
            for item_context, reason in candidates
            if compute_task_state_dir(run_dir, step_def, {**variables, **item_context}).name
            == selected_item
        ]
        if len(matches) != 1 or matches[0][1] == "terminal":
            raise CLIError(
                f"selected scope item {selected_item!r} is absent or terminal in step {step_id!r}"
            )
        item_contexts = [matches[0][0]]
        retained_count = len(candidates) - 1
    if batch_paths:
        candidates = [(context, None) for context in discovery.actionable_contexts] + [
            (item.context, item.reason) for item in discovery.filtered_items
        ]
        item_contexts = []
        for key in batch_by_key:
            matches = [
                (context, reason)
                for context, reason in candidates
                if compute_task_state_dir(run_dir, step_def, {**variables, **context}).name == key
            ]
            if len(matches) != 1 or matches[0][1] == "terminal":
                raise CLIError(
                    f"selected scope item {key!r} is absent, duplicate, or terminal "
                    f"in step {step_id!r}"
                )
            item_contexts.append(matches[0][0])
        retained_count = len(candidates) - len(batch_by_key)
    for filtered_item in discovery.filtered_items:
        if selected_item is not None or batch_paths:
            continue
        if filtered_item.reason not in {"completed", "cached"}:
            continue
        item_context = filtered_item.context
        item_vars = {**variables, **item_context}
        state_dir = compute_task_state_dir(run_dir, step_def, item_vars)
        prepared = _prepare_composite_scope(
            step_def=step_def,
            target=target,
            variables=item_vars,
            run_dir=run_dir,
            run_id=run_id,
            scope_path=scope_path,
            execution_context=execution_context,
            scope_execution_profile=scope_execution_profile,
            mapped_item_key=state_dir.name,
            announce=False,
            out=out,
        )
        child_output_errors = validate_process_outputs(
            prepared.spec,
            prepared.variables,
            prepared.process_dir,
            plan=prepared.plan,
        )
        if child_output_errors:
            retained_count -= 1
            item_contexts.append(item_context)
            out.progress(
                f"  Step '{step_id}' item '{state_dir.name}': declared child output "
                "is no longer valid; rerunning the child scope"
            )

    if not item_contexts:
        out.progress(f"  Step '{step_id}': no actionable items ({retained_count} retained)")
        return True

    try:
        for item_context in item_contexts:
            item_vars = {**variables, **item_context}
            validate_step_inputs_exist(
                target.inputs,
                item_vars,
                context=f"step '{step_id}' for {fan_out.bind}={item_context[fan_out.bind]}",
            )
    except ValueError as exc:
        raise CLIError(str(exc)) from exc

    out.progress(
        f"  Step '{step_id}': {len(item_contexts)} actionable item scopes "
        f"({retained_count} retained)"
    )
    dispatch = _prepare_mapped_dispatch(
        spec=None,
        step_def=step_def,
        target=target,
        actionable_items=len(item_contexts),
        execution_context=execution_context,
        out=out,
    )
    step_hash = fingerprint_step(target)

    async def _invoke(_step_id: str, item_vars: dict[str, str]) -> bool:
        item_started = time.monotonic()
        state_dir = compute_task_state_dir(run_dir, step_def, item_vars)
        item_key = state_dir.name
        item_selection = batch_by_key.get(item_key, selection)
        item_execution_context = (
            dataclasses.replace(
                execution_context, only_scope_step=item_selection, only_scope_steps=()
            )
            if batch_paths
            else execution_context
        )
        if events is not None:
            events.item_start(step_id, item_key, worker_id=_current_worker_id())

        def _emit_terminal(error: str | None = None) -> None:
            if events is None:
                return
            elapsed_s = time.monotonic() - item_started
            worker_id = _current_worker_id()
            if error is None:
                events.item_complete(
                    step_id,
                    item_key,
                    elapsed_s=elapsed_s,
                    worker_id=worker_id,
                )
            else:
                events.item_fail(
                    step_id,
                    item_key,
                    error=error,
                    elapsed_s=elapsed_s,
                    failure_class=str(classify_failure(error)),
                    worker_id=worker_id,
                )

        state_dir.mkdir(parents=True, exist_ok=True)
        item_record = {
            field: item_vars[field] for field in for_each.bind_fields if field in item_vars
        }
        running_record = mark_running_at(
            state_dir,
            run_id=run_id,
            step_id=step_id,
            item=item_record,
            item_key=state_dir.name,
            scope_path=(*scope_path, step_id, state_dir.name),
        )
        try:
            succeeded = await _execute_composite_step(
                step_def=step_def,
                target=target,
                variables=item_vars,
                process_dir=process_dir,
                run_dir=run_dir,
                run_id=run_id,
                scope_path=scope_path,
                execution_context=item_execution_context,
                scope_execution_profile=scope_execution_profile,
                mapped_item_key=state_dir.name,
                out=out,
            )
        except asyncio.CancelledError:
            error = "mapped child process cancelled"
            mark_failed_at(
                state_dir,
                error=error,
                running_record=running_record,
                attempt_disposition=AttemptDisposition.cancelled,
            )
            _emit_terminal(error)
            raise
        except CLIError as exc:
            error = str(exc)
            mark_failed_at(
                state_dir,
                error=error,
                running_record=running_record,
                output_failures=list(exc.output_failures),
                failure_class=(
                    str(FailureClass.INVALID_OUTPUT)
                    if exc.output_failures
                    else str(classify_failure(error))
                ),
            )
            _emit_terminal(error)
            return False
        except Exception as exc:
            error = f"child process raised {type(exc).__name__}: {exc}"
            out.progress(f"  Step '{step_id}' item '{state_dir.name}': {error}")
            mark_failed_at(
                state_dir,
                error=error,
                running_record=running_record,
                failure_class=str(classify_failure(error)),
            )
            _emit_terminal(error)
            return False
        except BaseException as exc:
            error = f"child process aborted with {type(exc).__name__}: {str(exc) or 'no detail'}"
            mark_failed_at(
                state_dir,
                error=error,
                running_record=running_record,
                failure_class=str(classify_failure(error)),
                attempt_disposition=(
                    AttemptDisposition.cancelled
                    if isinstance(exc, KeyboardInterrupt)
                    else AttemptDisposition.lost
                ),
            )
            _emit_terminal(error)
            raise

        if not succeeded:
            error = "child process failed"
            mark_failed_at(
                state_dir,
                error=error,
                running_record=running_record,
                failure_class=str(classify_failure(error)),
            )
            _emit_terminal(error)
            return False

        artifact_dir = compute_item_dir(target.outputs, item_vars)
        # The mapped item's ports describe its whole child process. A selected
        # descendant can finish while later child outputs are intentionally absent.
        selected_descendant = (
            item_selection is not None
            and len(item_selection) > len((*scope_path, step_id, state_dir.name))
            and item_selection[: len((*scope_path, step_id, state_dir.name))]
            == (*scope_path, step_id, state_dir.name)
        )
        if target.outputs and artifact_dir is not None and not selected_descendant:
            output_failures = validate_item_outputs_detailed(
                artifact_dir,
                target.outputs,
                variables=item_vars,
            )
            if output_failures:
                mark_failed_at(
                    state_dir,
                    error=(
                        "output validation failed: "
                        + "; ".join(failure.summary() for failure in output_failures)
                    ),
                    running_record=running_record,
                    output_failures=output_failures,
                    failure_class=str(FailureClass.INVALID_OUTPUT),
                )
                _emit_terminal(
                    "output validation failed: "
                    + "; ".join(failure.summary() for failure in output_failures)
                )
                return False

        if selected_descendant:
            # Keep the selected child's validated result in its own scope. This
            # mapped item is not a full success for fan-in or output projection.
            mark_deferred_at(state_dir, running_record=running_record)
        else:
            completed = mark_completed_at(state_dir, running_record=running_record)
            write_result_at(
                state_dir,
                ResultRecord(
                    run_id=run_id,
                    step_id=step_id,
                    attempt_id=completed.attempt_id,
                    state="completed",
                    validated=True,
                    outputs=resolve_record_output_paths(target.outputs, item_vars),
                    published_at=completed.completed_at or _now_iso(),
                    step_hash=step_hash,
                ),
            )
        _emit_terminal()
        return True

    ledger = execution_context.spend_ledger

    async def _invoke_and_measure(invoked_step_id: str, item_vars: dict[str, str]) -> bool:
        try:
            return await _invoke(invoked_step_id, item_vars)
        finally:
            if ledger is not None:
                item_key = compute_task_state_dir(run_dir, step_def, item_vars).name
                _observe_spend(ledger, run_dir / step_id / item_key, out=out)

    succeeded, total = await run_fan_out(
        item_contexts=item_contexts,
        variables=variables,
        invoke=_invoke_and_measure,
        step_id=step_id,
        # A mapped composite is a cheap structural scope. Executable leaves inside
        # every scope acquire the run-owned admission authority themselves; making
        # the scope acquire that capacity would strand a slot while it waits between
        # child stages and can deadlock at a run limit of one.
        max_concurrency=_mapped_scope_concurrency(execution_context.max_concurrency),
        step_concurrency=fan_out.max_concurrency,
        dispatch=dispatch,
    )
    if succeeded != total:
        out.progress(f"  Step '{step_id}': {total - succeeded} of {total} item scopes failed")
    if dispatch is not None:
        dispatch.raise_if_stopped()
    return succeeded == total


def _current_worker_id() -> str | None:
    """Return the current worker id from env, if any."""
    worker_id = MetaprocEnv.METAPROC_WORKER_ID.read_str(default="")
    return worker_id or None


def _emit_fan_out_item_starts(
    events: ProcessEventLogger,
    *,
    step_id: str,
    each: str,
    item_contexts: list[dict[str, str]],
) -> None:
    """Emit one item_start event per item dispatched to a fan-out step."""
    worker_id = _current_worker_id()
    for item_context in item_contexts:
        events.item_start(step_id, item_context[each], worker_id=worker_id)


def _emit_fan_out_item_results(
    events: ProcessEventLogger,
    *,
    step_id: str,
    results: list[tuple[str, int]],
) -> None:
    """Emit one item_complete or item_fail event per finished fan-out item."""
    worker_id = _current_worker_id()
    for item, exit_code in results:
        if exit_code == 0:
            events.item_complete(step_id, item, worker_id=worker_id)
        else:
            events.item_fail(
                step_id,
                item,
                error=f"exit code {exit_code}",
                worker_id=worker_id,
            )


def _finish_deferred_fan_out_attempts(
    *,
    results: list[tuple[str, int]],
    item_contexts: list[dict[str, str]],
    each: str,
    variables: dict[str, str],
    step_def: ProcessStep,
    step_id: str,
    run_dir: Path,
    run_id: str,
    outputs: dict[str, IOSpec],
    boundary_error: str | None,
    step_hash: str | None,
) -> list[tuple[str, int]]:
    """Finalize successful pool attempts after step-wide boundary validation."""
    contexts = {context[each]: context for context in item_contexts}
    if len(contexts) != len(item_contexts):
        raise ValueError(f"step {step_id!r} has duplicate {each!r} values")

    finalized: list[tuple[str, int]] = []
    for item, exit_code in results:
        if exit_code != 0:
            finalized.append((item, exit_code))
            continue
        item_context = contexts.get(item)
        if item_context is None:
            raise ValueError(f"step {step_id!r} returned unknown {each}={item!r}")
        item_vars = {**variables, **item_context}
        state_dir = compute_task_state_dir(run_dir, step_def, item_vars)
        status = read_status_at(state_dir)
        if status is not None and status.state == "completed":
            validate_task_status_identity_at(
                state_dir,
                status,
                run_id=run_id,
                step_id=step_id,
                item_key=state_dir.name,
            )
            # Reuse and pre-spawn recovery can return an already-accepted task in the
            # pool result set. The boundary snapshot starts after reused output existed,
            # so this validator must neither re-finalize nor downgrade that attempt.
            finalized.append((item, 0))
            continue
        if status is None or status.state != "running":
            state = "missing" if status is None else status.state
            raise ValueError(
                f"step {step_id!r} cannot finalize {each}={item!r} from state {state!r}"
            )
        if boundary_error is not None:
            mark_failed_at(
                state_dir,
                error=boundary_error,
                running_record=status,
                failure_class=str(classify_failure(boundary_error)),
            )
            finalized.append((item, 1))
            continue

        completed = mark_completed_at(state_dir, running_record=status)
        write_result_at(
            state_dir,
            ResultRecord(
                run_id=run_id,
                step_id=step_id,
                attempt_id=completed.attempt_id,
                state="completed",
                validated=True,
                outputs=resolve_record_output_paths(outputs, item_vars),
                published_at=completed.completed_at or _now_iso(),
                step_hash=step_hash,
            ),
        )
        finalized.append((item, 0))
    return finalized


async def _execute_fan_out_step(
    *,
    spec: ProcessSpec,
    step_def: ProcessStep,
    target: ResolvedStep,
    variables: dict[str, str],
    process_path: Path,
    process_dir: Path,
    run_dir: Path,
    run_id: str,
    backend_name: str,
    max_concurrency: int | None,
    initial_concurrency: int | None = None,
    num_workers: int,
    machine_type: str,
    spot: bool,
    variant_override: str | None,
    execution_context: RunExecutionContext | None = None,
    peer_allowed_targets: list[WriteTarget] | None = None,
    events: ProcessEventLogger | None = None,
    out: Any,
    pool_dispatch_template: PoolDispatchConfig | None = None,
    auth_flags: AuthPoolFlags = AuthPoolFlags(),
    preflight_quota_guard: str = "warn",
) -> bool:
    """Execute a mode:agent step with for_each (fan-out). Returns True on success."""

    step_id = target.step_id
    step_hash = fingerprint_step(target)
    merged = merge_defaults(step_def, spec.defaults)
    assert target.fan_out is not None
    each = target.fan_out.bind

    adapter_type = target.adapter.type
    merged_config = dict(target.adapter.config)
    if merged.get("max_budget_usd") is not None:
        merged_config.setdefault("max_budget_usd", merged["max_budget_usd"])
    runtime_config = cast("dict[str, object]", resolve_runtime_config(merged_config, variables))

    derived_variant = derive_variant(
        adapter_type,
        runtime_config,
        default_models=(
            execution_context.namespace_default_models if execution_context is not None else None
        ),
    )
    effective_execution_profile = (
        target.execution_profile
        or step_def.execution_profile
        or variant_override
        or derived_variant
    )
    effective_variant = (
        target.artifact_namespace
        or step_def.artifact_namespace
        or step_def.variant
        or variant_override
        or derived_variant
    )
    step_vars = dict(variables)
    step_vars["EXECUTION_PROFILE"] = effective_execution_profile
    step_vars["ARTIFACT_NAMESPACE"] = effective_variant
    step_vars["VARIANT"] = effective_variant

    effective_outputs = target.outputs
    effective_batch_size = resolve_batch_size(step_def)

    # Fan-out source is resolved at plan-build time from for_each.over.
    resolved_source = target.fan_out.source
    if not resolved_source:
        raise CLIError(f"step '{step_id}' has for_each but no resolved source")

    source_path = Path(resolved_source)
    if not source_path.exists():
        raise CLIError(f"source file not found: {source_path}")

    discovery = discover_items_from_source(
        source_path,
        step_def,
        output_paths=effective_outputs or None,
        params=step_vars,
        validate_outputs=True,
        run_dir=run_dir,
        expected_run_id=run_id,
    )
    _refresh_run_plan_item_keys(
        run_dir,
        target=target,
        step_def=step_def,
        variables=step_vars,
        item_contexts=discovery.nonterminal_contexts(),
    )
    item_contexts = discovery.actionable_contexts
    if not item_contexts:
        out.progress(f"  Step '{step_id}': no actionable items (all completed)")
        return True

    try:
        for item_context in item_contexts:
            item_vars = dict(step_vars)
            item_vars.update(item_context)
            validate_step_inputs_exist(
                target.inputs,
                item_vars,
                context=f"step '{step_id}' for {each}={item_context[each]}",
            )
    except ValueError as exc:
        raise CLIError(str(exc)) from exc

    out.progress(
        f"  Step '{step_id}': {len(item_contexts)} actionable items "
        f"({len(discovery.filtered_items)} filtered)"
    )
    # The run pool schedules an agent fan-out's items itself, so this path takes the
    # pre-dispatch worst-case check only; the in-run stop and the breaker gate mapped
    # composite and code steps.
    _ = _prepare_mapped_dispatch(
        spec=spec,
        step_def=step_def,
        target=target,
        actionable_items=len(item_contexts),
        execution_context=execution_context,
        out=out,
    )

    # ── gcp-worker dispatch path ─────────────────────────────────
    if backend_name == "gcp-worker":
        return await _execute_gcp_worker_dispatch(
            item_contexts=item_contexts,
            each=each,
            step_id=step_id,
            process_path=process_path,
            variables=step_vars,
            run_dir=run_dir,
            num_workers=num_workers,
            max_concurrency=max_concurrency,
            initial_concurrency=initial_concurrency,
            machine_type=machine_type,
            spot=spot,
            variant=effective_variant,
            adapter_config=merged_config,
            max_retries=(
                cast(
                    "int | None",
                    cast("dict[str, object]", merged.get("retry", {})).get("max_retries"),
                )
                if isinstance(merged.get("retry"), dict)
                else None
            ),
            auth_flags=auth_flags,
            target=target,
            run_id=run_id,
            out=out,
        )

    # Deferred: metaproc.commands.run_parallel imports metaproc.cli, which
    # imports this module — keep these local to break the cycle.
    from metaproc.commands.run_parallel import (  # noqa: PLC0415 -- circular-import guard
        _resolve_retry_policy,
        _run_agent_pool,
    )

    retry_policy = _resolve_retry_policy(step_def, spec.defaults)

    # Check if adapter needs GCP token
    _needs_gcloud_token = (
        adapter_type == "pi-cli"
        and str(merged_config.get("provider", "")).startswith("vertex")
        and backend_name == "local"
    )

    def _refresh_gcloud_token() -> None:
        if not _needs_gcloud_token:
            return

        try:
            merged_config["api_key"] = resolve_gcp_token()
        except Exception:
            merged_config.pop("api_key", None)
            raise

    # Pre-flight
    preflight_results = run_preflight(needs_gcloud=_needs_gcloud_token)
    failures = [msg for ok, msg in preflight_results if not ok]
    if failures:
        raise CLIError(f"Pre-flight check failed: {'; '.join(failures)}")

    # GCP worker RUNS_DIR = <mount_path>/runs (runs/ subdirectory, not share root).
    cloud_runs_dir = resolve_gcp_worker_runs_dir(backend_name)

    allowed_runtime = collect_step_runtime_placeholders(step_def)
    optional_unset = {name for name in spec.optional_input_names if name not in step_vars}

    resolved_backend = get_backend(backend_name)
    # Per-pool isolation: each step's runner pool writes status and event
    # logs under its own step-scoped directories so concurrent pools never
    # clobber each other.
    step_state_dir_path = paths_mod.step_state_dir(run_dir, step_id)
    step_logs_dir_path = paths_mod.step_logs_dir(run_dir, step_id)
    boundary_before = capture_repo_snapshot(process_dir, observation_zone=[run_dir])
    allowed_targets = _dedupe_write_targets(
        collect_write_targets(
            step_def,
            effective_outputs,
            step_vars,
            step_scope=True,
        )
        + list(peer_allowed_targets or [])
    )
    ignored_targets = _dedupe_write_targets(
        [
            WriteTarget(step_state_dir_path, "tree"),
            WriteTarget(step_logs_dir_path, "tree"),
            WriteTarget(compute_logs_dir(spec, step_vars), "tree"),
            WriteTarget(run_dir / LOGS_DIR, "tree"),
        ]
    )
    defer_success_transition = boundary_before is not None and bool(allowed_targets)
    # Per-variant concurrency cap: adapters can declare max_concurrency in
    # their config (e.g. pi-glm-5.config.max_concurrency: 15) to set a
    # model-specific ceiling.  Takes the min of global and variant limits.
    effective_max = max_concurrency or effective_batch_size
    resource_config = target.resources or runtime_config
    adapter_max_int: int | None = None
    adapter_max = resource_config.get("max_concurrency_hint") or runtime_config.get(
        "max_concurrency"
    )
    if adapter_max is not None:
        adapter_max_int = int(str(adapter_max))
        effective_max = min(effective_max, adapter_max_int)
        out.progress(
            f"  Adapter max_concurrency={adapter_max_int} "
            f"(effective={effective_max} after global cap)"
        )

    pool_config = RunPoolConfig(
        max_concurrency=effective_max,
        initial_concurrency=initial_concurrency or 0,
        min_concurrency=1,
        estimated_process_rss_bytes=resolve_estimated_process_rss_bytes(resource_config),
        initial_memory_budget_fraction=resolve_initial_memory_budget_fraction(resource_config),
        state_dir=step_state_dir_path,
        logs_dir=step_logs_dir_path,
        external_semaphore=(
            execution_context.leaf_semaphore if execution_context is not None else None
        ),
        host_admission_enabled=backend_name == "local",
        host_admission_limit=resolve_host_max_concurrency(resource_config, default=effective_max),
        execution_profile=effective_execution_profile,
        cli_max_concurrency=max_concurrency,
        batch_size=effective_batch_size,
        profile_max_concurrency_hint=adapter_max_int,
    )

    try:
        pool_dispatch = _bind_pool_dispatch(
            pool_dispatch_template,
            adapter_type=adapter_type,
            run_dir=run_dir,
            step_id=step_id,
            out=out,
        )
    except CLIError as exc:
        out.warning(str(exc))
        log.warning("Step %s credential-pool binding failed: %s", step_id, exc)
        raise

    if events is not None:
        _emit_fan_out_item_starts(
            events,
            step_id=step_id,
            each=each,
            item_contexts=item_contexts,
        )

    # A shared controller owns the run-wide ceiling, but the former per-step
    # pool also supplied a batch-size fallback and an adapter limit. Preserve
    # those local bounds without freezing an explicit run cap that operators
    # can raise through live scaling.
    step_limits = [
        limit
        for limit in (
            target.fan_out.max_concurrency,
            effective_batch_size if max_concurrency is None else None,
            adapter_max_int,
        )
        if limit is not None
    ]

    all_results = await _run_agent_pool(
        spec=spec,
        step_def=step_def,
        step=step_id,
        each=each,
        variables=step_vars,
        scope_run_id=run_id,
        item_contexts=item_contexts,
        adapter_type=adapter_type,
        merged_config=merged_config,
        effective_outputs=effective_outputs,
        effective_variant=effective_variant,
        allowed_runtime=allowed_runtime | optional_unset,
        retry_policy=retry_policy,
        process_dir=process_dir,
        prompt_paths=target.prompt_paths,
        target_env=target.env,
        refresh_token_fn=_refresh_gcloud_token,
        pool_config=pool_config,
        backend=resolved_backend,
        out=out,
        cloud_runs_dir=cloud_runs_dir,
        pool_dispatch=pool_dispatch,
        preflight_quota_guard=preflight_quota_guard,
        step_hash=step_hash,
        defer_success_transition=defer_success_transition,
        shared_pool=(
            execution_context.agent_pool(
                resource_config=resource_config,
                execution_profile=effective_execution_profile,
            )
            if execution_context is not None
            else None
        ),
        step_concurrency=min(step_limits, default=None),
    )

    boundary_error: str | None = None
    if defer_success_transition:
        boundary_after = capture_repo_snapshot(process_dir, observation_zone=[run_dir])
        violations = filter_boundary_violations(
            repo_changes_since(boundary_before, boundary_after),
            allowed=allowed_targets,
            ignored=ignored_targets,
            base_dir=boundary_after.repo_root if boundary_after else None,
        )
        if violations:
            boundary_error = (
                "write boundary violated: "
                f"{_format_boundary_paths(violations, base_dir=boundary_after.repo_root if boundary_after else None)}"
            )
    if defer_success_transition:
        all_results = _finish_deferred_fan_out_attempts(
            results=all_results,
            item_contexts=item_contexts,
            each=each,
            variables=step_vars,
            step_def=step_def,
            step_id=step_id,
            run_dir=run_dir,
            run_id=run_id,
            outputs=effective_outputs,
            boundary_error=boundary_error,
            step_hash=step_hash,
        )

    if events is not None:
        _emit_fan_out_item_results(events, step_id=step_id, results=all_results)

    failed_count = sum(1 for _, rc in all_results if rc != 0)
    succeeded = sum(1 for _, rc in all_results if rc == 0)
    if boundary_error is not None:
        out.progress(f"  Step '{step_id}': {boundary_error}")
        return False
    out.progress(f"  Step '{step_id}': {succeeded} succeeded, {failed_count} failed")
    return failed_count == 0


async def _execute_gcp_worker_dispatch(
    *,
    item_contexts: list[dict[str, str]],
    each: str,
    step_id: str,
    process_path: Path,
    variables: dict[str, str],
    run_dir: Path,
    num_workers: int,
    max_concurrency: int | None,
    initial_concurrency: int | None = None,
    machine_type: str,
    spot: bool,
    variant: str,
    adapter_config: dict[str, object],
    max_retries: int | None,
    out: Any,
    auth_flags: AuthPoolFlags = AuthPoolFlags(),
    target: ResolvedStep | None = None,
    run_id: str | None = None,
) -> bool:
    """Dispatch a fan-out step to GCP worker VMs via worker_dispatch.

    ``auth_flags`` is the resolved auth-pool dispatch config from the
    outer full-cloud request. It is threaded explicitly through the Batch
    orchestrator and worker-dispatch legs.
    Defaults to an empty :class:`AuthPoolFlags` for legacy callers /
    tests that don't construct one — matches the worker_dispatch
    config-field default and the no-auth-pool dispatch shape.
    """

    gcp_config = build_gcp_config_from_env(machine_type=machine_type, spot=spot)

    adapter_config_json = json.dumps(adapter_config) if adapter_config else ""

    dispatch_config = WorkerDispatchConfig(
        gcp=gcp_config,
        num_workers=num_workers,
        **({"max_concurrency": max_concurrency} if max_concurrency is not None else {}),
        **({"initial_concurrency": initial_concurrency} if initial_concurrency is not None else {}),
        max_retries=max_retries,
        spot=spot,
        variant=variant,
        adapter_config_json=adapter_config_json,
        auth_flags=auth_flags,
        resolved_step=target,
        scope_run_id=run_id,
    )

    resolved = process_path.resolve()
    repo_root = Path.cwd().resolve()
    for parent in [repo_root, *repo_root.parents]:
        if (parent / ".git").exists():
            repo_root = parent
            break
    try:
        process_spec_rel = str(resolved.relative_to(repo_root))
    except ValueError:
        process_spec_rel = str(resolved)

    # If running on an NFS-backed filesystem (e.g. Filestore), pass the run
    # dir so the poll loop can read worker pool status for live progress.
    nfs_run_dir = str(run_dir) if gcp_config.filestore_server else ""

    reconciled = await reconcile_dispatched_workers(
        run_dir=run_dir,
        step=step_id,
        item_contexts=item_contexts,
        each=each,
        config=dispatch_config,
        process_spec_rel=process_spec_rel,
        variables=variables,
        out=out,
        nfs_run_dir=nfs_run_dir,
    )

    if reconciled is not None:
        results = reconciled
    else:
        results = await dispatch_to_workers(
            item_contexts=item_contexts,
            each=each,
            config=dispatch_config,
            step=step_id,
            process_spec_rel=process_spec_rel,
            variables=variables,
            out=out,
            nfs_run_dir=nfs_run_dir,
            run_dir=run_dir,
        )

    failed_count = sum(1 for r in results if r.exit_code != 0)
    succeeded = sum(1 for r in results if r.exit_code == 0)
    msg = f"  Step '{step_id}': {succeeded} worker(s) succeeded, {failed_count} failed"
    for r in results:
        if r.error_detail:
            msg += f"\n    Worker {r.worker_id}: {r.error_detail}"
    out.progress(msg)
    return failed_count == 0


async def _execute_manual_step(
    *,
    step_def: ProcessStep,
    target: ResolvedStep,
    variables: dict[str, str],
    process_path: Path,
    run_dir: Path,
    run_id: str,
    out: Any,
) -> bool:
    """Wait for a manual-step acknowledgment artifact, then validate outputs."""
    step_id = target.step_id
    step_hash = fingerprint_step(target)

    try:
        validate_step_inputs_exist(target.inputs, variables, context=f"step '{step_id}'")
    except ValueError as exc:
        raise CLIError(str(exc)) from exc

    state_dir = compute_task_state_dir(run_dir, step_def, variables)
    artifact_dir = compute_item_dir(target.outputs, variables)
    state_dir.mkdir(parents=True, exist_ok=True)
    item_record = {"step": step_id}
    item_key = state_dir.name if step_def.for_each is not None else None

    current_status = read_status_at(state_dir)
    if current_status is not None:
        validate_task_status_identity_at(
            state_dir,
            current_status,
            run_id=run_id,
            step_id=step_id,
            item_key=item_key,
        )
    running_record = (
        current_status if current_status and current_status.state == "running" else None
    )
    if (
        target.reuse_policy == "never"
        and current_status is not None
        and current_status.state == "completed"
    ):
        # A completed ``never`` manual gate must ask the operator again rather than
        # silently passing on the previous launch's acknowledgment.
        invalidate_manual_ack_at(state_dir)
        running_record = mark_running_at(
            state_dir,
            run_id=run_id,
            step_id=step_id,
            item=item_record,
            item_key=item_key,
        )
    elif running_record is None and (current_status is None or current_status.state != "completed"):
        running_record = mark_running_at(
            state_dir,
            run_id=run_id,
            step_id=step_id,
            item=item_record,
            item_key=item_key,
        )

    ack_record = read_manual_ack_at(state_dir)
    if ack_record is None:
        out.progress(
            f"  Step '{step_id}': waiting for operator acknowledgment "
            f"({state_dir / MANUAL_ACK_FILE})"
        )
        out.progress(
            "  Acknowledge with the same process vars, for example: "
            f'python -m metaproc run-step {process_path} --step {step_id} --operator "$USER"'
        )
        poll_started = time.monotonic()
        last_heartbeat = poll_started
        while ack_record is None:
            elapsed = time.monotonic() - poll_started
            if elapsed > MANUAL_ACK_TIMEOUT_S:
                raise CLIError(
                    f"step '{step_id}': manual acknowledgment not received within "
                    f"{MANUAL_ACK_TIMEOUT_S / 3600:.0f}h "
                    f"({state_dir / MANUAL_ACK_FILE})"
                )
            if time.monotonic() - last_heartbeat > MANUAL_ACK_HEARTBEAT_S:
                out.progress(
                    f"  Step '{step_id}': still waiting for operator ack "
                    f"(elapsed {elapsed / 60:.0f}m of {MANUAL_ACK_TIMEOUT_S / 3600:.0f}h ceiling)"
                )
                last_heartbeat = time.monotonic()
            await asyncio.sleep(1.0)
            ack_record = read_manual_ack_at(state_dir)

    if target.outputs and artifact_dir is not None:
        output_failures = validate_item_outputs_detailed(
            artifact_dir, target.outputs, variables=variables
        )
        if output_failures:
            output_errors = [f.summary() for f in output_failures]
            mark_failed_at(
                state_dir,
                error=f"output validation failed: {'; '.join(output_errors)}",
                running_record=running_record,
                output_failures=output_failures,
            )
            return False

    latest_status = read_status_at(state_dir)
    if latest_status is None or latest_status.state != "completed":
        completed = mark_completed_at(state_dir, running_record=running_record)
    else:
        completed = latest_status

    write_result_at(
        state_dir,
        ResultRecord(
            run_id=run_id,
            step_id=step_id,
            attempt_id=completed.attempt_id,
            state="completed",
            validated=True,
            outputs=resolve_record_output_paths(target.outputs, variables),
            published_at=completed.completed_at or _now_iso(),
            step_hash=step_hash,
        ),
    )
    out.progress(
        f"  Step '{step_id}': acknowledged by {ack_record.operator} at {ack_record.acknowledged_at}"
    )
    return True


def _cascade_invalidation(
    run_dir: Path,
    plan: Plan,
    step_id: str,
    *,
    variables: dict[str, str],
) -> list[str]:
    """Invalidate a consumer whose collected input no longer holds, and its downstream.

    The consumer's own child scopes go with it, and downstream mapped non-composite
    steps keep their completed items' records: the cascade is there to discover work
    the changed outcomes add, not to re-do item work that is already finished.
    """
    return _invalidate_downstream(
        run_dir,
        step_id,
        plan,
        variables=variables,
        invalidate_root_children=True,
        keep_downstream_mapped_items=True,
    )


def _maybe_cascade_for_code_inputs(
    run_dir: Path,
    plan: Plan,
    step: ResolvedStep,
    *,
    run_id: str,
    variables: dict[str, str],
    extra_excluded_paths: frozenset[str] = frozenset(),
    out: Any,
) -> list[str]:
    """Invalidate a completed scalar ``mode: code`` step when its declared input files changed.

    Mirrors the per-item ``item_inputs`` check for mapped code steps: legacy completions
    that predate ``item_inputs`` stay reused, while completions whose declared regular-file
    inputs changed are invalidated along with downstream steps (keeping downstream mapped
    non-composite item records intact so mapped steps only re-run affected items).
    """
    if step.mode != "code" or step.fan_out is not None or step.reuse_policy == "never":
        return []
    state_dir = paths_mod.step_task_state_dir(run_dir, step.step_id)
    record = read_status_at(state_dir)
    if record is None or record.state != "completed":
        return []
    validate_task_status_identity_at(
        state_dir,
        record,
        run_id=run_id,
        step_id=step.step_id,
        item_key=None,
    )
    check_vars = variables
    if step.repeat is not None:
        checkpoint = read_repeat_at(state_dir)
        if checkpoint is not None and checkpoint.completed > 0:
            check_vars = {**variables, "step.iteration": str(checkpoint.completed)}
    changed = _changed_item_inputs(
        target=step,
        state_dir=state_dir,
        item_vars=check_vars,
        extra_excluded_paths=extra_excluded_paths,
    )
    if not changed:
        return []
    invalidated = _invalidate_downstream(
        run_dir,
        step.step_id,
        plan,
        variables=variables,
        keep_downstream_mapped_items=True,
    )
    suffix = f" — invalidated: {', '.join(invalidated)}" if invalidated else ""
    out.progress(
        f"  Step '{step.step_id}': {', '.join(changed)} changed since it completed; "
        f"re-running{suffix}"
    )
    return invalidated


def _maybe_cascade_for_collected_inputs(
    run_dir: Path,
    plan: Plan,
    step: ResolvedStep,
    *,
    step_map: Mapping[str, ResolvedStep],
    chains_by_member: Mapping[str, list[str]],
    variables: dict[str, str],
    out: Any,
) -> list[str]:
    """Invalidate *step* and everything downstream when a ``collect:`` document it
    was last handed no longer matches what durable per-item state says now.

    ``changed_collected_inputs`` decides whether a document changed, by its outcome
    digest. Every task in the consumer's own child scopes is invalidated, whether or
    not it reads the document, since a composite's children read it through ``with:``
    paths. Downstream steps are re-entered rather than re-done: a downstream composite
    reuses its completed child steps, and a downstream mapped non-composite step keeps
    its completed items' records, so in both mapped shapes the cascade discovers new
    work without re-doing finished item work. An item whose inputs changed only in
    content is reused; ``--force`` or ``--from <step> --force`` re-does those, since
    ``--from`` alone only narrows the walk.

    No-op when the step declares no ``collect:`` input, when it has no record (it last
    ran before the record existed), or when every recorded digest matches. A record
    that is present but unreadable, including one that does not validate, counts as
    changed. Returns the step IDs whose per-task ``status.yaml`` files were renamed to
    ``.stale``.
    """
    if not declares_collected_inputs(step):
        return []
    # Only the record read is guarded: an error rebuilding the documents from per-item
    # state is not an unreadable record and propagates.
    try:
        recorded = read_collected_inputs(run_dir, step.step_id)
    except COLLECTED_INPUTS_UNREADABLE as exc:
        # Absent means a run that predates the record, which keeps its legacy reuse.
        # Present but unreadable means the step ran over outcomes this process cannot
        # compare, so it degrades the other way: re-running one consumer is the cheap
        # failure, reusing output computed over outcomes that no longer hold is the
        # bug this check exists to catch.
        state_dir = paths_mod.step_task_state_dir(run_dir, step.step_id)
        log.warning(
            "step %r: unreadable %s in %s; treating its collected inputs as changed",
            step.step_id,
            COLLECTED_INPUTS_FILE,
            state_dir,
            exc_info=True,
        )
        invalidated = _cascade_invalidation(run_dir, plan, step.step_id, variables=variables)
        suffix = f" — invalidated: {', '.join(invalidated)}" if invalidated else ""
        detail = textwrap.shorten(
            f"{type(exc).__name__}: {exc}",
            width=_UNREADABLE_RECORD_DETAIL_WIDTH,
            placeholder=" ...",
        )
        out.progress(
            f"  Step '{step.step_id}': unreadable {COLLECTED_INPUTS_FILE} in {state_dir} "
            f"({detail}); its collected inputs count as changed{suffix}"
        )
        return invalidated
    if recorded is None:
        return []
    changed = changed_collected_inputs(
        run_dir,
        step,
        step_map=step_map,
        chains_by_member=chains_by_member,
        variables=variables,
        recorded=recorded,
    )
    if not changed:
        return []
    invalidated = _cascade_invalidation(run_dir, plan, step.step_id, variables=variables)
    if invalidated:
        names = ", ".join(f"'{d.input_name}' from '{d.upstream_step}'" for d in changed)
        noun = "input" if len(changed) == 1 else "inputs"
        out.progress(
            f"  Step '{step.step_id}': collected {noun} {names} changed since the step "
            f"last ran — invalidated: {', '.join(invalidated)}"
        )
    return invalidated


async def _execute_step(
    *,
    spec: ProcessSpec,
    step_map: dict[str, ResolvedStep] | None = None,
    chains_by_member: dict[str, list[str]] | None = None,
    step_def: ProcessStep,
    target: ResolvedStep,
    variables: dict[str, str],
    process_path: Path,
    process_dir: Path,
    run_dir: Path,
    run_id: str,
    scope_path: tuple[str, ...],
    execution_context: RunExecutionContext,
    scope_execution_profile: str | None,
    peer_allowed_targets: list[WriteTarget] | None = None,
    events: ProcessEventLogger | None = None,
    out: Any,
) -> bool:
    """Dispatch a step to the correct execution path. Returns True on success."""
    step_id = target.step_id

    # Fan-in bindings are materialized from durable per-item state just before the
    # consumer runs, so the collection describes what actually happened rather than
    # what was true when the plan was built.
    collected = collected_documents(
        target,
        step_map=step_map,
        chains_by_member=chains_by_member,
        variables=variables,
        run_dir=run_dir,
    )
    for document in collected:
        document.manifest.write(document.path)
        counts = document.manifest.payload["fan_in_outcomes"]
        out.progress(
            f"  Collected '{document.input_name}' from '{document.upstream_step}': "
            f"{counts['succeeded']} succeeded, {counts['failed']} failed "
            f"of {counts['total']}"
        )
    if collected:
        record_collected_inputs(run_dir, run_id=run_id, step_id=step_id, documents=collected)
        collected_paths = execution_context.collected_input_paths | frozenset(
            paths_mod.normalize_path_key(str(document.path)) for document in collected
        )
        execution_context = dataclasses.replace(
            execution_context, collected_input_paths=collected_paths
        )

    if target.mode == "composite":
        if target.fan_out is not None:
            return await _execute_composite_fan_out_step(
                step_def=step_def,
                target=target,
                variables=variables,
                process_dir=process_dir,
                run_dir=run_dir,
                run_id=run_id,
                scope_path=scope_path,
                execution_context=execution_context,
                scope_execution_profile=scope_execution_profile,
                events=events,
                out=out,
            )
        return await _execute_composite_step(
            step_def=step_def,
            target=target,
            variables=variables,
            process_dir=process_dir,
            run_dir=run_dir,
            run_id=run_id,
            scope_path=scope_path,
            execution_context=execution_context,
            scope_execution_profile=scope_execution_profile,
            out=out,
        )

    if target.mode == "manual":
        return await _execute_manual_step(
            step_def=step_def,
            target=target,
            variables=variables,
            process_path=process_path,
            run_dir=run_dir,
            run_id=run_id,
            out=out,
        )

    if target.mode == "code":
        if target.fan_out is not None:
            return await _execute_code_fan_out_step(
                spec=spec,
                step_def=step_def,
                target=target,
                variables=variables,
                process_dir=process_dir,
                run_dir=run_dir,
                run_id=run_id,
                max_concurrency=execution_context.max_concurrency,
                execution_context=execution_context,
                out=out,
            )
        async with _leaf_slot(execution_context, target):
            return await _execute_code_step(
                spec=spec,
                step_def=step_def,
                target=target,
                variables=variables,
                process_dir=process_dir,
                run_dir=run_dir,
                run_id=run_id,
                execution_context=execution_context,
                out=out,
            )

    if target.mode == "agent":
        ledger = execution_context.spend_ledger
        try:
            return await _execute_agent_mode_step(
                spec=spec,
                step_def=step_def,
                target=target,
                variables=variables,
                process_path=process_path,
                process_dir=process_dir,
                run_dir=run_dir,
                run_id=run_id,
                execution_context=execution_context,
                scope_execution_profile=scope_execution_profile,
                peer_allowed_targets=peer_allowed_targets,
                events=events,
                out=out,
            )
        finally:
            if ledger is not None:
                _observe_spend(ledger, paths_mod.task_logs_parent_dir(run_dir, step_id), out=out)

    raise CLIError(f"step '{step_id}': unsupported mode '{target.mode}'")


async def _execute_agent_mode_step(
    *,
    spec: ProcessSpec,
    step_def: ProcessStep,
    target: ResolvedStep,
    variables: dict[str, str],
    process_path: Path,
    process_dir: Path,
    run_dir: Path,
    run_id: str,
    execution_context: RunExecutionContext,
    scope_execution_profile: str | None,
    peer_allowed_targets: list[WriteTarget] | None,
    events: ProcessEventLogger | None,
    out: Any,
) -> bool:
    """Run one agent step, mapped through the run pool or as a single task."""
    if target.fan_out is not None:
        return await _execute_fan_out_step(
            spec=spec,
            step_def=step_def,
            target=target,
            variables=variables,
            process_path=process_path,
            process_dir=process_dir,
            run_dir=run_dir,
            run_id=run_id,
            backend_name=execution_context.backend_name,
            max_concurrency=execution_context.max_concurrency,
            initial_concurrency=execution_context.initial_concurrency,
            num_workers=execution_context.num_workers,
            machine_type=execution_context.machine_type,
            spot=execution_context.spot,
            variant_override=scope_execution_profile,
            execution_context=execution_context,
            peer_allowed_targets=peer_allowed_targets,
            events=events,
            out=out,
            pool_dispatch_template=execution_context.pool_dispatch_template,
            auth_flags=execution_context.auth_flags,
            preflight_quota_guard=execution_context.preflight_quota_guard,
        )
    return await _execute_agent_step(
        spec=spec,
        step_def=step_def,
        target=target,
        variables=variables,
        process_dir=process_dir,
        run_dir=run_dir,
        run_id=run_id,
        variant_override=scope_execution_profile,
        peer_allowed_targets=peer_allowed_targets,
        backend_name=execution_context.backend_name,
        execution_context=execution_context,
        out=out,
    )


# ── Orchestration loop ────────────────────────────────────────────


def _code_item_aligned_chains(steps: Sequence[ResolvedStep]) -> list[list[str]]:
    """Return the item-aligned chains of *steps* whose members are all ``code`` steps.

    Only these run per item under their head, since the agent path carries dispatch
    machinery the chain executor does not reproduce.
    """
    modes = {step.step_id: step.mode for step in steps}
    return [
        chain
        for chain in item_aligned_chains(steps)
        if all(modes[step_id] == "code" for step_id in chain)
    ]


def _scope_selected_steps(
    steps: Sequence[ResolvedStep],
    scope_path: tuple[str, ...],
    selection: tuple[str, ...],
    *,
    through_target: bool = False,
) -> set[str]:
    """Select a canonical nested branch, through its target or its descendants."""
    step_ids = {step.step_id for step in steps}
    if scope_path == selection:
        return step_ids
    if selection[: len(scope_path)] != scope_path or len(selection) <= len(scope_path):
        raise CLIError(f"selected scope {'/'.join(selection)} is outside {'/'.join(scope_path)}")
    next_step = selection[len(scope_path)]
    if next_step not in step_ids:
        raise CLIError(
            f"selected scope step {next_step!r} does not exist in {'/'.join(scope_path) or 'root'}"
        )
    if len(selection) == len(scope_path) + 1:
        if through_target:
            # The target's transitive prerequisites must run in this scope, but
            # unrelated siblings and provider-bearing descendants must not.
            by_id = {step.step_id: step for step in steps}
            selected = {next_step}
            pending = [next_step]
            while pending:
                for needed in by_id[pending.pop()].needs:
                    if needed not in selected:
                        selected.add(needed)
                        pending.append(needed)
            return selected
        return {next_step, *downstream(steps, next_step)}
    selected_step = next(step for step in steps if step.step_id == next_step)
    if selected_step.repeat is not None:
        raise CLIError("Select the entire repeated step to preserve its iteration boundary")
    if selected_step.mode != "composite":
        raise CLIError(
            f"selected scope step {next_step!r} in {'/'.join(scope_path) or 'root'} "
            "is not composite and has no nested scope"
        )
    return {next_step}


async def _orchestrate(
    *,
    spec: ProcessSpec,
    plan: Plan,
    collection_plan: Plan | None = None,
    variables: dict[str, str],
    process_path: Path,
    process_dir: Path,
    run_dir: Path,
    run_id: str,
    scope_path: tuple[str, ...] = (),
    execution_context: RunExecutionContext,
    scope_execution_profile: str | None,
    out: Any,
    events: ProcessEventLogger,
) -> None:
    """Walk the DAG, executing independent steps in parallel via asyncio.gather().

    `scope_execution_profile` is the profile override this scope plans its composite
    children and unpinned agent leaves with: the launch `--variant` at the root, or the
    nearest enclosing composite step's `execution_profile:` below it.

    `collection_plan` is the unrestricted plan a `--only`/`--from` launch selected
    *plan* from, and defaults to *plan*. Collected fan-in documents, both the ones
    delivered and the ones the reuse comparison rebuilds, come from its step map and
    item-aligned chains, so the selection cannot change what a consumer is handed. A
    collected step outside the selection still gives the document its expected roster,
    and its chain still says where an item that never reached it stopped. Built from
    the selection instead, the document would drop that item, report a change that did
    not happen, and re-run the consumer, and the next plain resume would re-run it back.
    """
    backend_name = execution_context.backend_name
    max_concurrency = execution_context.max_concurrency
    skip_steps = execution_context.skip_steps if not scope_path else frozenset()
    selection = execution_context.only_scope_step
    batch_paths = execution_context.only_scope_steps if not scope_path else ()
    status_selection = selection
    status_mode = "through" if execution_context.scope_through_target else "downstream"
    if batch_paths:
        digest = hashlib.sha256(
            "\n".join("/".join(path) for path in batch_paths).encode()
        ).hexdigest()[:16]
        status_selection = (batch_paths[0][0], f"batch-{digest}")
    force = execution_context.force or (
        selection is not None
        and scope_path == selection
        and not execution_context.scope_through_target
    )
    # A scope is a DAG, not a step. Its independent branches answer to the same policy
    # as the root walk: a failure blocks its true dependents through `propagate_failure`
    # and leaves the rest of the graph to run, and the scope still reports failed at the
    # end. Abandoning the level walk on the first failure would discard sibling work that
    # never depended on the failure, which in a mapped per-item scope means one step
    # losing an unrelated branch's output for the whole item.
    # `--continue-on-step-failure` stays additive, so `--no-continue-on-error` still
    # fails the root fast while keeping scopes going.
    continue_on_error = execution_context.continue_on_error or (
        bool(scope_path) and execution_context.continue_on_step_failure
    )
    stale_count = reconcile_stale_running(run_dir)
    if stale_count:
        out.progress(f"Reconciled {stale_count} orphaned task(s)")

    started_at = _now_iso()
    step_map = {s.step_id: s for s in plan.steps}
    step_def_map = {s.id: s for s in spec.steps}
    selected_ids = (
        {batch_paths[0][0]}
        if batch_paths
        else _scope_selected_steps(
            plan.steps,
            scope_path,
            selection,
            through_target=execution_context.scope_through_target,
        )
        if selection is not None
        else {step.step_id for step in plan.steps}
    )
    child_current = partial(
        _repeat_child_current,
        spec=spec,
        variables=variables,
        run_dir=run_dir,
        run_id=run_id,
        scope_path=scope_path,
        profiles=execution_context,
        scope_execution_profile=scope_execution_profile,
    )
    if selection is not None or batch_paths:
        errors = _verify_ancestors(
            run_dir,
            plan,
            selected_ids,
            spec,
            variables,
            expected_run_id=run_id,
            child_current=child_current,
        )
        if errors:
            raise CLIError(
                f"Unsatisfied ancestors for selected scope {'/'.join(status_selection or ())}:\n"
                + "\n".join(errors)
            )
    levels = topo_sort(plan.steps, step_ids=selected_ids)

    # Item-aligned chains run per item under their head, so the level walk must not
    # also run the absorbed members: their edges are item-scoped and the barrier
    # between them is exactly what alignment removes.
    # Execution chains must start inside this invocation's selected subgraph.
    # Otherwise an aligned member selected in the middle of a → b → c stays
    # absorbed under excluded head a, so neither b nor c runs.
    _chains = _code_item_aligned_chains(
        [step for step in plan.steps if step.step_id in selected_ids]
    )
    _chain_head_of: dict[str, list[str]] = {chain[0]: chain for chain in _chains}
    _absorbed: set[str] = {sid for chain in _chains for sid in chain[1:]}
    # Collected documents are built from the unrestricted plan (see the docstring).
    collection_steps = plan.steps if collection_plan is None else collection_plan.steps
    collection_step_map = {s.step_id: s for s in collection_steps}
    collection_chains_by_member: dict[str, list[str]] = {
        member: chain for chain in _code_item_aligned_chains(collection_steps) for member in chain
    }

    events.process_start(spec.name, run_id, backend_name, len(step_map))

    # Initialize step states for process-status.yaml. For partial resumes
    # (``--from``/``--only``), preserve any prior completion records from a
    # previous write — otherwise the next run's process-status.yaml would
    # forget upstream steps' completion state, and downstream
    # `_is_step_completed` checks that use process-status.yaml as a fallback
    # (for fan-out ancestors) would falsely report "no completion record"
    # on subsequent resumes.
    prior_ps = _read_process_status_yaml(run_dir)
    prior_steps: dict[str, Any] = {}
    if isinstance(prior_ps, dict):
        raw = prior_ps.get("steps")
        if isinstance(raw, dict):
            prior_steps = raw

    step_states: dict[str, dict[str, Any]] = {}
    active_ids: set[str] = set()
    for level in levels:
        for step_id in level:
            step_states[step_id] = {"state": "pending"}
            active_ids.add(step_id)

    # Carry over prior states for steps NOT in this run's active set so the
    # authoritative process-status view stays coherent across partial runs.
    for step_id, prior in prior_steps.items():
        if step_id not in active_ids and isinstance(prior, dict):
            step_states[step_id] = dict(prior)

    # Replace a prior terminal projection as soon as this evaluator takes ownership.
    # Without this entry write, a monitor racing a resume can observe the old failure
    # or cancellation while the orchestrator is already executing new work.
    _write_process_status(
        run_dir,
        spec.name,
        step_states,
        started_at,
        active_step_ids=active_ids,
        selected_scope_step=status_selection,
        selected_scope_steps=batch_paths,
        selected_scope_mode=status_mode,
    )

    blocked_steps: set[str] = set()
    recorded_stops: dict[str, DispatchStop] = {}

    async def _run_one_step(
        step_id: str,
        *,
        peer_allowed_targets: list[WriteTarget] | None = None,
    ) -> tuple[str, bool]:
        """Execute a single step and return (step_id, success)."""
        target = step_map[step_id]

        step_states[step_id] = {"state": "running", "started_at": _now_iso()}
        _write_process_status(
            run_dir,
            spec.name,
            step_states,
            started_at,
            active_step_ids=active_ids,
            selected_scope_step=status_selection,
            selected_scope_steps=batch_paths,
            selected_scope_mode=status_mode,
        )

        step_start = time.monotonic()
        out.progress(f"\n--- Step: {step_id} ({target.mode}) ---")
        events.step_start(step_id, target.mode)

        step_def = step_def_map[step_id]

        chain = _chain_head_of.get(step_id)
        if chain is not None:
            chain_results = await _execute_item_aligned_chain(
                spec=spec,
                chain=chain,
                step_map=step_map,
                step_def_map=step_def_map,
                variables=variables,
                process_dir=process_dir,
                run_dir=run_dir,
                run_id=run_id,
                max_concurrency=max_concurrency,
                execution_context=execution_context,
                out=out,
            )
            chain_elapsed = time.monotonic() - step_start
            for member_id, member_ok in chain_results.items():
                step_states[member_id] = (
                    {"state": "completed", "completed_at": _now_iso()}
                    if member_ok
                    else {"state": "failed", "completed_at": _now_iso()}
                )
                if member_id != step_id:
                    events.step_start(member_id, step_map[member_id].mode)
                if member_ok:
                    events.step_complete(member_id, chain_elapsed)
                else:
                    error = _read_step_failure_error(
                        run_dir, step_map[member_id], upstream_chain=chain[: chain.index(member_id)]
                    )
                    step_states[member_id]["error"] = error
                    events.step_fail(member_id, chain_elapsed, error=error)
            _write_process_status(
                run_dir,
                spec.name,
                step_states,
                started_at,
                active_step_ids=active_ids,
                selected_scope_step=status_selection,
                selected_scope_steps=batch_paths,
                selected_scope_mode=status_mode,
            )
            failed_members = [m for m, ok in chain_results.items() if not ok]
            for member_id in failed_members:
                out.progress(f"  Step '{member_id}': FAILED")
            return step_id, not failed_members

        async def execute(iteration: int | None = None, finish_only: bool = False) -> bool:
            bindings = (
                variables if iteration is None else {**variables, "step.iteration": str(iteration)}
            )
            return await _execute_step(
                spec=spec,
                step_map=collection_step_map,
                chains_by_member=collection_chains_by_member,
                step_def=step_def,
                target=target,
                variables=bindings,
                process_path=process_path,
                process_dir=process_dir,
                run_dir=run_dir,
                run_id=run_id,
                scope_path=scope_path,
                execution_context=dataclasses.replace(execution_context, finish_pass_only=True)
                if finish_only
                else execution_context,
                scope_execution_profile=scope_execution_profile,
                peer_allowed_targets=peer_allowed_targets,
                events=events,
                out=out,
            )

        if target.repeat is None:
            success = await execute()
        else:
            repeat_vars = repeat_step_variables(
                target,
                variables,
                default_models=execution_context.namespace_default_models,
            )
            success = await run_repeated(
                target,
                variables=repeat_vars,
                run_dir=run_dir,
                run_id=run_id,
                step_hash=fingerprint_step(target),
                outputs_valid=lambda result, iteration: (
                    not _declared_output_errors(target.outputs, repeat_vars, run_dir)
                    and outputs_match(target, repeat_vars, result)
                    and (target.mode != "composite" or child_current(target, iteration))
                ),
                execute=execute,
                progress=out.progress,
                before_iteration=lambda completed, admitted_this_run: check_repeat_spend_cap(
                    execution_context.spend_ledger,
                    step_id=target.step_id,
                    completed=completed,
                    max_iterations=target.repeat.max_iterations if target.repeat else None,
                    admitted_this_run=admitted_this_run,
                ),
            )

        elapsed = time.monotonic() - step_start
        if success:
            selected_ancestor = (
                selection is not None
                and selection[: len(scope_path) + 1] == (*scope_path, step_id)
                and len(selection) > len(scope_path) + 1
            ) or (bool(batch_paths) and not scope_path and step_id == batch_paths[0][0])
            if selected_ancestor:
                step_states[step_id] = {
                    "state": "skipped",
                    "note": f"only selected nested scope {'/'.join(status_selection or ())} was evaluated",
                    "elapsed_s": round(elapsed, 1),
                }
                events.step_skip(step_id, "only selected nested scope evaluated")
                out.progress(
                    f"  Step '{step_id}': selected nested scope completed; full step not evaluated"
                )
            else:
                step_states[step_id] = {
                    "state": "completed",
                    "started_at": step_states[step_id].get("started_at"),
                    "completed_at": _now_iso(),
                    "elapsed_s": round(elapsed, 1),
                    "recorded_step_hash": fingerprint_step(target),
                }
                events.step_complete(step_id, elapsed)
                out.progress(f"  Step '{step_id}': completed ({fmt_timedelta(elapsed)})")
        else:
            error = _read_step_failure_error(run_dir, target)
            step_states[step_id] = {
                "state": "failed",
                "started_at": step_states[step_id].get("started_at"),
                "completed_at": _now_iso(),
                "elapsed_s": round(elapsed, 1),
            }
            if error:
                step_states[step_id]["error"] = error
            events.step_fail(step_id, elapsed, error=error)
            detail = f": {error}" if error else ""
            out.progress(f"  Step '{step_id}': FAILED ({fmt_timedelta(elapsed)}){detail}")

        return step_id, success

    async def _run_one_step_preserving_errors(
        step_id: str,
        *,
        peer_allowed_targets: list[WriteTarget] | None = None,
    ) -> tuple[str, bool]:
        """Make expected executor refusals durable without inventing an attempt."""
        step_start = time.monotonic()
        try:
            return await _run_one_step(step_id, peer_allowed_targets=peer_allowed_targets)
        except CLIError as exc:
            elapsed = time.monotonic() - step_start
            target = step_map[step_id]
            if target.fan_out is None:
                state_dir = compute_task_state_dir(run_dir, step_def_map[step_id], variables)
                current = read_status_at(state_dir)
                if current is not None and current.state == "running":
                    validate_task_status_identity_at(
                        state_dir,
                        current,
                        run_id=run_id,
                        step_id=step_id,
                        item_key=None,
                    )
                    try:
                        mark_failed_at(
                            state_dir,
                            error=str(exc),
                            running_record=current,
                            output_failures=list(exc.output_failures),
                        )
                    except AttemptTerminalConflictError:
                        # A prior retry attempt may already be finalized as retryable
                        # while status.yaml remained running for the next attempt.
                        mark_failed_at(
                            state_dir,
                            error=str(exc),
                            running_record=current,
                            output_failures=list(exc.output_failures),
                            attempt_disposition=None,
                        )
            step_states[step_id] = {
                "state": "failed",
                "started_at": step_states[step_id].get("started_at"),
                "completed_at": _now_iso(),
                "elapsed_s": round(elapsed, 1),
                "error": str(exc),
            }
            if exc.output_failures:
                step_states[step_id]["output_failures"] = [
                    failure.model_dump(mode="json", exclude_none=True)
                    for failure in exc.output_failures
                ]
            if isinstance(exc, DispatchStopped):
                recorded_stops[step_id] = exc.stop
                step_states[step_id]["stopped"] = exc.stop.model_dump(
                    mode="json", exclude_none=True
                )
                out.warning(f"Step '{step_id}' is {exc.stop.label}: {exc.stop.message}")
            events.step_fail(step_id, elapsed, error=str(exc))
            _write_process_status(
                run_dir,
                spec.name,
                step_states,
                started_at,
                active_step_ids=active_ids,
                selected_scope_step=status_selection,
                selected_scope_steps=batch_paths,
                selected_scope_mode=status_mode,
            )
            out.progress(f"  Step '{step_id}': FAILED ({fmt_timedelta(elapsed)}): {exc}")
            return step_id, False

    for _level_idx, level in enumerate(levels):
        events.level_start(_level_idx, list(level))

        # Read overrides once per level so a satisfied-universally entry skips
        # the step on bare resume (without --from). Without this, a step with
        # state=failed but a `metaproc override <step> --satisfied` entry was
        # re-run from scratch on whole-DAG resume — the override only fired
        # on `--from <step>` resumes via _verify_ancestors. A bare resume must
        # preserve an earlier `override extract-items --satisfied` entry.
        level_overrides_doc = _read_overrides_for_verify(run_dir)

        # Filter steps: skip blocked, user-skipped, override-satisfied, and already-completed.
        runnable: list[str] = []
        for step_id in level:
            if step_id in _absorbed:
                # Run by the head of its item-aligned chain, at the head's level.
                continue
            if step_id in blocked_steps:
                step_states[step_id] = {"state": "blocked"}
                events.step_blocked(step_id)
                out.progress(f"  Step '{step_id}': blocked (upstream failure)")
                continue
            if step_id in skip_steps:
                step_states[step_id] = {"state": "skipped"}
                events.step_skip(step_id, "--skip")
                out.progress(f"  Step '{step_id}': skipped (--skip)")
                continue
            step_force = force or (
                selection is not None
                and (*scope_path, step_id) == selection
                and not execution_context.scope_through_target
            )
            if (
                not step_force
                and level_overrides_doc is not None
                and is_step_satisfied_universally(level_overrides_doc, step_id)
            ):
                ov_entries = overrides_for_step(level_overrides_doc, step_id)
                ov_note = ov_entries[0].note if ov_entries else ""
                step_states[step_id] = {
                    "state": "completed",
                    "note": f"satisfied via override: {ov_note}",
                }
                events.step_skip(step_id, "satisfied via override")
                out.progress(f"  Step '{step_id}': satisfied via override — skipping")
                continue
            target = step_map[step_id]
            # A consumer whose collected fan-in documents changed since it last ran
            # (a resume finished items that had failed) is invalidated with everything
            # downstream before the completion check, so that check sees it as not
            # completed. Chain heads never materialize collected documents.
            if not step_force and step_id not in _chain_head_of:
                _maybe_cascade_for_collected_inputs(
                    run_dir,
                    plan,
                    target,
                    step_map=collection_step_map,
                    chains_by_member=collection_chains_by_member,
                    variables=variables,
                    out=out,
                )
                _maybe_cascade_for_code_inputs(
                    run_dir,
                    plan,
                    target,
                    run_id=run_id,
                    variables=variables,
                    extra_excluded_paths=execution_context.collected_input_paths,
                    out=out,
                )
            # The level walk reaches an item-aligned chain only through its head. Even
            # when the head is complete, the chain may contain incomplete tasks; the
            # chain executor's per-task checks decide what resume reuses.
            # A mapped composite likewise re-enters item discovery so child-process
            # outputs, not only the parent's published subset, are revalidated.
            step_completed = (
                not step_force
                and step_id not in _chain_head_of
                and not (target.mode == "composite" and target.fan_out is not None)
                and _is_step_completed(
                    run_dir,
                    step_id,
                    outputs=target.outputs,
                    variables=variables,
                    is_fan_out=target.fan_out is not None,
                    step=target,
                    expected_run_id=run_id,
                    child_current=child_current,
                )
            )
            if step_completed and target.reuse_policy == "never":
                out.progress(
                    f"  Step '{step_id}': completed earlier; reuse_policy never — running again"
                )
                step_completed = False
            if step_completed:
                completed_entry: dict[str, Any] = {
                    "state": "completed",
                    "note": "previously completed",
                }
                # Carry forward the recorded fingerprint so a future resume
                # against this same RUN_ID can still detect a step-definition
                # change without having to scan per-task result.yaml files.
                prior = prior_steps.get(step_id)
                if isinstance(prior, dict):
                    prior_hash = prior.get("recorded_step_hash")
                    if isinstance(prior_hash, str) and prior_hash:
                        completed_entry["recorded_step_hash"] = prior_hash
                step_states[step_id] = completed_entry
                events.step_skip(step_id, "previously completed")
                out.progress(f"  Step '{step_id}': already completed — skipping")
                continue
            if execution_context.finish_pass_only and (target.mode != "code" or not target.needs):
                raise CLIError(
                    f"Step '{step_id}': repeat deadline elapsed before a validated result"
                )
            # A replacement loop invalidates even consumers outside --only. Keep
            # interrupted loops intact and preserve explicit --only --force isolation.
            cascade_plan = (collection_plan or plan) if target.repeat and not step_force else plan
            if (
                step_force
                or target.pass_key is not None
                or (
                    target.repeat is not None
                    and resumable_repeat(
                        paths_mod.step_task_state_dir(run_dir, step_id), run_id, step_id
                    )
                    is None
                )
            ):
                invalidated = _invalidate_downstream(
                    run_dir,
                    step_id,
                    cascade_plan,
                    variables=variables,
                )
                if invalidated:
                    out.progress(f"  Invalidated downstream: {', '.join(invalidated)}")
            else:
                # Edit-and-rerun cascade: if the step's fingerprint changed
                # since the prior completion, rename downstream per-task
                # status.yamls to .stale so descendants re-execute too.
                _maybe_cascade_for_fingerprint(
                    run_dir,
                    cascade_plan,
                    target,
                    variables=variables,
                    out=out,
                )
            runnable.append(step_id)

        if not runnable:
            events.level_complete(_level_idx, 0.0)
            continue

        peer_allowed_by_step = {
            step_id: _dedupe_write_targets(
                [
                    target
                    for other_id in runnable
                    if other_id != step_id
                    for target in _step_concurrency_targets(
                        target=step_map[other_id],
                        step_def=step_def_map[other_id],
                        variables=variables,
                        run_dir=run_dir,
                    )
                ]
            )
            for step_id in runnable
        }

        # Execute steps at this level in parallel.
        level_start_t = time.monotonic()
        try:
            results = await asyncio.gather(
                *[
                    _run_one_step_preserving_errors(
                        sid,
                        peer_allowed_targets=peer_allowed_by_step[sid],
                    )
                    for sid in runnable
                ]
            )
        except asyncio.CancelledError:
            if not execution_context.lease_lost_event.is_set():
                for step_id in runnable:
                    if step_states[step_id].get("state") == "running":
                        step_states[step_id] = {
                            "state": "cancelled",
                            "started_at": step_states[step_id].get("started_at"),
                            "completed_at": _now_iso(),
                        }
                _write_process_status(
                    run_dir,
                    spec.name,
                    step_states,
                    started_at,
                    active_step_ids=active_ids,
                    selected_scope_step=status_selection,
                    selected_scope_steps=batch_paths,
                    selected_scope_mode=status_mode,
                )
            raise
        events.level_complete(_level_idx, time.monotonic() - level_start_t)

        # Process results: block downstream of failed steps. Steps marked
        # `on_failure: continue` (e.g. end-of-run rollup / run-stats) are
        # excluded — they run regardless of upstream failures.
        for step_id, success in results:
            if not success:
                actually_blocked = propagate_failure(plan.steps, step_id)
                blocked_steps.update(actually_blocked)

                if not continue_on_error:
                    _write_process_status(
                        run_dir,
                        spec.name,
                        step_states,
                        started_at,
                        active_step_ids=active_ids,
                        selected_scope_step=status_selection,
                        selected_scope_steps=batch_paths,
                        selected_scope_mode=status_mode,
                    )
                    detail = step_states[step_id].get("error")
                    detail_text = f" Error: {detail}." if detail else ""
                    # State the policy in force, not how it got there: the context
                    # carries plain booleans, so a value set on the command line and
                    # one left at its default are indistinguishable here. A scope
                    # additionally answers to continue-on-step-failure, which is off
                    # unless the launch turned it on.
                    fail_fast_reason = (
                        "continue-on-error is off and continue-on-step-failure "
                        "is off for this scope"
                        if scope_path
                        else "continue-on-error is off"
                    )
                    if scope_path and step_id in recorded_stops:
                        child_stop = recorded_stops[step_id]
                        raise DispatchStopped(
                            child_stop.model_copy(
                                update={"step_id": f"{scope_path[-1]}/{child_stop.step_id}"}
                            )
                        )
                    raise CLIError(
                        f"Step '{step_id}' failed (fail-fast: {fail_fast_reason})."
                        f"{detail_text} Blocked: "
                        f"{', '.join(actually_blocked) if actually_blocked else 'none'}"
                    )

            _write_process_status(
                run_dir,
                spec.name,
                step_states,
                started_at,
                active_step_ids=active_ids,
                selected_scope_step=status_selection,
                selected_scope_steps=batch_paths,
                selected_scope_mode=status_mode,
            )

    # Final status
    _write_process_status(
        run_dir,
        spec.name,
        step_states,
        started_at,
        active_step_ids=active_ids,
        selected_scope_step=status_selection,
        selected_scope_steps=batch_paths,
        selected_scope_mode=status_mode,
        clear_selected_scope_step=(
            status_selection is None
            and set(step_map) == {step.id for step in spec.steps}
            and all(step_states[step_id].get("state") == "completed" for step_id in step_map)
        ),
    )

    completed_count = sum(1 for s in step_states.values() if s.get("state") == "completed")
    failed_steps = [sid for sid, s in step_states.items() if s.get("state") == "failed"]
    skipped_count = sum(1 for s in step_states.values() if s.get("state") == "skipped")
    blocked_list = [sid for sid, s in step_states.items() if s.get("state") == "blocked"]
    total_elapsed = sum(s.get("elapsed_s", 0) for s in step_states.values())

    events.process_complete(
        spec.name,
        run_id,
        completed=completed_count,
        failed=len(failed_steps),
        skipped=skipped_count + len(blocked_list),
        elapsed_s=total_elapsed,
        errors=_process_step_errors(step_states),
    )

    if failed_steps:
        if scope_path:
            child_stops = [recorded_stops[sid] for sid in failed_steps if sid in recorded_stops]
            if child_stops:
                child_stop = child_stops[0]
                raise DispatchStopped(
                    child_stop.model_copy(
                        update={"step_id": f"{scope_path[-1]}/{child_stop.step_id}"}
                    )
                )
        failures = []
        for step_id in failed_steps:
            error = step_states[step_id].get("error")
            failures.append(f"{step_id}: {error}" if error else step_id)
        raise CLIError(
            f"Process completed with failures: {'; '.join(failures)}. "
            f"Blocked: {', '.join(blocked_list) if blocked_list else 'none'}"
        )


# ── CLI command ───────────────────────────────────────────────────


@app.command("run-process")
def run_process_command(
    process_spec: Path = typer.Argument(..., help="Path to .process.md spec file"),
    var: list[str] = typer.Option([], "--var", help="KEY=VALUE parameters (repeatable)"),
    from_step: str | None = typer.Option(  # noqa: UP007
        None, "--from", help="Start from this step; ancestors must already be completed"
    ),
    only_step: str | None = typer.Option(  # noqa: UP007
        None, "--only", help="Run only this single step (no downstream)"
    ),
    only_scope_step: list[str] = typer.Option(
        [],
        "--only-scope-step",
        help="Within --only STEP, select a canonical nested path and descendants; repeat for mapped items",
    ),
    scope_through_target: bool = typer.Option(
        False,
        "--scope-through-target",
        help="With --only-scope-step, run the target and prerequisites, omitting downstream steps",
    ),
    skip: list[str] = typer.Option([], "--skip", help="Skip specific steps (repeatable)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show execution plan without running"),
    backend: str = typer.Option(
        "local",
        "--backend",
        help=(
            "Launch backend for fan-out steps (local, gcp-worker). "
            "gcp-worker requires --cloud outside GCP Batch."
        ),
    ),
    max_concurrency: int | None = typer.Option(  # noqa: UP007
        None,
        "--max-concurrency",
        help=(
            "Local run-wide executable-leaf limit across fan-out pools, scalar "
            "steps, and leaves inside composite scopes; for gcp-worker, each worker applies the "
            "limit independently. "
            "Falls back to METAPROC_DEFAULT_MAX_CONCURRENCY env var when unset "
            "(then to no cap). Primary quota-safety knob — change when quotas change."
        ),
    ),
    initial_concurrency: int | None = typer.Option(  # noqa: UP007
        None,
        "--initial-concurrency",
        help=(
            "Starting concurrency for fan-out runpools; ramps up to max via "
            "memory-pressure checks. Defaults to auto-estimation when unset."
        ),
    ),
    num_workers: int | None = typer.Option(  # noqa: UP007
        None,
        "--num-workers",
        help=(
            "Number of worker VMs for gcp-worker backend. "
            "Falls back to METAPROC_DEFAULT_NUM_WORKERS env var when unset "
            "(then to 1). Total concurrency is num_workers * max_concurrency."
        ),
    ),
    machine_type: str = typer.Option(
        "",
        "--machine-type",
        help="GCP machine type for gcp-worker backend (default: from env or n2-highmem-8)",
    ),
    spot: bool = typer.Option(True, "--spot/--no-spot", help="Use Spot VMs for gcp-worker backend"),
    variant: str | None = typer.Option(  # noqa: UP007
        None, "--variant", help="Override adapter/variant for fan-out steps (e.g. pi-glm52)"
    ),
    artifact_namespace: str | None = typer.Option(  # noqa: UP007
        None,
        "--artifact-namespace",
        help="Artifact namespace for output grouping; defaults to --variant when set.",
    ),
    variant_file: list[Path] = typer.Option(
        [],
        "--variant-file",
        help="Additional execution-profile registry file (repeatable).",
    ),
    profile_file: list[Path] = typer.Option(
        [],
        "--profile-file",
        help="Additional execution-profile registry file (repeatable).",
    ),
    step_variant: list[str] = typer.Option(
        [],
        "--step-variant",
        help=(
            "STEP=PROFILE execution-profile override for one top-level step that is not "
            "composite (repeatable). Recorded in run-config.yaml; a resume reuses it."
        ),
    ),
    adapter_config: list[str] = typer.Option(
        [], "--adapter-config", help="KEY=VALUE adapter config overrides (repeatable)"
    ),
    force: bool = typer.Option(False, "--force", help="Re-run steps even if already completed"),
    continue_on_error: bool = typer.Option(
        True,
        "--continue-on-error/--no-continue-on-error",
        help=(
            "Continue executing independent branches on per-step failure "
            "(default: True; use --no-continue-on-error to fail-fast on first "
            "step failure). Applies to composite scopes as it does to the root. "
            "Per-item isolation within fan-out steps is always on."
        ),
    ),
    continue_on_step_failure: bool = typer.Option(
        False,
        "--continue-on-step-failure",
        help=(
            "With --no-continue-on-error, keep composite scopes walking their own "
            "DAG on a sub-step failure while the root still fails fast. Only the "
            "true dependents of the failed sub-step are blocked, and the scope "
            "still reports failed. No effect under the default --continue-on-error, "
            "which already governs scopes."
        ),
    ),
    cloud: bool = typer.Option(
        False, "--cloud", help="Submit orchestrator to GCP Batch instead of running locally"
    ),
    orchestrator_machine_type: str = typer.Option(
        "e2-standard-4",
        "--orchestrator-machine-type",
        help="GCP machine type for orchestrator VM (only with --cloud)",
    ),
    max_duration: str = typer.Option(
        "8h",
        "--max-duration",
        help="Max runtime for orchestrator Batch job (e.g. 8h, 3600s) (only with --cloud)",
    ),
    auth_account: str | None = typer.Option(  # noqa: UP007
        None,
        "--auth-account",
        help=(
            "Adapter type to lease pool credentials from (e.g. claude-code-cli). "
            "Activates auth-pool dispatch for fan-out steps; each item attempt "
            "leases an eligible label per --auth-fallback-policy."
        ),
    ),
    auth_backend: str | None = typer.Option(  # noqa: UP007
        None,
        "--auth-backend",
        help=(
            "Pool storage backend: 'local' or 'gcp-secret-manager'. "
            "Defaults to 'gcp-secret-manager' when --backend gcp-worker, "
            "else 'local'."
        ),
    ),
    auth_fallback_policy: str = typer.Option(
        "none",
        "--auth-fallback-policy",
        help=(
            "Cross-adapter fallback policy when primary exhausted: "
            "none|same-provider|cross-provider|both. "
            "same-provider walks other labels on the same adapter when "
            "primary all-cooling; default 'none' returns None on exhaustion."
        ),
    ),
    auth_policy: str | None = typer.Option(  # noqa: UP007 — typer-friendly Optional
        None,
        "--auth-policy",
        help=(
            "Label selection policy: priority-order|round-robin|least-active. "
            "Defaults to round-robin when --auth-include-labels has ≥ 2 "
            "labels (plan-2026-05-03 fix for P0-10), else priority-order. "
            "Pass --auth-policy priority-order explicitly to reproduce "
            "legacy first-eligible behavior bit-for-bit."
        ),
    ),
    auth_include_labels: list[str] = typer.Option(
        [],
        "--auth-include-labels",
        help=(
            "Restrict pool selection to these labels only (repeatable). "
            "Other labels for the adapter are excluded. Mutually exclusive "
            "with --auth-exclude-labels. Use to scope worker pool to a "
            "subset (e.g. --auth-include-labels alt1 --auth-include-labels alt2)."
        ),
    ),
    auth_exclude_labels: list[str] = typer.Option(
        [],
        "--auth-exclude-labels",
        help="Exclude these labels (repeatable). Mutually exclusive with --auth-include-labels.",
    ),
    auth_cross_quota_group: bool = typer.Option(
        True,
        "--auth-cross-quota-group/--no-auth-cross-quota-group",
        help=(
            "On 429 cooling, expand pool_exclude to every sibling label sharing the "
            "failing label's quota_group (organization_uuid or account_id). Default "
            "true. Pass --no-auth-cross-quota-group for diagnostic dispatches against "
            "a single account where the expansion would empty the pool."
        ),
    ),
    auth_preflight_quota_guard: str = typer.Option(
        "warn",
        "--auth-preflight-quota-guard",
        help=(
            "Pre-fan-out per-step quota gate posture: off|warn|refuse. "
            "Defaults to warn. refuse blocks dispatch when projected demand "
            "exceeds 80% of pool headroom (computed via "
            "claude_cli.query_quota_usage's recent rate_limit_event "
            "synthesis); off skips the gate."
        ),
    ),
    max_spend_usd: float | None = typer.Option(  # noqa: UP007
        None,
        "--max-spend-usd",
        help=(
            "Cap on the run's measured list cost in USD, over its whole life. A priced "
            "mapped step refuses to start when the spend measured so far plus its worst "
            "case exceeds the cap, and mapped steps stop starting items once the "
            "measured spend reaches it. A resume without the flag keeps the recorded cap."
        ),
    ),
) -> None:
    """Execute a process spec DAG — all steps in dependency order."""
    configure_logging()
    out = get_output()

    # Validate --auth-preflight-quota-guard at parse time; an invalid
    # value would otherwise alternate between "go" and "refuse"
    # depending on telemetry availability (upstream change review P2).
    try:
        validate_guard_posture(auth_preflight_quota_guard)
    except ValueError as exc:
        raise CLIError(str(exc)) from exc

    # Dispatch-start ambient-auth environment sweep.
    # Fires before any further setup — including --dry-run plan rendering
    # — so operators previewing an upcoming dispatch see the conflict
    # surfaced at the same point a real launch would. The per-item
    # compose_slot_env check only fires when the first matching-adapter
    # item tries to launch; a long pool-bypass step (e.g. extract-items on
    # another adapter) can complete before any pooled step's first item
    # calls compose_slot_env, so this gate reports conflicts at dispatch start.
    if auth_account:
        env_verdict = check_dispatch_auth_env(
            auth_account,
            posture=cast(GuardPosture, auth_preflight_quota_guard),
        )
        if env_verdict.status == "refuse":
            raise CLIError(env_verdict.message)
        if env_verdict.status == "warn" and env_verdict.conflicting_keys:
            out.warning(env_verdict.message)

    # Apply env-var fallbacks for quota-safety knobs. Operators should change
    # quota limits in one place (env or shell profile), not across every
    # playbook and process spec. METAPROC_DEFAULT_MAX_CONCURRENCY is the
    # single source of truth for "how many concurrent LLM calls does current
    # Vertex MaaS DSQ quota tolerate"; bump it when quotas change.
    if max_concurrency is None:
        env_max = MetaprocEnv.METAPROC_DEFAULT_MAX_CONCURRENCY.read_int(default=None)
        if env_max is not None:
            max_concurrency = env_max
    if max_concurrency is not None and max_concurrency < 1:
        raise CLIError("max_concurrency must be at least 1")
    if num_workers is None:
        num_workers = MetaprocEnv.METAPROC_DEFAULT_NUM_WORKERS.read_int(default=1)

    process_path = resolve_process_path(process_spec)
    process_dir = process_path.parent

    spec = load_process_spec(process_path)
    scope_selections = tuple(tuple(path.split("/")) for path in only_scope_step)
    if scope_through_target and not scope_selections:
        raise CLIError("--scope-through-target requires --only-scope-step")
    scope_selection = scope_selections[0] if len(scope_selections) == 1 else None
    batch_scope_selections = scope_selections if len(scope_selections) > 1 else ()
    for selected_path in scope_selections:
        if (
            len(selected_path) < 2
            or any(part in {"", ".", ".."} for part in selected_path)
            or only_step != selected_path[0]
            or from_step is not None
            or force
            or skip
            or cloud
            or dry_run
        ):
            raise CLIError(
                "--only-scope-step requires --only matching its first path component, "
                "at least one nested component, and no --from/--force/--skip/--cloud/--dry-run; "
                "a root-only dry-run cannot preview the selected nested plan"
            )
    if batch_scope_selections:
        if (
            len({path[0] for path in batch_scope_selections}) != 1
            or len({path[1] for path in batch_scope_selections}) != len(batch_scope_selections)
            or len({path[2:] for path in batch_scope_selections}) != 1
        ):
            raise CLIError(
                "repeated --only-scope-step paths must name distinct mapped items "
                "under one root step with the same descendant suffix"
            )
        selected_root = next(
            (step for step in spec.steps if step.id == batch_scope_selections[0][0]), None
        )
        if (
            selected_root is None
            or selected_root.mode != "composite"
            or selected_root.for_each is None
        ):
            raise CLIError("repeated --only-scope-step paths require a mapped root composite step")
    variables = seed_runtime_vars(parse_var_args(var))
    config_overrides = parse_adapter_config(adapter_config)
    profile_files = [*variant_file, *profile_file]
    step_profile_overrides = parse_step_variant_args(step_variant)

    # Auto-generate RUN_ID if not provided and the spec requires it.
    if "RUN_ID" not in variables and spec.requires_param("RUN_ID"):
        from metaproc.engine.run_id import (  # noqa: PLC0415 -- pre-existing local import; needs review
            generate_run_id,
        )

        variables["RUN_ID"] = generate_run_id(process_slug=spec.name)
        log.info("Auto-generated RUN_ID: %s", variables["RUN_ID"])
        out.progress(f"Auto-generated RUN_ID: {variables['RUN_ID']}")

    # The orchestrator expands defaults and resolves the namespace in its own checkout.
    dispatch_variables = variables
    variables = expand_process_vars(spec, variables, process_dir=process_dir)
    require_runtime_runs_dir(variables, command="run-process")
    run_dir = compute_run_dir(spec, variables)
    submit_cloud = cloud and not dry_run
    resume_record = None
    if not submit_cloud:
        step_profile_overrides = _resume_step_variants(run_dir, step_profile_overrides)
        resume_record = _resume_plan_record(run_dir)
    # Only the remote run record can establish whether a removed built-in profile
    # was used. Let the orchestrator check that record before resolving the plan.
    recorded_profiles = (
        {name: removed.definition for name, removed in REMOVED_EXECUTION_PROFILES.items()}
        if resume_record is None
        else resume_record.recorded_profiles
    )

    # Launch validation runs before any step, so it carries the validation exit
    # code (2) rather than the general failure code (1) an executed-and-failed
    # run reports. Retry automation reads the difference: 2 needs an operator to
    # fix the invocation, 1 may be worth retrying. Every class of missing input
    # is reported together — an operator fixing a launch should need one more
    # launch, not one per class.
    launch_errors = collect_launch_errors(
        spec,
        variables,
        process_dir,
        process_path=process_path,
        profile_files=profile_files,
        adapter_override=variant or None,
        step_profile_overrides=step_profile_overrides,
        recorded_profiles=recorded_profiles,
    )
    if launch_errors:
        raise ValidationError(format_launch_errors(launch_errors))
    spend_cap_usd = _resolve_spend_cap(
        spec,
        run_dir=run_dir,
        flag=max_spend_usd,
        cloud=cloud,
    )

    # Validate step references
    all_step_ids = {step.id for step in spec.steps}
    for s in skip:
        if s not in all_step_ids:
            raise CLIError(f"--skip '{s}' not found. Available: {', '.join(sorted(all_step_ids))}")
    if from_step and from_step not in all_step_ids:
        raise CLIError(
            f"--from '{from_step}' not found. Available: {', '.join(sorted(all_step_ids))}"
        )
    if only_step and only_step not in all_step_ids:
        raise CLIError(
            f"--only '{only_step}' not found. Available: {', '.join(sorted(all_step_ids))}"
        )
    if scope_selections and scope_selections[0][0] not in all_step_ids:
        raise CLIError(f"selected root step {scope_selections[0][0]!r} does not exist")

    # ── Batch-dispatch warnings ──
    # Any dispatch path that sends work to GCP Batch (orchestrator or per-step
    # worker fan-out) exercises the agent image's baked metaproc/ code unless
    # METAPROC_WHEEL_GCS is set. Surface the preflight warnings once, before
    # a cloud submission. Emit on dry-run too so operators
    # iterating invocations see the warning before they hit enter.
    if backend == "gcp-worker":
        from metaproc.engine.preflight import (  # noqa: PLC0415 -- pre-existing local import; needs review
            run_cloud_preflight_warnings,
        )

        for ok, msg in run_cloud_preflight_warnings():
            if ok:
                log.info(msg)
            else:
                out.warning(f"Cloud preflight warning: {msg}")

    # ── Cloud dispatch path ──────────────────────────────────────────
    if submit_cloud:
        if backend != "gcp-worker":
            raise CLIError("--cloud requires --backend gcp-worker")

        active_cloud_steps = _cloud_active_step_ids(spec, from_step=from_step, only_step=only_step)
        _validate_backend_topology(
            spec, active_step_ids=active_cloud_steps.difference(skip), backend_name=backend
        )
        if spec.lane_matrix is not None:
            _validate_execution_lanes(
                [
                    lane.lane_id
                    or derive_lane_id(
                        execution_profile=lane.execution_profile,
                        replica_index=lane.replica_index,
                        overrides=lane.overrides,
                    )
                    for lane in spec.lane_matrix.lanes
                ]
            )

        try:
            validate_static_composite_specs(process_path, params=variables)
        except (OSError, TypeError, ValueError, YAMLError, CLIError) as exc:
            raise ValidationError(str(exc)) from exc

        from metaproc.engine.preflight import (  # noqa: PLC0415 -- pre-existing local import; needs review
            run_cloud_preflight,
        )

        cloud_results = run_cloud_preflight()
        cloud_failures = [msg for ok, msg in cloud_results if not ok]
        if cloud_failures:
            raise CLIError("Cloud preflight failed:\n  " + "\n  ".join(cloud_failures))

        from metaproc.cloud.gcp.orchestrator_dispatch import (  # noqa: PLC0415 -- pre-existing local import; needs review
            OrchestratorDispatchConfig,
            dispatch_orchestrator,
        )
        from metaproc.cloud.gcp.worker_dispatch import (  # noqa: PLC0415 -- pre-existing local import; needs review
            build_gcp_config_from_env,
        )

        gcp_config = build_gcp_config_from_env(machine_type=machine_type, spot=spot)

        # Compute process_spec_rel: relative to the git repo root so the
        # orchestrator VM can join it with /workspace/repo (the clone dir).
        # .resolve() collapses ".." that would otherwise escape the clone root.
        resolved = process_path.resolve()
        repo_root = Path.cwd().resolve()
        for parent in [repo_root, *repo_root.parents]:
            if (parent / ".git").exists():
                repo_root = parent
                break
        try:
            process_spec_rel = str(resolved.relative_to(repo_root))
        except ValueError:
            process_spec_rel = str(resolved)
        cloud_profile_files = _cloud_profile_digests(repo_root, profile_files)

        if auth_account and auth_include_labels and auth_exclude_labels:
            raise CLIError("--auth-include-labels and --auth-exclude-labels are mutually exclusive")

        orch_config = OrchestratorDispatchConfig(
            gcp=gcp_config,
            process_spec_rel=process_spec_rel,
            variables=dispatch_variables,
            num_workers=num_workers,
            worker_machine_type=machine_type,
            max_concurrency=max_concurrency,
            initial_concurrency=initial_concurrency,
            spot_workers=spot,
            variant=variant or "",
            artifact_namespace=artifact_namespace or "",
            adapter_config=config_overrides or None,
            step_variants=step_profile_overrides,
            profile_files=cloud_profile_files,
            skip_steps=list(skip) if skip else None,
            from_step=from_step or "",
            only_step=only_step or "",
            force=force,
            continue_on_error=continue_on_error,
            orchestrator_machine_type=orchestrator_machine_type,
            max_duration_s=_parse_duration(max_duration),
            auth_flags=AuthPoolFlags(
                auth_account=auth_account or "",
                auth_backend=auth_backend or "",
                auth_fallback_policy=(
                    auth_fallback_policy if auth_fallback_policy != "none" else ""
                ),
                auth_policy=auth_policy or "",
                auth_include_labels=tuple(auth_include_labels),
                auth_exclude_labels=tuple(auth_exclude_labels),
                auth_cross_quota_group=auth_cross_quota_group,
            ),
        )

        out.progress("run-process --cloud: submitting orchestrator to GCP Batch")
        out.progress(f"  Process: {spec.name}")
        out.progress(f"  Orchestrator VM: {orchestrator_machine_type}")
        out.progress(f"  Max duration: {max_duration}")

        result = asyncio.run(dispatch_orchestrator(orch_config))

        out.progress(f"\nOrchestrator job {result.job_id}: {result.state}")
        if result.exit_code != 0:
            raise CLIError(
                f"Orchestrator job {result.job_id} {result.state} (exit code {result.exit_code})"
            )
        return

    assert resume_record is not None
    profile_model_overrides: dict[str, str] = {}
    planning_config_overrides = config_overrides
    selected_profile = variant or spec.defaults.default_execution_profile
    if (
        selected_profile is not None
        and selected_profile in resume_record.recorded_profiles
        and "model" in config_overrides
    ):
        profile_model_overrides[selected_profile] = config_overrides["model"]
        planning_config_overrides = {
            key: value for key, value in config_overrides.items() if key != "model"
        }

    try:
        plan = build_plan(
            spec,
            variables,
            process_path=process_path,
            adapter_override=variant or None,
            artifact_namespace=artifact_namespace,
            profile_files=profile_files,
            step_profile_overrides=step_profile_overrides,
            config_overrides=planning_config_overrides or None,
            profile_model_overrides=profile_model_overrides,
            recorded_profiles=resume_record.recorded_profiles,
            namespace_default_models=resume_record.namespace_default_models,
        )
    except (TypeError, ValueError) as exc:
        raise ValidationError(str(exc)) from exc
    for message in _resume_plan_warnings(
        plan,
        resume_record,
        process_path=process_path,
        profile_files=profile_files,
        variant=variant or None,
        config_overrides=config_overrides or None,
        namespace_is_explicit=bool(
            artifact_namespace or variables.get("ARTIFACT_NAMESPACE") or variables.get("VARIANT")
        ),
    ):
        out.warning(message)

    if plan.execution_profile:
        variables["EXECUTION_PROFILE"] = plan.execution_profile
    if plan.artifact_namespace:
        variables["ARTIFACT_NAMESPACE"] = plan.artifact_namespace
        variables.setdefault("VARIANT", plan.artifact_namespace)

    # Determine active step IDs (subgraph)
    active_step_ids = set(all_step_ids)
    if only_step:
        active_step_ids = {only_step}
    if from_step:
        dep_ids = downstream(plan.steps, from_step)
        active_step_ids = {from_step, *dep_ids}

    # Compute levels for only active steps
    levels = topo_sort(plan.steps, step_ids=active_step_ids)
    step_map = {s.step_id: s for s in plan.steps}
    skip_set = set(skip)

    # Topology is a launch precondition, not a late step failure. Validate it before
    # adapter preflight, cloud dispatch, run-directory mutation, or any DAG level runs.
    _validate_backend_topology(
        spec,
        active_step_ids=active_step_ids - skip_set,
        backend_name=backend,
    )

    # Surface harness-CLI version drift up front — prominently, but without
    # blocking. A drifted CLI can behave differently from the pin (a common
    # source of confusing debugging), so we warn loudly at launch rather than
    # letting it surface mid-DAG. Dry runs stay side-effect-free.
    if not dry_run:
        drift_warnings = _preflight_plan_adapters(plan, active_step_ids=active_step_ids - skip_set)
        if drift_warnings:
            out.progress("!" * 78)
            out.progress(
                "WARNING: harness CLI version drift detected (not blocking; "
                "behavior may differ from the pin):"
            )
            for message in drift_warnings:
                out.progress(f"  - {message}")
            out.progress("!" * 78)

    # ── Multi-lane execution guard ──
    # The lane planner can materialize plan.execution_lanes with more than one
    # row (operators authoring lane_matrix or passing --execution-profiles
    # via dispatch_control), but the runner does not yet drive multiple lanes
    # in a single pool — RunPoolConfig still carries one execution_profile and
    # run_parallel stamps that one profile as the lane id on every submission.
    # If a real launch went through with len(plan.execution_lanes) > 1, the
    # operator would get the dry-run preview's items×lanes count but only
    # items×1 worth of actual work, silently under the run profile. Refuse
    # the launch and direct operators at the sibling-run shape until
    # same-runpool multi-lane execution can preserve per-lane configuration.
    # Dry-run remains permissive so plan inspection works.
    if not dry_run:
        _validate_execution_lanes([lane.lane_id for lane in plan.execution_lanes])

    # Validate static composite child specs (cycles, readability, and mapped-composite
    # reuse_policy rules) before --dry-run or run_dir creation. Children produced mid-run
    # (dep.produced_by) are skipped here and validated at runtime scope entry.
    snapshot_launch = PlanBundleLaunch(
        adapter_override=variant or None,
        profile_files=tuple(profile_files),
        recorded_profiles=resume_record.recorded_profiles,
        profile_model_overrides=profile_model_overrides,
        namespace_default_models=resume_record.namespace_default_models,
    )
    try:
        validated_bundle = load_plan_bundle(
            process_path, params=variables, resolved_root=(spec, plan), launch=snapshot_launch
        )
    except (OSError, TypeError, ValueError, YAMLError, CLIError) as exc:
        raise ValidationError(str(exc)) from exc

    # Dry-run output
    if dry_run:
        out.data(f"Process: {spec.name}")
        out.data(f"Steps: {len(active_step_ids)}")
        out.data(f"Levels: {len(levels)}")
        lane_count = len(plan.execution_lanes)
        if lane_count > 1:
            out.data(f"Execution lanes: {lane_count}")
            for lane in plan.execution_lanes:
                role = f" role={lane.comparison_role}" if lane.comparison_role else ""
                replica = f" r{lane.replica_index}" if lane.replica_index else ""
                out.data(
                    f"  - {lane.lane_id} (profile={lane.execution_profile}, "
                    f"adapter={lane.adapter}{replica}){role}"
                )
        out.data("")
        for level_idx, level in enumerate(levels):
            step_descs = []
            for step_id in level:
                target = step_map[step_id]
                mode = target.mode
                if target.fan_out is not None:
                    items = target.fan_out.items
                    if lane_count > 1:
                        mode = (
                            f"agent, fan-out: {len(items)} items × "
                            f"{lane_count} lanes = {len(items) * lane_count} tasks"
                        )
                    else:
                        mode = f"agent, fan-out: {len(items)} items"
                if target.repeat is not None:
                    mode = f"{mode}, repeat: {format_repeat_summary(target.repeat)}"
                if target.reuse_policy == "never":
                    mode = f"{mode}, reuse: never"
                if step_id in skip_set:
                    mode = f"{mode} [SKIP]"
                step_descs.append(f"{step_id} ({mode})")
            parallel_note = "  [parallel]" if len(level) > 1 else ""
            out.data(f"Level {level_idx}: {', '.join(step_descs)}{parallel_note}")
        return

    # ``gcp-worker`` is the internal fan-out leg of a full-cloud Batch run.
    # Running that backend from a laptop leaves the outer orchestrator and its
    # state on the workstation, which is not a supported or durable topology.
    # GCP Batch injects BATCH_TASK_INDEX into the orchestrator container, so
    # require that runtime marker unless this invocation is the outer --cloud
    # submission handled below.
    validate_gcp_worker_topology(
        backend,
        cloud=cloud,
        batch_task_index=MetaprocEnv.BATCH_TASK_INDEX.read_str(default=None),
        orchestrator_marker=MetaprocEnv.METAPROC_GCP_ORCHESTRATOR.read_str(default=None),
    )

    # ── Local execution path ──────────────────────────────────────────

    # Compute run directory
    run_dir = compute_run_dir(spec, variables)
    run_dir.mkdir(parents=True, exist_ok=True)

    run_context = variables.get("RUN_ID", variables.get("DATE", variables.get("SCOPE", "")))
    run_id = f"{spec.name}/{run_context}"

    # Build an AuthPoolFlags snapshot from raw CLI args so the run-config
    # records the operator's intent. (The resolved-backend plug-in
    # happens later in the auth-pool construction; for the on-disk
    # config we want what the operator ASKED for, not the resolved
    # default — the resolved value is a derivation easily recovered.)
    auth_flags_for_config = AuthPoolFlags(
        auth_account=auth_account or "",
        auth_backend=auth_backend or "",
        auth_fallback_policy=auth_fallback_policy,
        auth_policy=auth_policy or "",
        auth_include_labels=tuple(auth_include_labels),
        auth_exclude_labels=tuple(auth_exclude_labels),
        auth_cross_quota_group=auth_cross_quota_group,
    )
    snapshot_bundle = None
    resource_snapshot = None
    if not paths_mod.run_config_file(run_dir).exists():
        snapshot_bundle = validated_bundle
        resource_snapshot = build_resource_run_snapshot(snapshot_bundle, run_id=run_id)
    elif not resume_record.has_resource_snapshot:
        # Older runs have no hierarchy snapshot for terminal resource reporting.
        snapshot_bundle = validated_bundle
    # The launch config this launch runs with: a new run records it, and a resume
    # records how it differs from the record once it holds the orchestrator lease below.
    launch_config = _LaunchConfig(
        variables=variables,
        step_variants=step_profile_overrides,
        variant=plan.artifact_namespace or variant,
        execution_profile=plan.execution_profile,
        artifact_namespace=plan.artifact_namespace,
        resolved_profiles=_serialize_plan_profiles(plan),
        backend=backend,
        git_sha=_get_git_sha(),
        max_spend_usd=spend_cap_usd,
        default_models=_plan_default_models(plan),
        profile_model_overrides=profile_model_overrides,
    )
    # Write run-config.yaml for a new run. A resume is only checked against it here.
    run_config = _write_run_config(
        run_dir,
        process_name=spec.name,
        process_path=process_path,
        run_id=run_context,
        variables=variables,
        backend=backend,
        variant=launch_config.variant,
        execution_profile=launch_config.execution_profile,
        artifact_namespace=launch_config.artifact_namespace,
        resolved_profiles=launch_config.resolved_profiles,
        auth_flags=auth_flags_for_config,
        max_concurrency=max_concurrency,
        resource_snapshot=resource_snapshot,
        step_variants=step_profile_overrides,
        git_sha=launch_config.git_sha,
        spec=spec,
        max_spend_usd=spend_cap_usd,
        default_models=launch_config.default_models,
        profile_model_overrides=launch_config.profile_model_overrides,
    )

    out.progress(f"run-process: {spec.name} ({len(active_step_ids)} steps, {len(levels)} levels)")
    out.progress(f"Run dir: {run_dir}")
    out.progress(f"Backend: {backend}")

    # ── Auth-pool dispatch template ────────────────────
    # Constructed once at top level and threaded through every agent step.
    # The shared binder fills the path-relative scope and step for scalar
    # and fan-out execution before either path acquires a credential.
    #
    # ``auth_flags_resolved`` is the AuthPoolFlags shape the gcp-worker
    # leg consumes. Built alongside pool_dispatch_template
    # with the worker-default backend resolved (gcp-secret-manager for
    # cloud workers) so the worker run-parallel receives an explicit
    # --auth-backend even when the operator omitted it.
    pool_dispatch_template: PoolDispatchConfig | None = None
    auth_flags_resolved = AuthPoolFlags()
    if auth_account:
        if auth_include_labels and auth_exclude_labels:
            raise CLIError(
                "--auth-include-labels and --auth-exclude-labels are mutually exclusive."
            )
        # Default backend matches the dispatch backend so cloud workers
        # read from Secret Manager and local runs read from ~/.metaproc/.
        resolved_auth_backend = (
            auth_backend
            if auth_backend is not None
            else ("gcp-secret-manager" if backend == "gcp-worker" else "local")
        )
        if resolved_auth_backend == "gcp-secret-manager":
            project = MetaprocEnv.METAPROC_GCP_PROJECT.read_str(default="")
            if not project:
                raise CLIError(
                    "METAPROC_GCP_PROJECT is not set; required for --auth-backend "
                    "gcp-secret-manager. Export it or use --auth-backend local."
                )
            pool_user = MetaprocEnv.METAPROC_AUTH_POOL.read_str(
                default=""
            ) or MetaprocEnv.USER.read_str(default="unknown")
            auth_pool_backend_obj = gcp_backend(project, pool_user=pool_user)
        elif resolved_auth_backend == "local":
            auth_pool_backend_obj = local_backend()
        else:
            raise CLIError(
                f"--auth-backend must be 'local' or 'gcp-secret-manager', "
                f"got {resolved_auth_backend!r}."
            )
        # --auth-include-labels is the priority list. Selection itself
        # validates missing labels at startup (raises KeyError naming the
        # typo). --auth-exclude-labels are operator-level pin-outs for
        # the entire dispatch.
        #
        # Default policy switching (plan-2026-05-03 Goal #1):
        # ROUND_ROBIN is the dispatch default when --auth-include-labels
        # has ≥ 2 labels and --auth-policy is unset; PRIORITY_ORDER
        # otherwise. Explicit --auth-policy priority-order reproduces
        # legacy behavior bit-for-bit.
        if auth_policy:
            try:
                resolved_selection_policy = SelectionPolicy(auth_policy)
            except ValueError as exc:
                raise CLIError(
                    f"--auth-policy must be one of "
                    f"priority-order|round-robin|least-active, got {auth_policy!r}."
                ) from exc
        elif len(auth_include_labels) >= 2:
            resolved_selection_policy = SelectionPolicy.ROUND_ROBIN
        else:
            resolved_selection_policy = SelectionPolicy.PRIORITY_ORDER
        strategy = SelectionStrategy(
            policy=resolved_selection_policy,
            labels=tuple(auth_include_labels),
        )
        excluded_pairs = tuple((auth_account, lbl) for lbl in auth_exclude_labels)
        try:
            fallback_policy_enum = FallbackPolicy(auth_fallback_policy)
        except ValueError as exc:
            raise CLIError(
                f"--auth-fallback-policy must be one of "
                f"none|same-provider|cross-provider|both, got {auth_fallback_policy!r}."
            ) from exc
        coordinator = SlotCoordinator(auth_pool_backend_obj)
        # ``Path("")`` is the truthy ``PosixPath('.')``, so the bare
        # ``Path(...) or run_dir.parent`` short-circuit pre-2026-04-27 fell
        # through to ``Path('.')`` whenever ``RUNS_DIR`` was unset and wrote
        # slot dirs at CWD. Explicit empty-string check picks the right
        # fallback (the run's parent) in that case.
        runs_dir_for_pool = Path(variables["RUNS_DIR"])
        pool_dispatch_template = PoolDispatchConfig(
            coordinator=coordinator,
            adapter=auth_account,
            runs_dir=runs_dir_for_pool,
            run_id=run_context,
            step="",  # filled per-step by _bind_pool_dispatch
            strategy=strategy,
            fallback_policy=fallback_policy_enum,
            exclude=excluded_pairs,
            cross_quota_group=auth_cross_quota_group,
        )
        # Worker-leg shape: the same authentication cohort encoded for inner
        # `run-parallel --auth-*` reconstruction. ``resolved_auth_backend``
        # carries the worker-default plug-in so a cloud worker that the
        # operator did not explicitly point at gcp-secret-manager still
        # receives `--auth-backend gcp-secret-manager`.
        auth_flags_resolved = AuthPoolFlags(
            auth_account=auth_account,
            auth_backend=resolved_auth_backend,
            auth_fallback_policy=auth_fallback_policy,
            auth_policy=auth_policy or "",
            auth_include_labels=tuple(auth_include_labels),
            auth_exclude_labels=tuple(auth_exclude_labels),
            auth_cross_quota_group=auth_cross_quota_group,
        )
        priority_repr = list(strategy.labels) or "(any active)"
        out.progress(
            f"Auth pool: adapter={auth_account} backend={resolved_auth_backend} "
            f"strategy={resolved_selection_policy.value} labels={priority_repr} "
            f"fallback={fallback_policy_enum.value}"
        )

        # Pre-flight probe gate. Before any items dispatch, real-API
        # probe every label; mark expired/cooling labels in the pool
        # and remove them from the strategy. Eliminates the "all N
        # items hit a stale token at fan-out start" pathology — by
        # the time workers launch, every selectable label has a
        # freshly-validated credential.
        from metaproc.dispatch.pool_dispatch import (  # noqa: PLC0415 -- pre-existing local import; needs review
            pre_fan_out_probe,
        )

        def _on_probe(label: str, result: object) -> None:
            if result is None:
                out.progress(f"  pre-flight probe: {label} skipped (already non-active)")
            else:
                target = getattr(result, "target_status", "?")
                note = getattr(result, "note", "")
                out.progress(f"  pre-flight probe: {label} → {target} ({note})")

        out.progress("Pre-flight probe: validating each pool label before fan-out")
        # Per-label invocation sidecars land here so operators can inspect
        # the exact probe invocation during diagnostics.
        preflight_sidecar_dir = run_dir / ".state" / "preflight-probes"
        try:
            pool_dispatch_template = pre_fan_out_probe(
                pool_dispatch_template,
                auth_pool_backend_obj,
                on_probe=_on_probe,
                sidecar_dir=preflight_sidecar_dir,
            )
        except Exception as exc:  # noqa: BLE001
            out.error(f"pre-flight probe failed: {exc}")
            raise typer.Exit(code=1) from exc
        if pool_dispatch_template.strategy.labels != strategy.labels:
            out.progress(
                f"Pre-flight: filtered strategy from {list(strategy.labels)} "
                f"→ {list(pool_dispatch_template.strategy.labels)}"
            )

    # Ancestor verification for --from/--only (after auth-pool validation
    # so operator typos in --auth-account / --auth-include-labels surface
    # before "ancestor not completed" noise).
    if (from_step or only_step) and not force:
        errors = _verify_ancestors(
            run_dir,
            plan,
            active_step_ids,
            spec,
            variables,
            expected_run_id=run_id,
            child_current=partial(
                _repeat_child_current,
                spec=spec,
                variables=variables,
                run_dir=run_dir,
                run_id=run_id,
                scope_path=(),
                profiles=_PlanningProfiles(
                    profile_files=tuple(profile_files),
                    recorded_profiles=resume_record.recorded_profiles,
                    namespace_default_models=resume_record.namespace_default_models,
                    profile_model_overrides=profile_model_overrides,
                ),
                scope_execution_profile=variant or None,
            ),
        )
        if errors:
            raise CLIError(
                f"Unsatisfied ancestors for --{'from' if from_step else 'only'} "
                f"{from_step or only_step}:\n"
                + "\n".join(errors)
                + "\nRun without --from/--only to execute the full process, or use --force, "
                "or record an override with: "
                "metaproc override <RUN_ID> <step> --process <spec> --satisfied"
            )

    overall_start = time.monotonic()

    # Orchestrate — build a plan with only active steps
    active_plan = Plan(
        generated_at=plan.generated_at,
        process=plan.process,
        params=plan.params,
        steps=[s for s in plan.steps if s.step_id in active_step_ids],
    )

    logs_dir = run_dir / LOGS_DIR
    logs_dir.mkdir(parents=True, exist_ok=True)

    # Acquire orchestrator lease (prevents concurrent orchestrators on the same run).
    command_summary = f"run-process {spec.name} --backend {backend}"
    for selected_path in only_scope_step:
        command_summary += f" --only-scope-step {selected_path}"
    if variant:
        command_summary += f" --variant {variant}"
    if artifact_namespace:
        command_summary += f" --artifact-namespace {artifact_namespace}"
    if initial_concurrency is not None:
        command_summary += f" --initial-concurrency {initial_concurrency}"
    acquire_lease(run_dir, owner_type="local", command_summary=command_summary, force=force)

    # Find and record a resume's changes only now that this orchestrator holds the lease:
    # a launch refused above left the run as it found it, and the config compared here is
    # the one no other resume can rewrite until this run ends. A resume refused here has
    # run nothing, so it releases the lease without the finalization below, which would
    # rewrite the run's summaries as a failed run.
    try:
        launch_changes = _apply_resume_config_changes(
            run_dir,
            run_config,
            process_name=spec.name,
            launch=launch_config,
            auth_flags=auth_flags_for_config,
            max_concurrency=max_concurrency,
            spec=spec,
        )
    except BaseException:
        release_lease(run_dir)
        raise
    # The operator sees the changes once recorded.
    for field, (old, new) in launch_changes.items():
        out.warning(_describe_launch_config_change(field, old, new))
    for message in _default_model_change_warnings(launch_changes, resume_record):
        out.warning(message)
    if launch_changes:
        out.warning(
            f"Recorded {len(launch_changes)} launch-config change(s) as a "
            "launch_config_change event in "
            f"{paths_mod.dispatch_config_changes_log(run_dir)}; run-config.yaml now "
            "records the launch config this resume runs with."
        )

    # The spend ledger writes `.state/`, so it opens under the lease. It counts what the
    # run has already spent: the larger of its record and the logs present here.
    spend_ledger: SpendLedger | None = None
    if spend_cap_usd is not None:
        try:
            spend_ledger = SpendLedger.open(run_dir, cap_usd=spend_cap_usd)
        except BaseException:
            release_lease(run_dir)
            raise
        unpriced = spend_ledger.unpriced_logs
        out.progress(
            f"Spend cap: {spend_cap_usd:.2f} USD; {spend_ledger.measured_usd:.2f} USD "
            "measured so far" + (f" ({unpriced} logs have no list price)" if unpriced else "")
        )

    # Leave SIGINT at Python's default so asyncio.Runner translates Ctrl-C into
    # cooperative task cancellation. SIGTERM retains the hard descendant reaper.
    install_subprocess_reaper_signal_handlers(include_sigint=False)

    finalization_state = FinalizationState.COMPLETED
    terminal_error: BaseException | None = None
    lease_lost_flag = False
    try:
        _publish_run_plan(
            run_dir,
            run_id=run_id,
            scope_path=(),
            plan=plan,
            spec=spec,
            variables=variables,
        )
        with ProcessEventLogger(paths_mod.process_events_log(run_dir)) as events:

            async def _run_local_process() -> None:
                nonlocal lease_lost_flag
                execution_context = RunExecutionContext.create(
                    backend_name=backend,
                    max_concurrency=max_concurrency,
                    initial_concurrency=initial_concurrency,
                    num_workers=num_workers,
                    machine_type=machine_type,
                    spot=spot,
                    profile_files=profile_files,
                    skip_steps=skip_set,
                    force=force,
                    only_scope_step=scope_selection,
                    only_scope_steps=batch_scope_selections,
                    scope_through_target=scope_through_target,
                    continue_on_error=continue_on_error,
                    continue_on_step_failure=continue_on_step_failure,
                    pool_dispatch_template=pool_dispatch_template,
                    auth_flags=auth_flags_resolved,
                    preflight_quota_guard=auth_preflight_quota_guard,
                    run_dir=run_dir,
                    enable_run_pool=backend == "local",
                    spend_ledger=spend_ledger,
                    recorded_profiles=resume_record.recorded_profiles,
                    namespace_default_models=resume_record.namespace_default_models,
                    profile_model_overrides=profile_model_overrides,
                )
                loop = asyncio.get_running_loop()
                orchestrate_task: asyncio.Task[None] | None = None

                def _cancel_for_lease_loss() -> None:
                    execution_context.cancellation_event.set()
                    if orchestrate_task is not None and not orchestrate_task.done():
                        orchestrate_task.cancel()

                def _on_lease_lost(_reason: str) -> None:
                    execution_context.lease_lost_event.set()
                    with suppress(RuntimeError):
                        loop.call_soon_threadsafe(_cancel_for_lease_loss)

                heartbeat = LeaseHeartbeat(run_dir, on_lease_lost=_on_lease_lost)
                primary_error: BaseException | None = None
                heartbeat.start()
                try:
                    try:
                        with _track_composite_path(process_path):
                            orchestrate_task = asyncio.create_task(
                                _orchestrate(
                                    spec=spec,
                                    plan=active_plan,
                                    collection_plan=plan,
                                    variables=variables,
                                    process_path=process_path,
                                    process_dir=process_dir,
                                    run_dir=run_dir,
                                    run_id=run_id,
                                    execution_context=execution_context,
                                    scope_execution_profile=variant or None,
                                    out=out,
                                    events=events,
                                )
                            )
                        await orchestrate_task
                    except BaseException as exc:
                        primary_error = exc
                        if isinstance(exc, asyncio.CancelledError):
                            execution_context.cancellation_event.set()
                        raise
                    finally:
                        try:
                            await execution_context.aclose()
                        except BaseException as cleanup_exc:
                            if primary_error is None:
                                primary_error = cleanup_exc
                                raise
                            primary_error.add_note(
                                f"run-owned execution cleanup also failed: {cleanup_exc!r}"
                            )
                            log.exception(
                                "run-owned execution cleanup failed after process failure for %s",
                                run_dir,
                            )
                except BaseException:
                    heartbeat.stop()
                    if heartbeat.lost:
                        lease_lost_flag = True
                        reason = heartbeat.lost_reason or "lease was displaced"
                        if isinstance(primary_error, asyncio.CancelledError):
                            raise LeaseLostError(
                                f"Lost orchestrator lease for {run_dir}: {reason}"
                            ) from primary_error
                        if primary_error is not None:
                            primary_error.add_note(f"orchestrator lease was also lost: {reason}")
                    raise
                else:
                    heartbeat.stop()
                    if heartbeat.lost:
                        lease_lost_flag = True
                        reason = heartbeat.lost_reason or "lease was displaced"
                        raise LeaseLostError(f"Lost orchestrator lease for {run_dir}: {reason}")

            asyncio.run(_run_local_process())

        # A nested selector evaluated only one branch of the root process.
        # Whole-process outputs may belong to unselected sibling steps.
        validation = (
            validate_process_outputs_detailed(spec, variables, process_dir, plan=plan)
            if not scope_selections
            else None
        )
        if validation is not None and validation.errors:
            error = CLIError(
                "process output validation failed:\n  " + "\n  ".join(validation.errors),
                output_failures=validation.output_failures,
            )
            _record_process_output_failure(run_dir, error)
            raise error
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        finalization_state = FinalizationState.TIMED_OUT
        terminal_error = exc
        raise
    except (KeyboardInterrupt, asyncio.CancelledError) as exc:
        finalization_state = FinalizationState.CANCELLED
        terminal_error = exc
        raise
    except BaseException as exc:
        finalization_state = FinalizationState.FAILED
        terminal_error = exc
        raise
    finally:
        try:
            # A displaced orchestrator must not overwrite the new owner's live summaries.
            if not lease_lost_flag and not isinstance(terminal_error, LeaseLostError):
                try:
                    finalize_run_resources(
                        run_dir,
                        outcome=finalization_state,
                        trigger="terminal",
                        terminal_error=terminal_error,
                        bundle=snapshot_bundle,
                    )
                except Exception:  # noqa: BLE001 - reporting cannot replace process outcome
                    log.exception("resource finalization failed for %s", run_dir)
                except BaseException:
                    # Preserve an already-propagating process failure even if reporting is
                    # interrupted. With no prior failure, retain normal BaseException
                    # semantics after releasing the lease below.
                    if terminal_error is None:
                        raise
                    log.exception("resource finalization interrupted for %s", run_dir)
                # Reads the resource summary written above and logs its own failures.
                try:
                    finalize_operations_summary(run_dir, outcome=finalization_state)
                except BaseException:
                    if terminal_error is None:
                        raise
                    log.exception("operations summary interrupted for %s", run_dir)
        finally:
            if not lease_lost_flag and not isinstance(terminal_error, LeaseLostError):
                release_lease(run_dir)

    overall_elapsed = fmt_timedelta(time.monotonic() - overall_start)
    out.progress(f"\n=== Process '{spec.name}' completed ({overall_elapsed}) ===")
