"""Tests for metaproc run-process — DAG orchestration command.

Tests cover:
- Dry-run output (topological levels, step modes)
- Step dispatcher routing (code, agent, fan-out, manual, composite)
- Completion detection + skip of completed steps
- Downstream invalidation on --force
- Ancestor verification for --from/--only
- Process-status.yaml generation
- Error handling and --continue-on-error
"""

from __future__ import annotations

import asyncio
import inspect
import json
import shlex
import subprocess
import sys
import textwrap
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner, Result

from metaproc.adapters.registry import ADAPTER_REGISTRY
from metaproc.cli import app
from metaproc.commands import run_parallel
from metaproc.commands.run_process import run_process_command
from metaproc.dispatch.auth_pool_flags import AuthPoolFlags
from metaproc.dispatch.pool_dispatch import PoolDispatchConfig
from metaproc.engine.dep_state import fingerprint_step
from metaproc.engine.operations_summary import read_operations_summary
from metaproc.errors import CLIError
from metaproc.io import read_yaml_file, to_yaml_string
from metaproc.io.digests import file_sha256
from metaproc.io.state_io import write_result_at
from metaproc.logutil.resource_events import read_events
from metaproc.models.resource_budget import FinalizationState
from metaproc.models.resources import ResourcesDocument, SampleEvent, read_resources_document
from metaproc.models.runtime import ResultRecord
from metaproc.runpool.backend import LaunchBackend
from metaproc.runpool.pool import RunPool, RunPoolConfig

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SYNTHETIC_PROCESS = str(
    _REPO_ROOT / "tests" / "fixtures" / "fingerprint_smoke" / "fingerprint-smoke.process.md"
)

from metaproc.commands.helpers import validate_gcp_worker_topology
from metaproc.commands.run_process import (
    RunExecutionContext,
    _cloud_profile_digests,
    _execute_code_step,
    _execute_composite_step,
    _execute_fan_out_step,
    _execute_gcp_worker_dispatch,
    _execute_manual_step,
    _finish_deferred_fan_out_attempts,
    _invalidate_downstream,
    _is_step_completed,
    _maybe_cascade_for_collected_inputs,
    _maybe_cascade_for_fingerprint,
    _orchestrate,
    _preflight_plan_adapters,
    _publish_run_plan,
    _read_recorded_step_hash,
    _read_step_failure_error,
    _read_step_status,
    _refresh_run_plan_item_keys,
    _run_agent_subprocess,
    _validate_backend_topology,
    _verify_ancestors,
    _write_process_status,
)
from metaproc.commands.status import _load_plan_from_run
from metaproc.engine.collected_inputs import CollectedDocument, record_collected_inputs
from metaproc.engine.discovery import FanOutDiscovery
from metaproc.engine.fan_in import build_outcome_manifest
from metaproc.engine.graph import topo_sort
from metaproc.engine.pathing import compute_task_state_dir
from metaproc.engine.run_status import scan_run_status
from metaproc.engine.write_boundary import RepoSnapshot, WriteTarget
from metaproc.io.state_io import (
    mark_completed_at,
    mark_running_at,
    read_attempt_history_at,
    read_collected_inputs_at,
    read_manual_ack_at,
    read_run_plan,
    read_status_at,
    reconcile_stale_running,
    write_manual_ack_at,
    write_run_plan,
    write_status_at,
)
from metaproc.models.authored import ForEach, IOSpec, ProcessSpec, ProcessStep
from metaproc.models.plan import (
    FanOut,
    Plan,
    ResolvedAdapter,
    ResolvedStep,
    RunPlanSnapshot,
    RunPlanStep,
)
from metaproc.models.runtime import (
    AttemptDisposition,
    ManualAckRecord,
    StatusRecord,
)
from metaproc.paths import (
    COLLECTED_INPUTS_FILE,
    LOGS_DIR,
    ORCHESTRATOR_LEASE_FILE,
    STATE_DIR,
    STATUS_FILE,
)
from metaproc.paths import STATE_DIR as _STATE_DIR
from metaproc.paths import TASKS_SUBDIR as _TASKS_SUBDIR
from metaproc.runpool.process_events import ProcessEventLogger
from metaproc.runtime_projection import scan_task_output_projection
from metaproc.viz_loader import load_plan_bundle_from_run


class FakeOut:
    """Minimal stand-in for the ``out`` progress-reporting object."""

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.warnings: list[str] = []

    def progress(self, msg: str) -> None:
        self.messages.append(msg)

    def warning(self, msg: str) -> None:
        self.warnings.append(msg)


def test_adapter_preflight_skips_active_steps_without_agent_leaves() -> None:
    adapter = MagicMock()
    adapter.preflight.return_value = "unexpected drift warning"
    plan = Plan(
        process="adapterless",
        steps=[
            ResolvedStep(step_id="prepare", mode="code"),
            ResolvedStep(step_id="scope", mode="composite"),
        ],
    )

    with patch("metaproc.commands.run_process.get_adapter", return_value=adapter):
        messages = _preflight_plan_adapters(
            plan,
            active_step_ids={"prepare", "scope"},
        )

    assert messages == []
    adapter.preflight.assert_not_called()


@pytest.mark.parametrize(
    ("options", "refused"),
    [
        ((), True),
        (("--cloud",), True),
        (("--cloud", "--from", "prepare"), True),
        (("--cloud", "--only", "prepare"), False),
        (("--cloud", "--skip", "mapped"), False),
    ],
)
def test_gcp_worker_rejects_active_mapped_composite_before_execution_or_submission(
    tmp_path: Path, options: tuple[str, ...], refused: bool
) -> None:
    process_dir = tmp_path / "process"
    process_dir.mkdir()
    marker = tmp_path / "upstream-ran"
    (process_dir / "roster.md").write_text(
        "---\nprogress:\n  items:\n    - item: one\n---\n",
        encoding="utf-8",
    )
    (process_dir / "child.process.md").write_text(
        "---\nprocess:\n  name: child\n  steps: []\n---\n",
        encoding="utf-8",
    )
    process_path = process_dir / "parent.process.md"
    process_path.write_text(
        textwrap.dedent(
            f"""\
            ---
            process:
              name: unsupported-worker-map
              deps:
                roster: {{ path: ./roster.md, as: path }}
                child: {{ path: ./child.process.md, as: path }}
              steps:
                - id: prepare
                  mode: code
                  command: touch {marker}
                  outputs:
                    marker: {{path: "{marker}", kind: file}}
                - id: mapped
                  mode: composite
                  uses: deps.child
                  inputs:
                    marker: {{ref: prepare.marker}}
                  for_each:
                    over: deps.roster
                    bind: item
                    bind_fields: [item]
                    key: "{{{{item}}}}"
            ---
            """
        ),
        encoding="utf-8",
    )

    fake_dispatch = AsyncMock(return_value=MagicMock(job_id="test-job", state="OK", exit_code=0))
    with (
        patch("metaproc.engine.preflight.run_cloud_preflight_warnings", return_value=[]),
        patch("metaproc.engine.preflight.run_cloud_preflight", return_value=[]),
        patch("metaproc.cloud.gcp.worker_dispatch.build_gcp_config_from_env"),
        patch("metaproc.cloud.gcp.orchestrator_dispatch.dispatch_orchestrator", fake_dispatch),
    ):
        result = CliRunner().invoke(
            app,
            [
                "run-process",
                str(process_path),
                "--var",
                f"RUNS_DIR={tmp_path / 'runs'}",
                "--var",
                "RUN_ID=unsupported-worker-map",
                "--backend",
                "gcp-worker",
                *options,
            ],
        )

    if refused:
        assert result.exit_code != 0
        assert "mapped composite steps do not yet support gcp-worker" in str(result.exception)
        fake_dispatch.assert_not_awaited()
    else:
        assert result.exit_code == 0, result.output
        fake_dispatch.assert_awaited_once()
    assert not marker.exists()


def test_backend_topology_allows_local_mapped_composites() -> None:
    spec = ProcessSpec(
        name="local-map",
        steps=[
            ProcessStep(
                id="mapped",
                mode="composite",
                uses="deps.child",
                for_each=ForEach(over="deps.items", bind="item", bind_fields=["item"]),
            )
        ],
    )

    _validate_backend_topology(
        spec,
        active_step_ids={"mapped"},
        backend_name="local",
    )


def test_cloud_rejects_multiple_lanes_before_submitting_orchestrator(tmp_path: Path) -> None:
    process_path = tmp_path / "multi-lane.process.md"
    process_path.write_text(
        textwrap.dedent("""\
            ---
            process:
              name: multi-lane
              lane_matrix:
                profiles: [claude-opus, codex-cli]
              steps:
                - id: prepare
                  mode: code
                  command: "true"
            ---
            """),
        encoding="utf-8",
    )
    with (
        patch("metaproc.engine.preflight.run_cloud_preflight_warnings", return_value=[]),
        patch("metaproc.engine.preflight.run_cloud_preflight", return_value=[]) as preflight,
        patch("metaproc.cloud.gcp.orchestrator_dispatch.dispatch_orchestrator") as dispatch,
    ):
        result = CliRunner().invoke(
            app,
            [
                "run-process",
                str(process_path),
                "--var",
                f"RUNS_DIR={tmp_path / 'runs'}",
                "--var",
                "RUN_ID=multi-lane",
                "--backend",
                "gcp-worker",
                "--cloud",
            ],
        )

    assert result.exit_code != 0
    assert "lane_matrix with multiple lanes (2: claude-opus, codex-cli)" in str(result.exception)
    preflight.assert_not_called()
    dispatch.assert_not_called()


def test_adapter_preflight_checks_each_active_agent_adapter_once() -> None:
    adapter = MagicMock()
    adapter.preflight.return_value = "agent drift warning"
    plan = Plan(
        process="agents",
        steps=[
            ResolvedStep(step_id="first", mode="agent"),
            ResolvedStep(step_id="second", mode="agent"),
            ResolvedStep(step_id="inactive", mode="agent"),
        ],
    )

    with patch("metaproc.commands.run_process.get_adapter", return_value=adapter):
        messages = _preflight_plan_adapters(
            plan,
            active_step_ids={"first", "second"},
        )

    assert messages == ["agent drift warning"]
    adapter.preflight.assert_called_once_with()


@contextmanager
def _test_execution_context(
    *,
    max_concurrency: int | None = None,
    profile_files: Sequence[Path] = (),
    pool_dispatch_template: PoolDispatchConfig | None = None,
) -> Generator[RunExecutionContext]:
    context = RunExecutionContext.create(
        max_concurrency=max_concurrency,
        profile_files=profile_files,
        pool_dispatch_template=pool_dispatch_template,
    )
    try:
        yield context
    finally:
        context.close()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TimeoutError("deadline"), FinalizationState.TIMED_OUT),
        (RuntimeError("boom"), FinalizationState.FAILED),
    ],
)
def test_run_process_passes_causal_failure_to_resource_finalizer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    expected: FinalizationState,
) -> None:
    process_path = tmp_path / "causal.process.md"
    process_path.write_text(
        "---\nprocess:\n  name: causal\n  steps:\n    - id: noop\n"
        "      mode: code\n      command: 'true'\n---\n"
    )

    async def fail_orchestration(**_kwargs: object) -> None:
        raise error

    monkeypatch.setattr("metaproc.commands.run_process._orchestrate", fail_orchestration)
    result = CliRunner().invoke(
        app,
        [
            "run-process",
            str(process_path),
            "--var",
            f"RUNS_DIR={tmp_path / 'runs'}",
            "--var",
            "RUN_ID=run-1",
        ],
    )

    assert result.exit_code != 0
    document = read_resources_document(tmp_path / "runs" / "run-1" / "resources.json")
    assert isinstance(document, ResourcesDocument)
    assert document.finalization is not None
    assert document.finalization.state is expected
    assert document.finalization.terminal_error_type == type(error).__name__
    operations = read_operations_summary(tmp_path / "runs" / "run-1").summary
    assert operations is not None
    assert operations.trigger == "finalization"
    assert operations.run is not None
    assert (operations.run.state, operations.run.state_source) == (expected.value, "finalization")


def test_run_process_outcome_survives_a_failing_operations_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process_path = tmp_path / "ok.process.md"
    process_path.write_text(
        "---\nprocess:\n  name: ok\n  steps:\n    - id: noop\n"
        "      mode: code\n      command: 'true'\n---\n"
    )

    def broken_summary(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("summary exploded")

    monkeypatch.setattr(
        "metaproc.engine.operations_summary.build_operations_summary", broken_summary
    )
    result = CliRunner().invoke(
        app,
        [
            "run-process",
            str(process_path),
            "--var",
            f"RUNS_DIR={tmp_path / 'runs'}",
            "--var",
            "RUN_ID=run-1",
        ],
    )

    assert result.exit_code == 0, result.output
    run_dir = tmp_path / "runs" / "run-1"
    assert (run_dir / "resource-usage-summary.md").is_file()
    assert not (run_dir / "operations-summary.md").exists()


def test_run_process_preserves_original_failure_and_releases_lease_when_finalizer_interrupts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process_path = tmp_path / "causal.process.md"
    process_path.write_text(
        "---\nprocess:\n  name: causal\n  steps:\n    - id: noop\n"
        "      mode: code\n      command: 'true'\n---\n"
    )

    original_error = RuntimeError("orchestration failed")

    async def fail_orchestration(**_kwargs: object) -> None:
        raise original_error

    def interrupt_finalizer(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    released: list[Path] = []
    monkeypatch.setattr("metaproc.commands.run_process._orchestrate", fail_orchestration)
    monkeypatch.setattr(
        "metaproc.commands.run_process.finalize_run_resources",
        interrupt_finalizer,
    )
    monkeypatch.setattr(
        "metaproc.commands.run_process.release_lease",
        lambda run_dir: released.append(run_dir),
    )

    result = CliRunner().invoke(
        app,
        [
            "run-process",
            str(process_path),
            "--var",
            f"RUNS_DIR={tmp_path / 'runs'}",
            "--var",
            "RUN_ID=run-1",
        ],
    )

    assert result.exception is original_error
    assert released == [tmp_path / "runs" / "run-1"]


def test_run_process_preserves_original_failure_when_pool_shutdown_also_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process_path = tmp_path / "causal.process.md"
    process_path.write_text(
        "---\nprocess:\n  name: causal\n  steps:\n    - id: noop\n"
        "      mode: code\n      command: 'true'\n---\n"
    )
    original_error = RuntimeError("orchestration failed")

    async def fail_orchestration(**_kwargs: object) -> None:
        raise original_error

    context = RunExecutionContext.create(
        max_concurrency=None,
        run_dir=tmp_path / "runs" / "run-1",
        enable_run_pool=True,
    )
    assert context.run_pool_owner is not None
    pool = MagicMock()
    pool.shutdown = AsyncMock(side_effect=OSError("pool shutdown failed"))
    context.run_pool_owner.pool = pool

    monkeypatch.setattr("metaproc.commands.run_process._orchestrate", fail_orchestration)
    monkeypatch.setattr(
        "metaproc.commands.run_process.RunExecutionContext.create",
        lambda **_kwargs: context,
    )

    result = CliRunner().invoke(
        app,
        [
            "run-process",
            str(process_path),
            "--var",
            f"RUNS_DIR={tmp_path / 'runs'}",
            "--var",
            "RUN_ID=run-1",
        ],
    )

    assert result.exception is original_error
    assert getattr(original_error, "__notes__", []) == [
        "run-owned execution cleanup also failed: OSError('pool shutdown failed')"
    ]
    pool.shutdown.assert_awaited_once()


def test_run_process_cancels_and_skips_finalizers_on_lease_loss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from metaproc.io.orchestrator_lease import (  # noqa: PLC0415 -- test-only lease helper
        LeaseHeartbeat,
    )

    process_path = tmp_path / "lease-loss.process.md"
    process_path.write_text(
        "---\nprocess:\n  name: lease-loss\n  steps:\n    - id: noop\n"
        "      mode: code\n      command: 'true'\n---\n"
    )
    run_dir = tmp_path / "runs" / "run-1"
    context = RunExecutionContext.create(
        max_concurrency=None,
        run_dir=run_dir,
        enable_run_pool=True,
    )
    assert context.run_pool_owner is not None
    pool = MagicMock()
    pool.shutdown = AsyncMock()
    context.run_pool_owner.pool = pool

    async def slow_orchestration(**_kwargs: object) -> None:
        # Simulate another orchestrator process taking over the lease mid-run.
        lease_file = run_dir / ".state" / "orchestrator-lease.yaml"
        data = read_yaml_file(lease_file)
        data["owner_token"] = "foreign-orchestrator-token"
        lease_file.write_text(to_yaml_string(data), encoding="utf-8")
        await asyncio.sleep(10)

    finalizers_called: list[str] = []
    monkeypatch.setattr("metaproc.commands.run_process._orchestrate", slow_orchestration)
    monkeypatch.setattr(
        "metaproc.commands.run_process.RunExecutionContext.create",
        lambda **_kwargs: context,
    )
    monkeypatch.setattr(
        "metaproc.commands.run_process.LeaseHeartbeat",
        lambda rd, **kw: LeaseHeartbeat(rd, interval=0.05, **kw),
    )
    monkeypatch.setattr(
        "metaproc.commands.run_process.finalize_run_resources",
        lambda *_a, **_kw: finalizers_called.append("resources"),
    )
    monkeypatch.setattr(
        "metaproc.commands.run_process.finalize_operations_summary",
        lambda *_a, **_kw: finalizers_called.append("operations"),
    )

    result = CliRunner().invoke(
        app,
        [
            "run-process",
            str(process_path),
            "--var",
            f"RUNS_DIR={tmp_path / 'runs'}",
            "--var",
            "RUN_ID=run-1",
        ],
    )

    assert result.exit_code != 0
    assert "Lost orchestrator lease" in (result.output + str(result.exception or ""))
    pool.suppress_status_writes.assert_called_once_with()
    pool.shutdown.assert_awaited_once_with(timeout_s=0.0)
    assert finalizers_called == []
    assert (run_dir / ".state" / "orchestrator-lease.yaml").exists()


def test_run_process_skips_finalizers_when_non_cancel_error_and_lease_lost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from metaproc.io.orchestrator_lease import (  # noqa: PLC0415 -- test-only lease helper
        LeaseHeartbeat,
    )

    process_path = tmp_path / "lease-loss-err.process.md"
    process_path.write_text(
        "---\nprocess:\n  name: lease-loss-err\n  steps:\n    - id: noop\n"
        "      mode: code\n      command: 'true'\n---\n"
    )
    run_dir = tmp_path / "runs" / "run-1"
    boom = RuntimeError("step boom")

    async def fail_after_lease_loss(**kwargs: object) -> None:
        exec_ctx = kwargs["execution_context"]
        assert isinstance(exec_ctx, RunExecutionContext)
        lease_file = run_dir / ".state" / "orchestrator-lease.yaml"
        data = read_yaml_file(lease_file)
        data["owner_token"] = "foreign-orchestrator-token"
        lease_file.write_text(to_yaml_string(data), encoding="utf-8")
        # Wait for the heartbeat thread to observe displacement and cancel us,
        # then exit via a non-CancelledError exception (simulating a task that
        # failed with a domain error at the same moment the lease was lost).
        try:
            await asyncio.sleep(2.0)
        except asyncio.CancelledError:
            pass
        assert exec_ctx.lease_lost_event.is_set()
        raise boom

    finalizers_called: list[str] = []
    monkeypatch.setattr("metaproc.commands.run_process._orchestrate", fail_after_lease_loss)
    monkeypatch.setattr(
        "metaproc.commands.run_process.LeaseHeartbeat",
        lambda rd, **kw: LeaseHeartbeat(rd, interval=0.05, **kw),
    )
    monkeypatch.setattr(
        "metaproc.commands.run_process.finalize_run_resources",
        lambda *_a, **_kw: finalizers_called.append("resources"),
    )
    monkeypatch.setattr(
        "metaproc.commands.run_process.finalize_operations_summary",
        lambda *_a, **_kw: finalizers_called.append("operations"),
    )

    result = CliRunner().invoke(
        app,
        [
            "run-process",
            str(process_path),
            "--var",
            f"RUNS_DIR={tmp_path / 'runs'}",
            "--var",
            "RUN_ID=run-1",
        ],
    )

    assert result.exception is boom
    assert finalizers_called == []
    assert (run_dir / ".state" / "orchestrator-lease.yaml").exists()


def test_agent_subprocesses_do_not_block_the_dag_event_loop(tmp_path: Path) -> None:
    """Independent non-fan-out agent steps can occupy the same DAG level."""
    barrier_script = tmp_path / "barrier.py"
    barrier_script.write_text(
        textwrap.dedent(
            """
            import sys
            import time
            from pathlib import Path

            mine = Path(sys.argv[1])
            other = Path(sys.argv[2])
            mine.write_text("ready")
            deadline = time.monotonic() + 1
            while not other.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            raise SystemExit(0 if other.exists() else 1)
            """
        ).lstrip(),
        encoding="utf-8",
    )
    one_ready = tmp_path / "one.ready"
    two_ready = tmp_path / "two.ready"

    async def run_both() -> tuple[int, int]:
        return await asyncio.gather(
            _run_agent_subprocess(
                [sys.executable, str(barrier_script), str(one_ready), str(two_ready)],
                env={},
                cwd=tmp_path,
                log_path=tmp_path / "one.log",
                timeout_s=2,
                use_filter=False,
            ),
            _run_agent_subprocess(
                [sys.executable, str(barrier_script), str(two_ready), str(one_ready)],
                env={},
                cwd=tmp_path,
                log_path=tmp_path / "two.log",
                timeout_s=2,
                use_filter=False,
            ),
        )

    assert asyncio.run(run_both()) == [0, 0]


# ── Helpers ───────────────────────────────────────────────────────


def _step(
    id: str,
    needs: list[str] | None = None,
    mode: Literal["code", "agent", "composite", "manual"] = "code",
) -> ResolvedStep:
    """Minimal ResolvedStep for orchestration tests."""
    return ResolvedStep(
        step_id=id,
        mode=mode,
        adapter=ResolvedAdapter(type="test", config={}),
        needs=needs or [],
    )


def _make_plan(*steps: ResolvedStep) -> Plan:
    return Plan(
        generated_at="2026-04-09T00:00:00",
        process="test",
        params={},
        steps=list(steps),
    )


def _make_spec(*step_ids: str) -> ProcessSpec:
    """Minimal ProcessSpec with agent steps for the given IDs."""
    return ProcessSpec(
        name="test",
        steps=[ProcessStep(id=sid, mode="agent") for sid in step_ids],
    )


def _task_state_dir_for(run_dir: Path, step_id: str) -> Path:
    """Return the per-task state dir for a non-fan-out step."""
    return run_dir / _STATE_DIR / _TASKS_SUBDIR / step_id


def _write_completed_status(run_dir: Path, step_id: str) -> None:
    """Write a completed status.yaml for a step."""
    state_dir = _task_state_dir_for(run_dir, step_id)
    state_dir.mkdir(parents=True, exist_ok=True)
    record = StatusRecord(
        run_id="test/run1",
        step_id=step_id,
        item={"step": step_id},
        state="completed",
        started_at="2026-04-09T00:00:00",
        completed_at="2026-04-09T00:01:00",
    )
    write_status_at(state_dir, record)


def _write_failed_status(run_dir: Path, step_id: str) -> None:
    """Write a failed status.yaml for a step."""
    state_dir = _task_state_dir_for(run_dir, step_id)
    state_dir.mkdir(parents=True, exist_ok=True)
    record = StatusRecord(
        run_id="test/run1",
        step_id=step_id,
        item={"step": step_id},
        state="failed",
        started_at="2026-04-09T00:00:00",
        completed_at="2026-04-09T00:01:00",
        error="test error",
    )
    write_status_at(state_dir, record)


# ── topo_sort integration ────────────────────────────────────────


class TestTopoSortIntegration:
    """Verify topo_sort levels match expected orchestration order."""

    def test_linear_chain(self) -> None:
        steps = [_step("a"), _step("b", ["a"]), _step("c", ["b"])]
        levels = topo_sort(steps)
        assert levels == [["a"], ["b"], ["c"]]

    def test_diamond(self) -> None:
        steps = [
            _step("a"),
            _step("b", ["a"]),
            _step("c", ["a"]),
            _step("d", ["b", "c"]),
        ]
        levels = topo_sort(steps)
        assert levels == [["a"], ["b", "c"], ["d"]]

    def test_mine_shape(self) -> None:
        """Mine process: fan-out → parallel post-map → join."""
        steps = [
            _step("generate-record"),
            _step("qa-check", ["generate-record"]),
            _step("create-mine-summary", ["generate-record"]),
            _step("generate-usage-report", ["generate-record"]),
            _step(
                "create-mine-overview",
                ["qa-check", "create-mine-summary", "generate-usage-report"],
            ),
        ]
        levels = topo_sort(steps)
        assert levels[0] == ["generate-record"]
        assert set(levels[1]) == {"create-mine-summary", "generate-usage-report", "qa-check"}
        assert levels[2] == ["create-mine-overview"]


# ── Completion detection ──────────────────────────────────────────


class TestCompletionDetection:
    def test_no_status_file(self, tmp_path: Path) -> None:
        assert not _is_step_completed(tmp_path, "step-a")

    def test_completed_step(self, tmp_path: Path) -> None:
        _write_completed_status(tmp_path, "step-a")
        assert _is_step_completed(tmp_path, "step-a")

    def test_completed_step_from_another_run_is_rejected(self, tmp_path: Path) -> None:
        _write_completed_status(tmp_path, "step-a")
        with pytest.raises(ValueError, match="run_id"):
            _is_step_completed(tmp_path, "step-a", expected_run_id="test/run2")

    def test_failed_step_not_complete(self, tmp_path: Path) -> None:
        _write_failed_status(tmp_path, "step-a")
        assert not _is_step_completed(tmp_path, "step-a")

    def test_process_status_fallback_for_fan_out_completion(self, tmp_path: Path) -> None:
        """Fan-out steps don't write a canonical <step>/.state/status.yaml;
        completion is only recorded in process-status.yaml. The fallback
        must recognise these as completed."""
        (tmp_path / STATE_DIR).mkdir(parents=True, exist_ok=True)
        (tmp_path / STATE_DIR / "process-status.yaml").write_text(
            textwrap.dedent(
                """\
                process: demo
                started_at: '2026-04-24T00:00:00'
                steps:
                  fan-step:
                    state: completed
                    started_at: '2026-04-24T00:00:00'
                    completed_at: '2026-04-24T00:01:00'
                state: completed
                """
            )
        )
        assert _is_step_completed(tmp_path, "fan-step")

    def test_process_status_fallback_rejects_failed_fan_out(self, tmp_path: Path) -> None:
        """The fallback must NOT accept a fan-out step whose process-status
        entry is ``failed`` (otherwise --from would run downstream over a
        partial upstream)."""
        (tmp_path / STATE_DIR).mkdir(parents=True, exist_ok=True)
        (tmp_path / STATE_DIR / "process-status.yaml").write_text(
            textwrap.dedent(
                """\
                process: demo
                started_at: '2026-04-24T00:00:00'
                steps:
                  fan-step:
                    state: failed
                state: failed
                """
            )
        )
        assert not _is_step_completed(tmp_path, "fan-step")

    def test_read_step_status(self, tmp_path: Path) -> None:
        _write_completed_status(tmp_path, "step-a")
        record = _read_step_status(tmp_path, "step-a")
        assert record is not None
        assert record.state == "completed"
        assert record.step_id == "step-a"

    def test_canonical_dir_still_works_with_outputs(self, tmp_path: Path) -> None:
        """Canonical completion is detected when declared outputs still validate."""

        _write_completed_status(tmp_path, "step-a")
        record_path = tmp_path / "other" / "record.md"
        record_path.parent.mkdir()
        record_path.write_text("ok\n")
        outputs = {"record": IOSpec(path=str(record_path))}
        assert _is_step_completed(tmp_path, "step-a", outputs=outputs, variables={})

    def test_completion_revoked_when_declared_output_missing(self, tmp_path: Path) -> None:

        _write_completed_status(tmp_path, "generate-usage-report")
        outputs = {"usage": IOSpec(path="usage.md")}
        variables = {"RUN_ID": "test"}

        assert not _is_step_completed(
            tmp_path,
            "generate-usage-report",
            outputs=outputs,
            variables=variables,
        )

        (tmp_path / "usage.md").write_text("placeholder\n")
        assert _is_step_completed(
            tmp_path,
            "generate-usage-report",
            outputs=outputs,
            variables=variables,
        )

    def test_completion_with_deferred_output_placeholder_skips_output_check(
        self, tmp_path: Path
    ) -> None:

        _write_completed_status(tmp_path, "fan-out-step")
        outputs = {"report": IOSpec(path="{{run.dir}}/reports/{{ticker}}/report.md")}

        assert _is_step_completed(
            tmp_path,
            "fan-out-step",
            outputs=outputs,
            variables={"run.dir": str(tmp_path)},
        )

    def test_fan_out_completion_skips_step_level_output_check(self, tmp_path: Path) -> None:
        (tmp_path / STATE_DIR).mkdir(parents=True, exist_ok=True)
        (tmp_path / STATE_DIR / "process-status.yaml").write_text(
            textwrap.dedent(
                """\
                process: demo
                started_at: '2026-04-24T00:00:00'
                steps:
                  predict:
                    state: completed
                state: completed
                """
            )
        )
        outputs = {"report": IOSpec(path="statistical-anchor.md")}

        assert not _is_step_completed(tmp_path, "predict", outputs=outputs, variables={})
        assert _is_step_completed(
            tmp_path,
            "predict",
            outputs=outputs,
            variables={},
            is_fan_out=True,
        )


# ── Recorded step-hash mirror ────────────────────────────────────


class TestRecordedStepHash:
    """Phase 1.2 of plan-2026-05-20-metaproc-step-fingerprint-and-status.md.

    ``_read_recorded_step_hash`` is the single read-side for the step-level
    fingerprint mirror in process-status.yaml, with a fallback to per-task
    result.yaml so old runs that pre-date the mirror still resume cleanly.
    """

    def test_returns_none_when_nothing_on_disk(self, tmp_path: Path) -> None:
        assert _read_recorded_step_hash(tmp_path, "step-a") is None

    def test_reads_from_process_status_mirror(self, tmp_path: Path) -> None:
        (tmp_path / STATE_DIR).mkdir(parents=True, exist_ok=True)
        (tmp_path / STATE_DIR / "process-status.yaml").write_text(
            textwrap.dedent(
                """\
                process: demo
                started_at: '2026-05-20T00:00:00'
                steps:
                  step-a:
                    state: completed
                    recorded_step_hash: deadbeef00000001
                state: completed
                """
            )
        )
        assert _read_recorded_step_hash(tmp_path, "step-a") == "deadbeef00000001"

    def test_falls_back_to_per_task_result_yaml(self, tmp_path: Path) -> None:
        """Old runs that completed before the mirror landed have no
        ``recorded_step_hash`` in process-status.yaml — fall through to the
        per-task result.yaml that ``fingerprint_step`` wrote inline."""

        _write_completed_status(tmp_path, "step-a")
        state_dir = _task_state_dir_for(tmp_path, "step-a")
        write_result_at(
            state_dir,
            ResultRecord(
                run_id="test/run1",
                step_id="step-a",
                state="completed",
                validated=True,
                outputs={},
                published_at="2026-05-20T00:00:00",
                step_hash="legacy0000000001",
            ),
        )
        # process-status.yaml absent — fallback path
        assert _read_recorded_step_hash(tmp_path, "step-a") == "legacy0000000001"

    def test_falls_back_when_mirror_lacks_hash(self, tmp_path: Path) -> None:
        """Mirror exists but predates Phase 1.2 (no recorded_step_hash field).
        Per-task result.yaml is the only source of the prior fingerprint."""

        (tmp_path / STATE_DIR).mkdir(parents=True, exist_ok=True)
        (tmp_path / STATE_DIR / "process-status.yaml").write_text(
            textwrap.dedent(
                """\
                process: demo
                started_at: '2026-05-20T00:00:00'
                steps:
                  step-a:
                    state: completed
                state: completed
                """
            )
        )
        _write_completed_status(tmp_path, "step-a")
        state_dir = _task_state_dir_for(tmp_path, "step-a")
        write_result_at(
            state_dir,
            ResultRecord(
                run_id="test/run1",
                step_id="step-a",
                state="completed",
                validated=True,
                outputs={},
                published_at="2026-05-20T00:00:00",
                step_hash="legacy0000000002",
            ),
        )
        assert _read_recorded_step_hash(tmp_path, "step-a") == "legacy0000000002"

    def test_returns_none_for_legacy_completion_with_no_fingerprint(self, tmp_path: Path) -> None:
        """Old run that completed before any fingerprinting existed: no
        recorded_step_hash anywhere. Helper returns None so the caller can
        treat the step as a 'legacy completion' rather than a mismatch."""
        _write_completed_status(tmp_path, "step-a")  # no result.yaml written
        assert _read_recorded_step_hash(tmp_path, "step-a") is None


# ── Fingerprint-driven invalidation ──────────────────────────────


class TestFingerprintInvalidation:
    """Phase 1.3 of plan-2026-05-20-metaproc-step-fingerprint-and-status.md.

    Editing a step's prompt/runbook content must invalidate that step
    (so it re-runs) and cascade to downstream steps. Old runs that
    completed before the fingerprint mirror existed must NOT re-execute on
    upgrade — they fall back to 'legacy completion'.
    """

    def _step_with_runbook(self, tmp_path: Path, step_id: str, runbook: Path) -> ResolvedStep:
        return ResolvedStep(
            step_id=step_id,
            mode="agent",
            adapter=ResolvedAdapter(type="test", config={}),
            prompt_paths=[str(runbook)],
            outputs={"out": IOSpec(path=f"{tmp_path}/{step_id}.md")},
        )

    def test_fingerprint_match_keeps_step_completed(self, tmp_path: Path) -> None:
        runbook = tmp_path / "runbook.md"
        runbook.write_text("body v1\n")
        step = self._step_with_runbook(tmp_path, "step-a", runbook)

        _write_completed_status(tmp_path, "step-a")
        (tmp_path / STATE_DIR).mkdir(parents=True, exist_ok=True)
        (tmp_path / STATE_DIR / "process-status.yaml").write_text(
            textwrap.dedent(
                f"""\
                process: demo
                started_at: '2026-05-20T00:00:00'
                steps:
                  step-a:
                    state: completed
                    recorded_step_hash: {fingerprint_step(step)}
                state: completed
                """
            )
        )
        assert _is_step_completed(tmp_path, "step-a", step=step) is True

    def test_fingerprint_mismatch_demotes_to_not_completed(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        runbook = tmp_path / "runbook.md"
        runbook.write_text("body v1\n")
        step = self._step_with_runbook(tmp_path, "step-a", runbook)

        _write_completed_status(tmp_path, "step-a")
        (tmp_path / STATE_DIR).mkdir(parents=True, exist_ok=True)
        (tmp_path / STATE_DIR / "process-status.yaml").write_text(
            textwrap.dedent(
                """\
                process: demo
                started_at: '2026-05-20T00:00:00'
                steps:
                  step-a:
                    state: completed
                    recorded_step_hash: aaaaaaaaaaaaaaaa
                state: completed
                """
            )
        )
        with caplog.at_level("INFO"):
            assert _is_step_completed(tmp_path, "step-a", step=step) is False
        assert "fingerprint changed" in caplog.text
        assert "aaaaaaaaaaaaaaaa" in caplog.text

    def test_legacy_completion_kept_when_no_recorded_hash(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Old run that finished before recorded_step_hash existed must stay
        completed when the operator upgrades and resumes."""
        runbook = tmp_path / "runbook.md"
        runbook.write_text("body\n")
        step = self._step_with_runbook(tmp_path, "step-a", runbook)

        _write_completed_status(tmp_path, "step-a")  # no result.yaml, no mirror
        with caplog.at_level("INFO"):
            assert _is_step_completed(tmp_path, "step-a", step=step) is True
        assert "legacy completion" in caplog.text

    def test_step_param_default_none_preserves_old_behavior(self, tmp_path: Path) -> None:
        """Callers that don't pass ``step=`` get the pre-Phase-1.3 verdict
        (fingerprint ignored). Keeps legacy tests and ad-hoc callers stable."""
        _write_completed_status(tmp_path, "step-a")
        assert _is_step_completed(tmp_path, "step-a") is True

    def test_cascade_renames_descendants_status_yaml(self, tmp_path: Path) -> None:
        runbook = tmp_path / "rb.md"
        runbook.write_text("v1\n")
        step_a = self._step_with_runbook(tmp_path, "a", runbook)
        step_b = ResolvedStep(
            step_id="b",
            mode="code",
            adapter=ResolvedAdapter(type="test", config={}),
            needs=["a"],
        )
        step_c = ResolvedStep(
            step_id="c",
            mode="code",
            adapter=ResolvedAdapter(type="test", config={}),
            needs=["b"],
        )
        plan = _make_plan(step_a, step_b, step_c)

        _write_completed_status(tmp_path, "a")
        _write_completed_status(tmp_path, "b")
        _write_completed_status(tmp_path, "c")
        (tmp_path / STATE_DIR).mkdir(parents=True, exist_ok=True)
        (tmp_path / STATE_DIR / "process-status.yaml").write_text(
            textwrap.dedent(
                """\
                process: demo
                started_at: '2026-05-20T00:00:00'
                steps:
                  a:
                    state: completed
                    recorded_step_hash: stalehash00000001
                state: completed
                """
            )
        )

        out = FakeOut()
        invalidated = _maybe_cascade_for_fingerprint(
            tmp_path, plan, step_a, variables=None, out=out
        )
        assert set(invalidated) == {"a", "b", "c"}
        for step_id in ("a", "b", "c"):
            sd = _task_state_dir_for(tmp_path, step_id)
            assert not (sd / STATUS_FILE).exists()
            assert (sd / "status.yaml.stale").exists()

    def test_cascade_no_op_when_fingerprint_matches(self, tmp_path: Path) -> None:
        runbook = tmp_path / "rb.md"
        runbook.write_text("v1\n")
        step_a = self._step_with_runbook(tmp_path, "a", runbook)
        plan = _make_plan(step_a)

        _write_completed_status(tmp_path, "a")
        (tmp_path / STATE_DIR).mkdir(parents=True, exist_ok=True)
        (tmp_path / STATE_DIR / "process-status.yaml").write_text(
            textwrap.dedent(
                f"""\
                process: demo
                started_at: '2026-05-20T00:00:00'
                steps:
                  a:
                    state: completed
                    recorded_step_hash: {fingerprint_step(step_a)}
                state: completed
                """
            )
        )
        out = FakeOut()
        invalidated = _maybe_cascade_for_fingerprint(
            tmp_path, plan, step_a, variables=None, out=out
        )
        assert invalidated == []
        assert (_task_state_dir_for(tmp_path, "a") / STATUS_FILE).exists()

    def test_cascade_no_op_for_legacy_completion(self, tmp_path: Path) -> None:
        """When no fingerprint was recorded, the cascade does not fire — old
        runs upgrading to Phase 1.3 must not auto-rerun on resume."""
        runbook = tmp_path / "rb.md"
        runbook.write_text("v1\n")
        step_a = self._step_with_runbook(tmp_path, "a", runbook)
        plan = _make_plan(step_a)

        _write_completed_status(tmp_path, "a")  # no recorded hash anywhere
        out = FakeOut()
        invalidated = _maybe_cascade_for_fingerprint(
            tmp_path, plan, step_a, variables=None, out=out
        )
        assert invalidated == []


# ── Downstream invalidation ──────────────────────────────────────


class TestDownstreamInvalidation:
    def test_invalidate_linear(self, tmp_path: Path) -> None:
        plan = _make_plan(
            _step("a"),
            _step("b", ["a"]),
            _step("c", ["b"]),
        )
        _write_completed_status(tmp_path, "a")
        _write_completed_status(tmp_path, "b")
        _write_completed_status(tmp_path, "c")

        invalidated = _invalidate_downstream(tmp_path, "a", plan)
        assert set(invalidated) == {"a", "b", "c"}

        # status.yaml at the per-task state dir is renamed to .stale.
        a_state = _task_state_dir_for(tmp_path, "a")
        assert not (a_state / STATUS_FILE).exists()
        assert (a_state / "status.yaml.stale").exists()

    def test_invalidate_partial(self, tmp_path: Path) -> None:
        """Only invalidate steps that have status files."""
        plan = _make_plan(
            _step("a"),
            _step("b", ["a"]),
            _step("c", ["b"]),
        )
        _write_completed_status(tmp_path, "a")
        # b and c have no status files

        invalidated = _invalidate_downstream(tmp_path, "a", plan)
        assert invalidated == ["a"]

    def test_invalidate_diamond(self, tmp_path: Path) -> None:
        plan = _make_plan(
            _step("a"),
            _step("b", ["a"]),
            _step("c", ["a"]),
            _step("d", ["b", "c"]),
        )
        _write_completed_status(tmp_path, "b")
        _write_completed_status(tmp_path, "c")
        _write_completed_status(tmp_path, "d")

        invalidated = _invalidate_downstream(tmp_path, "b", plan)
        # b depends on nothing, d depends on b
        assert "b" in invalidated
        assert "d" in invalidated
        assert "c" not in invalidated  # c doesn't depend on b

    @staticmethod
    def _composite_scopes(tmp_path: Path) -> Plan:
        """A composite root and a downstream mapped composite, each with completed
        child steps, plus an artifact sharing the root's scope directory."""
        plan = _make_plan(
            _step("consume", mode="composite"),
            _step("enrich", ["consume"], mode="composite"),
        )
        _write_completed_status(tmp_path / "consume", "select")
        _write_completed_status(tmp_path / "consume" / "inner", "leaf")
        _write_completed_status(tmp_path / "enrich" / "a", "fetch")
        # Parent-level per-item record of the mapped composite.
        item_state = _task_state_dir_for(tmp_path, "enrich") / "a"
        item_state.mkdir(parents=True)
        write_status_at(
            item_state,
            StatusRecord(
                run_id="test/run1",
                step_id="enrich",
                item={"key": "a"},
                state="completed",
                started_at="2026-04-09T00:00:00",
            ),
        )
        (tmp_path / "consume" / "status.yaml").write_text("an output sharing the name\n")
        return plan

    def test_invalidate_keeps_composite_child_scopes_by_default(self, tmp_path: Path) -> None:
        """The fingerprint cascade and ``--force``: a re-entered composite reuses its
        completed child steps, root or downstream."""
        plan = self._composite_scopes(tmp_path)

        invalidated = _invalidate_downstream(tmp_path, "consume", plan)

        assert invalidated == ["enrich"]
        assert not (_task_state_dir_for(tmp_path, "enrich") / "a" / STATUS_FILE).exists()
        for scope, step_id in (
            (tmp_path / "consume", "select"),
            (tmp_path / "consume" / "inner", "leaf"),
            (tmp_path / "enrich" / "a", "fetch"),
        ):
            assert (_task_state_dir_for(scope, step_id) / STATUS_FILE).exists()

    def test_invalidate_root_children_reaches_only_the_roots_child_scopes(
        self, tmp_path: Path
    ) -> None:
        """The collected-input cascade re-runs the consumer's own children, nested
        scopes included, and leaves downstream composites' children and artifacts."""
        plan = self._composite_scopes(tmp_path)

        invalidated = _invalidate_downstream(
            tmp_path, "consume", plan, invalidate_root_children=True
        )

        assert invalidated == ["consume", "enrich"]
        for scope, step_id in (
            (tmp_path / "consume", "select"),
            (tmp_path / "consume" / "inner", "leaf"),
        ):
            state_dir = _task_state_dir_for(scope, step_id)
            assert not (state_dir / STATUS_FILE).exists()
            assert (state_dir / "status.yaml.stale").exists()
        assert not (_task_state_dir_for(tmp_path, "enrich") / "a" / STATUS_FILE).exists()
        assert (_task_state_dir_for(tmp_path / "enrich" / "a", "fetch") / STATUS_FILE).exists()
        assert (tmp_path / "consume" / "status.yaml").exists()

    @staticmethod
    def _mapped_shapes(tmp_path: Path) -> Plan:
        """A composite root with a mapped composite and a mapped ``code`` step
        downstream, each with one completed item."""
        fan_out = FanOut(over="roster", bind="item", source="roster.md", items=[{"item": "a"}])
        plan = _make_plan(
            _step("consume", mode="composite"),
            ResolvedStep(
                step_id="enrich",
                mode="composite",
                adapter=ResolvedAdapter(type="test", config={}),
                needs=["consume"],
                fan_out=fan_out,
            ),
            ResolvedStep(
                step_id="fetch",
                mode="code",
                adapter=ResolvedAdapter(type="test", config={}),
                needs=["consume"],
                fan_out=fan_out,
            ),
        )
        for step_id in ("enrich", "fetch"):
            item_state = _task_state_dir_for(tmp_path, step_id) / "a"
            item_state.mkdir(parents=True)
            write_status_at(
                item_state,
                StatusRecord(
                    run_id="test/run1",
                    step_id=step_id,
                    item={"key": "a"},
                    state="completed",
                    started_at="2026-04-09T00:00:00",
                ),
            )
        return plan

    def test_invalidate_renames_every_downstream_item_by_default(self, tmp_path: Path) -> None:
        """The fingerprint cascade and ``--force`` re-do completed item work, which is
        what an operator edit or an explicit force asks for."""
        plan = self._mapped_shapes(tmp_path)

        invalidated = _invalidate_downstream(tmp_path, "consume", plan)

        assert set(invalidated) == {"enrich", "fetch"}
        for step_id in ("enrich", "fetch"):
            assert not (_task_state_dir_for(tmp_path, step_id) / "a" / STATUS_FILE).exists()

    def test_keep_downstream_mapped_items_spares_non_composite_items(self, tmp_path: Path) -> None:
        """The collected-input cascade keeps a downstream mapped ``code`` step's item
        records, where the item record is the work itself rather than a parent level."""
        plan = self._mapped_shapes(tmp_path)

        invalidated = _invalidate_downstream(
            tmp_path, "consume", plan, keep_downstream_mapped_items=True
        )

        # The mapped composite's parent-level items are still renamed: its children are
        # reused when it is re-entered.
        assert invalidated == ["enrich"]
        assert not (_task_state_dir_for(tmp_path, "enrich") / "a" / STATUS_FILE).exists()
        assert (_task_state_dir_for(tmp_path, "fetch") / "a" / STATUS_FILE).exists()

    def test_invalidate_at_canonical_task_state(self, tmp_path: Path) -> None:
        """Invalidation renames status.yaml at the per-task state location.

        Completion state lives at ``<run>/.state/tasks/<step_id>/status.yaml``
        regardless of where output artifacts are templated to land.
        """
        run_dir = tmp_path / "run-1" / "mine"
        run_dir.mkdir(parents=True)
        plan = _make_plan(
            _step("generate-record"),
            ResolvedStep(
                step_id="qa-check",
                mode="code",
                adapter=ResolvedAdapter(type="test", config={}),
                needs=["generate-record"],
                outputs={
                    "qa_report": IOSpec(
                        path="{{run.parent_dir}}/{{run.id}}/mine/qa/qa-summary.md",
                    )
                },
            ),
        )
        variables = {"RUNS_DIR": str(tmp_path), "RUN_ID": "run-1"}
        qa_state = _task_state_dir_for(run_dir, "qa-check")
        qa_state.mkdir(parents=True)
        record = StatusRecord(
            run_id="test/run1",
            step_id="qa-check",
            item={"step": "qa-check"},
            state="completed",
            started_at="2026-04-09T00:00:00",
            completed_at="2026-04-09T00:01:00",
        )
        write_status_at(qa_state, record)

        invalidated = _invalidate_downstream(run_dir, "generate-record", plan, variables=variables)

        assert "qa-check" in invalidated
        assert not (qa_state / STATUS_FILE).exists()
        assert (qa_state / "status.yaml.stale").exists()
        outputs = plan.steps[1].outputs
        assert not _is_step_completed(run_dir, "qa-check", outputs=outputs, variables=variables)


class TestCollectedInputRecordReads:
    """What the collected-input check does with a record it cannot read.

    An absent record means a run that predates the record and keeps its legacy reuse.
    A record that is present but unreadable means the step ran over outcomes this
    process cannot compare, and degrades the other way, toward changed.
    """

    @staticmethod
    def _consumer_plan(run_dir: Path) -> tuple[Plan, ResolvedStep]:
        consumer = ResolvedStep(
            step_id="summarize",
            mode="code",
            adapter=ResolvedAdapter(type="test", config={}),
            needs=["scan"],
            inputs={
                "outcomes": IOSpec(
                    path=str(run_dir / "outcomes.yaml"), collect="scan", require="finished"
                )
            },
        )
        plan = _make_plan(_step("scan"), consumer, _step("report", ["summarize"]))
        _write_completed_status(run_dir, "summarize")
        _write_completed_status(run_dir, "report")
        return plan, consumer

    def _cascade(self, run_dir: Path, plan: Plan, consumer: ResolvedStep, out: FakeOut):
        return _maybe_cascade_for_collected_inputs(
            run_dir,
            plan,
            consumer,
            step_map={step.step_id: step for step in plan.steps},
            chains_by_member={},
            variables={},
            out=out,
        )

    @pytest.mark.parametrize(
        ("label", "content"),
        [
            ("corrupt YAML", "inputs: [unterminated\n"),
            # A record written by a later Metaproc with one more field: `extra="forbid"`
            # makes an older reader reject it.
            (
                "unknown field",
                (
                    "schema: metaproc:CollectedInputs/0.1\nrun_id: r\nstep_id: summarize\n"
                    "recorded_at: '2026-04-09T00:00:00'\ninputs: {}\nfuture_field: 1\n"
                ),
            ),
        ],
    )
    def test_an_unreadable_record_invalidates_the_consumer(
        self, tmp_path: Path, label: str, content: str
    ) -> None:
        plan, consumer = self._consumer_plan(tmp_path)
        state_dir = _task_state_dir_for(tmp_path, "summarize")
        (state_dir / COLLECTED_INPUTS_FILE).write_text(content, encoding="utf-8")
        out = FakeOut()

        invalidated = self._cascade(tmp_path, plan, consumer, out)

        assert invalidated == ["summarize", "report"], label
        for step_id in ("summarize", "report"):
            assert not (_task_state_dir_for(tmp_path, step_id) / STATUS_FILE).exists()
        # The operator sees the decision beside the other resume decisions, not only in
        # a log: the line names the step, the record, and what it cost.
        assert len(out.messages) == 1
        message = out.messages[0]
        assert "Step 'summarize'" in message
        assert COLLECTED_INPUTS_FILE in message
        assert str(state_dir) in message
        assert "count as changed" in message
        assert "invalidated: summarize, report" in message

    def test_an_unreadable_record_is_replaced_by_the_next_delivery(self, tmp_path: Path) -> None:
        """Recording the current documents overwrites a record that cannot be read."""
        state_dir = _task_state_dir_for(tmp_path, "summarize")
        state_dir.mkdir(parents=True)
        (state_dir / COLLECTED_INPUTS_FILE).write_text("inputs: [unterminated\n", encoding="utf-8")
        document = CollectedDocument(
            input_name="outcomes",
            upstream_step="scan",
            path=tmp_path / "outcomes.yaml",
            manifest=build_outcome_manifest(tmp_path, "scan"),
        )

        record_collected_inputs(
            tmp_path, run_id="test/run1", step_id="summarize", documents=[document]
        )

        record = read_collected_inputs_at(state_dir)
        assert record is not None
        assert record.step_id == "summarize"
        assert record.inputs["outcomes"].outcomes_sha256 == document.manifest.outcomes_sha256

    def test_an_absent_record_keeps_the_legacy_reuse(self, tmp_path: Path) -> None:
        plan, consumer = self._consumer_plan(tmp_path)
        assert not (_task_state_dir_for(tmp_path, "summarize") / COLLECTED_INPUTS_FILE).exists()
        out = FakeOut()

        invalidated = self._cascade(tmp_path, plan, consumer, out)

        assert invalidated == []
        for step_id in ("summarize", "report"):
            assert (_task_state_dir_for(tmp_path, step_id) / STATUS_FILE).exists()
        assert out.messages == []

    def test_an_unreadable_record_is_reported_even_with_nothing_to_rename(
        self, tmp_path: Path
    ) -> None:
        """A consumer whose status records are already gone still reports the record."""
        plan, consumer = self._consumer_plan(tmp_path)
        for step_id in ("summarize", "report"):
            (_task_state_dir_for(tmp_path, step_id) / STATUS_FILE).unlink()
        state_dir = _task_state_dir_for(tmp_path, "summarize")
        (state_dir / COLLECTED_INPUTS_FILE).write_text("inputs: [unterminated\n", encoding="utf-8")
        out = FakeOut()

        invalidated = self._cascade(tmp_path, plan, consumer, out)

        assert invalidated == []
        assert len(out.messages) == 1
        assert "invalidated:" not in out.messages[0]
        assert "count as changed" in out.messages[0]

    def test_an_error_rebuilding_the_documents_is_not_an_unreadable_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only the record read counts as unreadable: a readable record whose documents
        cannot be rebuilt from per-item state propagates the error and renames nothing."""
        plan, consumer = self._consumer_plan(tmp_path)
        document = CollectedDocument(
            input_name="outcomes",
            upstream_step="scan",
            path=tmp_path / "outcomes.yaml",
            manifest=build_outcome_manifest(tmp_path, "scan"),
        )
        record_collected_inputs(
            tmp_path, run_id="test/run1", step_id="summarize", documents=[document]
        )

        def unreadable_item_state(*_args: object, **_kwargs: object) -> None:
            raise PermissionError("item status is not readable")

        monkeypatch.setattr(
            "metaproc.engine.collected_inputs.build_outcome_manifest", unreadable_item_state
        )
        out = FakeOut()

        with pytest.raises(PermissionError, match="item status is not readable"):
            self._cascade(tmp_path, plan, consumer, out)

        for step_id in ("summarize", "report"):
            assert (_task_state_dir_for(tmp_path, step_id) / STATUS_FILE).exists()
        assert out.messages == []


# ── Ancestor verification ────────────────────────────────────────


class TestAncestorVerification:
    def test_all_ancestors_completed(self, tmp_path: Path) -> None:
        plan = _make_plan(
            _step("a"),
            _step("b", ["a"]),
            _step("c", ["b"]),
        )
        spec = _make_spec("a", "b", "c")
        _write_completed_status(tmp_path, "a")
        # Running only b, c — a is omitted and completed
        errors = _verify_ancestors(tmp_path, plan, {"b", "c"}, spec, {})
        assert errors == []

    def test_missing_ancestor(self, tmp_path: Path) -> None:
        plan = _make_plan(
            _step("a"),
            _step("b", ["a"]),
            _step("c", ["b"]),
        )
        spec = _make_spec("a", "b", "c")
        # a has no status file
        errors = _verify_ancestors(tmp_path, plan, {"b", "c"}, spec, {})
        assert len(errors) == 1
        assert "a" in errors[0]
        assert "no completion record" in errors[0]

    def test_failed_ancestor(self, tmp_path: Path) -> None:
        plan = _make_plan(
            _step("a"),
            _step("b", ["a"]),
            _step("c", ["b"]),
        )
        spec = _make_spec("a", "b", "c")
        _write_failed_status(tmp_path, "a")
        errors = _verify_ancestors(tmp_path, plan, {"b", "c"}, spec, {})
        assert len(errors) == 1
        assert "failed" in errors[0]


# ── Process status file ──────────────────────────────────────────


class TestProcessStatusFile:
    def test_mapped_failure_summary_counts_only_current_roster(self, tmp_path: Path) -> None:
        target = ResolvedStep(
            step_id="work",
            mode="agent",
            adapter=ResolvedAdapter(type="gemini-cli"),
            fan_out=FanOut(over="deps.items", bind="item", source="items.md"),
        )
        write_run_plan(
            tmp_path,
            RunPlanSnapshot(
                run_id="run",
                steps=[
                    RunPlanStep(
                        step_id="work",
                        mode="agent",
                        task_shape="mapped",
                        item_keys=["a", "b", "c"],
                        fingerprint=fingerprint_step(target),
                    )
                ],
            ),
        )
        for key, state, error in (
            ("a", "failed", "timeout after 600s"),
            ("b", "failed", "timeout after 600s"),
            ("c", "completed", None),
            ("old", "failed", "historical failure"),
        ):
            write_status_at(
                tmp_path / STATE_DIR / "tasks" / "work" / key,
                StatusRecord(
                    run_id="run",
                    step_id="work",
                    item={"item": key},
                    state="completed" if state == "completed" else "failed",
                    error=error,
                ),
            )
        assert _read_step_failure_error(tmp_path, target) == (
            "2 of 3 items failed (2 x timeout after 600s)"
        )

    @pytest.mark.parametrize(
        ("suffix", "extra_args", "expected_publish_state"),
        [
            ("only", ["--only", "intake", "--no-continue-on-error"], None),
            ("full", [], "blocked"),
        ],
    )
    def test_code_handler_failure_is_projected_to_run_status_and_events(
        self,
        tmp_path: Path,
        suffix: str,
        extra_args: list[str],
        expected_publish_state: str | None,
    ) -> None:
        process_dir = tmp_path / "failing-process"
        process_dir.mkdir()
        (process_dir / "handlers.py").write_text(
            "def fail(_context, _step):\n    raise RuntimeError('source attestation mismatch')\n",
            encoding="utf-8",
        )
        process_path = process_dir / "test.process.md"
        process_path.write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: failing-process
                  steps:
                    - id: intake
                      mode: code
                      handler: handlers.py:fail
                    - id: publish
                      mode: code
                      command: "true"
                      needs: [intake]
                ---
                """
            ),
            encoding="utf-8",
        )
        runs_dir = tmp_path / "runs"
        run_id = f"failed-code-handler-{suffix}"

        result = CliRunner().invoke(
            app,
            [
                "run-process",
                str(process_path),
                "--var",
                f"RUNS_DIR={runs_dir}",
                "--var",
                f"RUN_ID={run_id}",
                *extra_args,
            ],
        )

        assert result.exit_code == 1
        expected_error = "RuntimeError: source attestation mismatch"
        assert expected_error in result.output
        assert result.exception is not None
        assert expected_error in str(result.exception)

        run_dir = runs_dir / run_id
        process_status = read_yaml_file(run_dir / STATE_DIR / "process-status.yaml")
        assert process_status["state"] == "failed"
        assert expected_error in process_status["steps"]["intake"]["error"]
        if expected_publish_state is None:
            assert "publish" not in process_status["steps"]
        else:
            assert process_status["steps"]["publish"]["state"] == expected_publish_state

        events = [
            json.loads(line)
            for line in (run_dir / LOGS_DIR / "process-events.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        failure = next(event for event in events if event["event"] == "step_fail")
        assert expected_error in failure["error"]

        status = CliRunner().invoke(app, ["status", str(run_dir)])
        assert status.exit_code == 0, status.output
        assert "Status: FAILED" in status.output
        assert expected_error in status.output
        assert "Process: current" not in status.output

    def test_orchestrator_reconciles_tasks_before_topology_walk(self, tmp_path: Path) -> None:
        out = FakeOut()
        reconcile = MagicMock(return_value=2)

        with (
            _test_execution_context() as execution_context,
            patch("metaproc.commands.run_process.reconcile_stale_running", reconcile),
            patch(
                "metaproc.commands.run_process.topo_sort",
                side_effect=RuntimeError("stop after reconciliation"),
            ),
            pytest.raises(RuntimeError, match="stop after reconciliation"),
        ):
            asyncio.run(
                _orchestrate(
                    spec=ProcessSpec(name="test"),
                    plan=_make_plan(),
                    variables={},
                    process_path=tmp_path / "test.process.md",
                    process_dir=tmp_path,
                    run_dir=tmp_path / "run",
                    run_id="test/run",
                    execution_context=execution_context,
                    scope_execution_profile=None,
                    out=out,
                    events=MagicMock(),
                )
            )

        reconcile.assert_called_once_with(tmp_path / "run")
        assert out.messages == ["Reconciled 2 orphaned task(s)"]

    def test_write_running_status(self, tmp_path: Path) -> None:
        step_states = {
            "step-a": {"state": "completed"},
            "step-b": {"state": "running"},
            "step-c": {"state": "pending"},
        }
        path = _write_process_status(tmp_path, "test-process", step_states, "2026-04-09T00:00:00")
        assert path.exists()
        content = path.read_text()
        assert "test-process" in content
        assert "running" in content

    def test_all_completed_status(self, tmp_path: Path) -> None:
        step_states = {
            "step-a": {"state": "completed"},
            "step-b": {"state": "completed"},
        }
        path = _write_process_status(tmp_path, "test", step_states, "2026-04-09T00:00:00")
        content = path.read_text()
        assert "state: completed" in content

    def test_failed_overall_status(self, tmp_path: Path) -> None:
        step_states = {
            "step-a": {"state": "completed"},
            "step-b": {"state": "failed"},
        }
        path = _write_process_status(tmp_path, "test", step_states, "2026-04-09T00:00:00")
        content = path.read_text()
        assert "state: failed" in content

    @pytest.mark.parametrize(
        ("other_state", "expected"),
        [("running", "running"), ("failed", "failed")],
    )
    def test_current_work_outranks_carried_cancelled_state(
        self,
        tmp_path: Path,
        other_state: str,
        expected: str,
    ) -> None:
        path = _write_process_status(
            tmp_path,
            "test",
            {
                "prior-step": {"state": "cancelled"},
                "active-step": {"state": other_state},
            },
            "2026-04-09T00:00:00",
        )

        assert read_yaml_file(path)["state"] == expected

    def test_partial_success_ignores_carried_cancelled_state(self, tmp_path: Path) -> None:
        path = _write_process_status(
            tmp_path,
            "test",
            {
                "prior-step": {"state": "cancelled"},
                "active-step": {"state": "completed"},
            },
            "2026-04-09T00:00:00",
            active_step_ids={"active-step"},
        )

        assert read_yaml_file(path)["state"] == "completed"

    def test_partial_cancellation_uses_the_active_step_state(self, tmp_path: Path) -> None:
        path = _write_process_status(
            tmp_path,
            "test",
            {
                "prior-step": {"state": "completed"},
                "active-step": {"state": "cancelled"},
            },
            "2026-04-09T00:00:00",
            active_step_ids={"active-step"},
        )

        assert read_yaml_file(path)["state"] == "cancelled"

    @pytest.mark.parametrize("marker", [None, [], "", "depth/AFL/fetch"])
    def test_partial_status_preserves_any_scope_marker_until_explicit_clear(
        self, tmp_path: Path, marker: object
    ) -> None:
        path = _write_process_status(
            tmp_path,
            "test",
            {"depth": {"state": "skipped"}},
            "2026-04-09T00:00:00",
            selected_scope_step=("depth", "AFL", "fetch"),
        )
        prior = read_yaml_file(path)
        prior["selected_scope_step"] = marker
        if marker is None:
            prior.pop("selected_scope_step")
            path.write_text(to_yaml_string(prior) + "selected_scope_step: null\n", encoding="utf-8")
        else:
            path.write_text(to_yaml_string(prior), encoding="utf-8")

        partial = _write_process_status(
            tmp_path,
            "test",
            {"depth": {"state": "skipped"}, "review": {"state": "completed"}},
            "2026-04-09T00:00:00",
            active_step_ids={"review"},
        )
        retained_marker = "" if marker is None else marker
        assert read_yaml_file(partial)["selected_scope_step"] == retained_marker

        failed = _write_process_status(
            tmp_path,
            "test",
            {"depth": {"state": "completed"}, "review": {"state": "failed"}},
            "2026-04-09T00:00:00",
        )
        assert read_yaml_file(failed)["selected_scope_step"] == retained_marker

        complete = _write_process_status(
            tmp_path,
            "test",
            {"depth": {"state": "completed"}, "review": {"state": "completed"}},
            "2026-04-09T00:00:00",
            clear_selected_scope_step=True,
        )
        assert "selected_scope_step" not in read_yaml_file(complete)


# ── Fan-out execution ────────────────────────────────────────────


class TestFanOutExecution:
    @pytest.mark.parametrize(
        (
            "adapter_type",
            "pool_root_name",
            "expected_success",
            "expected_scope",
            "warning_fragment",
        ),
        [
            ("claude-code-cli", "runs", True, "2026-08-24/research/AAPL", None),
            ("pi-cli", "runs", True, None, "pool is configured for 'claude-code-cli'"),
            (
                "claude-code-cli",
                "other-runs",
                False,
                None,
                "outside credential pool runs directory",
            ),
        ],
    )
    def test_binds_matching_fan_out_pool_and_warns_on_mismatch(
        self,
        tmp_path: Path,
        adapter_type: str,
        pool_root_name: str,
        expected_success: bool,
        expected_scope: str | None,
        warning_fragment: str | None,
    ) -> None:
        runs_dir = tmp_path / "runs"
        run_dir = runs_dir / "2026-08-24" / "research" / "AAPL"
        source_path = tmp_path / "tickers.md"
        source_path.write_text("---\nitems: []\n---\n")
        step_def = ProcessStep(
            id="predict",
            mode="agent",
            for_each=ForEach(
                over="deps.tickers",
                bind="ticker",
                bind_fields=["ticker"],
                key="{{ticker}}",
            ),
        )
        target = ResolvedStep(
            step_id="predict",
            mode="agent",
            adapter=ResolvedAdapter(type=adapter_type, config={}),
            fan_out=FanOut(
                over="deps.tickers",
                bind="ticker",
                source=str(source_path),
                bind_fields=["ticker"],
            ),
        )
        discovery = FanOutDiscovery(
            source_path=source_path,
            item_key="ticker",
            item_fields=["ticker"],
            actionable_contexts=[{"ticker": "AAPL"}],
        )
        template = PoolDispatchConfig(
            coordinator=MagicMock(),
            adapter="claude-code-cli",
            runs_dir=tmp_path / pool_root_name,
            run_id="2026-08-24",
            step="",
        )
        run_pool = AsyncMock(return_value=[("AAPL", 0)])
        out = FakeOut()

        with (
            patch("metaproc.commands.run_process.derive_variant", return_value="test"),
            patch(
                "metaproc.commands.run_process.discover_items_from_source",
                return_value=discovery,
            ),
            patch("metaproc.commands.run_process.reconcile_stale_running", return_value=0),
            patch("metaproc.commands.run_process.run_preflight", return_value=[]),
            patch("metaproc.commands.run_process.get_backend", return_value=MagicMock()),
            patch("metaproc.commands.run_process.capture_repo_snapshot", return_value=None),
            patch("metaproc.commands.run_parallel._run_agent_pool", new=run_pool),
        ):
            invocation = _execute_fan_out_step(
                spec=ProcessSpec(name="mapped-fixture"),
                step_def=step_def,
                target=target,
                variables={},
                process_path=tmp_path / "test.process.md",
                process_dir=tmp_path,
                run_dir=run_dir,
                run_id="mapped-fixture/2026-08-24/items/AAPL",
                backend_name="local",
                max_concurrency=1,
                num_workers=1,
                machine_type="e2-standard-4",
                spot=False,
                variant_override=None,
                out=out,
                pool_dispatch_template=template,
            )
            if expected_success:
                assert asyncio.run(invocation) is True
            else:
                with pytest.raises(CLIError, match=warning_fragment):
                    asyncio.run(invocation)

        call = run_pool.await_args
        if expected_success:
            assert call is not None
            bound = call.kwargs["pool_dispatch"]
            if expected_scope is None:
                assert bound is None
            else:
                assert bound.run_id == expected_scope
                assert (bound.runs_dir / bound.run_id).resolve() == run_dir.resolve()
        else:
            assert call is None
        if warning_fragment is None:
            assert out.warnings == []
        else:
            assert any(warning_fragment in warning for warning in out.warnings)

    def test_write_boundary_still_runs_when_another_item_failed(self, tmp_path: Path) -> None:
        source_path = tmp_path / "tickers.md"
        source_path.write_text("---\nitems: []\n---\n")
        run_dir = tmp_path / "run"
        step_def = ProcessStep(
            id="predict",
            mode="agent",
            for_each=ForEach(
                over="deps.tickers",
                bind="ticker",
                bind_fields=["ticker"],
                key="{{ticker}}",
            ),
        )
        target = ResolvedStep(
            step_id="predict",
            mode="agent",
            adapter=ResolvedAdapter(type="claude-code-cli", config={}),
            outputs={"report": IOSpec(path=str(run_dir / "reports" / "{{ticker}}.md"))},
            fan_out=FanOut(
                over="deps.tickers",
                bind="ticker",
                source=str(source_path),
                bind_fields=["ticker"],
            ),
        )
        item_contexts = [{"ticker": "AAPL"}, {"ticker": "MSFT"}]
        discovery = FanOutDiscovery(
            source_path=source_path,
            item_key="ticker",
            item_fields=["ticker"],
            actionable_contexts=item_contexts,
        )
        snapshot = RepoSnapshot(repo_root=tmp_path, statuses={}, dirty_stats={})
        pool_results = [("AAPL", 1), ("MSFT", 0)]
        finalize = MagicMock(return_value=pool_results)

        with (
            patch("metaproc.commands.run_process.derive_variant", return_value="test"),
            patch(
                "metaproc.commands.run_process.discover_items_from_source",
                return_value=discovery,
            ),
            patch("metaproc.commands.run_process.reconcile_stale_running", return_value=0),
            patch("metaproc.commands.run_process.run_preflight", return_value=[]),
            patch("metaproc.commands.run_process.get_backend", return_value=MagicMock()),
            patch(
                "metaproc.commands.run_process.collect_write_targets",
                return_value=[WriteTarget(run_dir / "reports", "tree")],
            ),
            patch(
                "metaproc.commands.run_process.capture_repo_snapshot",
                side_effect=[snapshot, snapshot],
            ),
            patch(
                "metaproc.commands.run_process.repo_changes_since",
                return_value=[tmp_path / "stray.md"],
            ),
            patch(
                "metaproc.commands.run_process.filter_boundary_violations",
                return_value=[tmp_path / "stray.md"],
            ),
            patch(
                "metaproc.commands.run_parallel._run_agent_pool",
                new=AsyncMock(return_value=pool_results),
            ),
            patch(
                "metaproc.commands.run_process._finish_deferred_fan_out_attempts",
                finalize,
            ),
        ):
            result = asyncio.run(
                _execute_fan_out_step(
                    spec=ProcessSpec(name="test"),
                    step_def=step_def,
                    target=target,
                    variables={},
                    process_path=tmp_path / "test.process.md",
                    process_dir=tmp_path,
                    run_dir=run_dir,
                    run_id="test/run",
                    backend_name="local",
                    max_concurrency=None,
                    num_workers=1,
                    machine_type="e2-standard-4",
                    spot=False,
                    variant_override=None,
                    out=FakeOut(),
                )
            )

        assert result is False
        boundary_error = finalize.call_args.kwargs["boundary_error"]
        assert boundary_error is not None
        assert "stray.md" in boundary_error

    def test_uses_resolved_fan_out_source(self, tmp_path: Path) -> None:
        source_path = tmp_path / "tickers.md"
        source_path.write_text("---\nitems: []\n---\n")
        step_def = ProcessStep(
            id="generate-record",
            mode="agent",
            for_each=ForEach.model_validate(
                {"over": "deps.items", "bind": "event_id", "bind_fields": ["event_id"]}
            ),
        )
        target = ResolvedStep(
            step_id="generate-record",
            mode="agent",
            adapter=ResolvedAdapter(type="claude-code-cli", config={}),
            fan_out=FanOut(
                over="deps.items",
                bind="event_id",
                source=str(source_path),
                bind_fields=["event_id"],
            ),
        )
        out = FakeOut()

        discovery = FanOutDiscovery(
            source_path=source_path,
            item_key="event_id",
            item_fields=["event_id"],
        )

        with (
            patch("metaproc.adapters.registry.derive_variant", return_value="test-variant"),
            patch(
                "metaproc.commands.run_process.discover_items_from_source", return_value=discovery
            ),
            patch("metaproc.commands.run_process.reconcile_stale_running", return_value=0),
        ):
            result = asyncio.run(
                _execute_fan_out_step(
                    spec=ProcessSpec(name="test"),
                    step_def=step_def,
                    target=target,
                    variables={},
                    process_path=tmp_path / "test.process.md",
                    process_dir=tmp_path,
                    run_dir=tmp_path / "run",
                    run_id="run/test",
                    backend_name="local",
                    max_concurrency=None,
                    num_workers=1,
                    machine_type="e2-standard-4",
                    spot=False,
                    variant_override=None,
                    out=out,
                )
            )

        assert result is True
        assert out.messages == ["  Step 'generate-record': no actionable items (all completed)"]


# ── Composite step execution ────────────────────────────────────


def test_run_plan_snapshot_omits_sensitive_config_and_fan_out_items(tmp_path: Path) -> None:
    sentinel = "must-not-enter-run-plan"
    plan = Plan(
        process="sensitive.process.md",
        params={"PRIVATE_PARAM": sentinel},
        steps=[
            ResolvedStep(
                step_id="mapped-agent",
                mode="agent",
                adapter=ResolvedAdapter(
                    type="example-adapter",
                    config={"credential": sentinel},
                ),
                prompt_prefix=sentinel,
                fan_out=FanOut(
                    over="items",
                    bind="item",
                    source="items.md",
                    items=[{"item": f"item-{index}", "private": sentinel} for index in range(500)],
                ),
                env={"PRIVATE_ENV": sentinel},
                outputs={"report": IOSpec(path="report.md", kind="file")},
            )
        ],
    )

    spec = ProcessSpec(
        name="sensitive",
        steps=[
            ProcessStep(
                id="mapped-agent",
                mode="agent",
                for_each=ForEach(
                    over="items",
                    bind="item",
                    bind_fields=["item", "private"],
                    key="scope-{{item}}",
                ),
            )
        ],
    )
    path = _publish_run_plan(
        tmp_path,
        run_id="process/run",
        scope_path=(),
        plan=plan,
        spec=spec,
        variables={},
    )
    raw = path.read_text(encoding="utf-8")
    document = read_yaml_file(path)

    assert sentinel not in raw
    assert "private" not in raw
    assert len(raw) < 15_000
    assert set(document["run_plan"]) == {"schema", "run_id", "scope_path", "steps"}
    assert set(document["run_plan"]["steps"][0]) == {
        "fingerprint",
        "item_keys",
        "mode",
        "outputs",
        "step_id",
        "task_shape",
    }
    assert document["run_plan"]["steps"][0]["item_keys"][:2] == [
        "scope-item-0",
        "scope-item-1",
    ]


def test_run_plan_refresh_preserves_authored_reason_key(tmp_path: Path) -> None:
    """Framework disposition metadata must not consume an authored bind field."""
    step_def = ProcessStep(
        id="mapped-agent",
        mode="agent",
        for_each=ForEach(
            over="items",
            bind="reason",
            bind_fields=["reason"],
            key="{{reason}}",
        ),
    )
    target = ResolvedStep(
        step_id="mapped-agent",
        mode="agent",
        fan_out=FanOut(
            over="items",
            bind="reason",
            source="items.md",
            bind_fields=["reason"],
        ),
    )
    write_run_plan(
        tmp_path,
        RunPlanSnapshot(
            run_id="example/run-1",
            steps=[
                RunPlanStep(
                    step_id="mapped-agent",
                    mode="agent",
                    task_shape="mapped",
                    item_keys=[],
                    fingerprint="0123456789abcdef",
                )
            ],
        ),
    )

    _refresh_run_plan_item_keys(
        tmp_path,
        target=target,
        step_def=step_def,
        variables={},
        item_contexts=[{"reason": "R1"}],
    )

    snapshot = read_run_plan(tmp_path)
    assert snapshot is not None
    assert snapshot.steps[0].item_keys == ["R1"]
    assert target.fan_out is not None
    assert target.fan_out.items == [{"reason": "R1"}]


class TestCompositeStepExecution:
    def test_selected_middle_of_aligned_code_chain_executes_it_and_descendants(
        self, tmp_path: Path
    ) -> None:
        process_dir = tmp_path / "process"
        process_dir.mkdir()
        (process_dir / "roster.md").write_text(
            "---\nprogress:\n  items:\n    - item: AFL\n---\n", encoding="utf-8"
        )
        (process_dir / "chain.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: selected-aligned-chain
                  deps:
                    roster: { path: ./roster.md, as: path }
                  outputs:
                    final: { path: "{{run.dir}}/c.txt", as: path }
                  steps:
                    - id: a
                      mode: code
                      for_each:
                        over: deps.roster
                        bind: item
                        bind_fields: [item]
                        key: "{{item}}"
                      outputs:
                        out: { path: "{{run.dir}}/a.txt", kind: file }
                      command: /bin/sh -c 'printf a >> "{{run.dir}}/calls.txt"; printf a > "{{run.dir}}/a.txt"'
                    - id: b
                      mode: code
                      needs: [a]
                      for_each:
                        over: deps.roster
                        bind: item
                        bind_fields: [item]
                        key: "{{item}}"
                        align: same_key
                      outputs:
                        out: { path: "{{run.dir}}/b.txt", kind: file }
                      command: /bin/sh -c 'printf b >> "{{run.dir}}/calls.txt"; printf b > "{{run.dir}}/b.txt"'
                    - id: c
                      mode: code
                      needs: [b]
                      for_each:
                        over: deps.roster
                        bind: item
                        bind_fields: [item]
                        key: "{{item}}"
                        align: same_key
                      outputs:
                        out: { path: "{{run.dir}}/c.txt", kind: file }
                      command: /bin/sh -c 'printf c >> "{{run.dir}}/calls.txt"; printf c > "{{run.dir}}/c.txt"'
                ---
                Provider-free aligned chain.
                """
            ),
            encoding="utf-8",
        )
        (process_dir / "parent.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: selected-aligned-parent
                  deps:
                    chain: { path: ./chain.process.md, as: path }
                  steps:
                    - id: depth
                      mode: composite
                      uses: deps.chain
                      outputs:
                        final: { path: "{{run.dir}}/depth/c.txt", kind: file }
                ---
                Provider-free parent.
                """
            ),
            encoding="utf-8",
        )
        runs_dir = tmp_path / "runs"
        run_dir = runs_dir / "aligned-selected"
        args = [
            "run-process",
            str(process_dir / "parent.process.md"),
            "--var",
            f"RUNS_DIR={runs_dir}",
            "--var",
            "RUN_ID=aligned-selected",
        ]
        runner = CliRunner()
        initial = runner.invoke(app, args)
        assert initial.exit_code == 0, initial.output
        assert (run_dir / "depth/calls.txt").read_text() == "abc"

        selected_head = runner.invoke(
            app, [*args, "--only", "depth", "--only-scope-step", "depth/a"]
        )
        assert selected_head.exit_code == 0, selected_head.output
        assert (run_dir / "depth/calls.txt").read_text() == "abcabc"

        selected = runner.invoke(app, [*args, "--only", "depth", "--only-scope-step", "depth/b"])
        assert selected.exit_code == 0, selected.output
        assert (run_dir / "depth/calls.txt").read_text() == "abcabcbc"
        assert (run_dir / "depth/a.txt").read_text() == "a"

    def test_selected_nested_planner_preserves_unselected_parent_outputs(
        self, tmp_path: Path
    ) -> None:
        """A planner-only scope need not produce later ticker or mapped outputs."""

        process_dir = tmp_path / "process"
        process_dir.mkdir()
        (process_dir / "roster.md").write_text(
            "---\nprogress:\n  items:\n    - ticker: AFL\n    - ticker: BBB\n---\n",
            encoding="utf-8",
        )
        (process_dir / "planner.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: planner
                  outputs:
                    plan: { path: "{{run.dir}}/plan.txt", as: path }
                  steps:
                    - id: plan-queries
                      mode: code
                      outputs:
                        draft: { path: "{{run.dir}}/draft.txt", kind: file }
                      command: /bin/sh -c 'printf x >> "{{run.dir}}/plan-calls.txt"; printf draft > "{{run.dir}}/draft.txt"'
                    - id: publish
                      mode: code
                      needs: [plan-queries]
                      outputs:
                        plan: { path: "{{run.dir}}/plan.txt", kind: file }
                      command: /bin/sh -c 'printf plan > "{{run.dir}}/plan.txt"'
                ---
                Provider-free planner surrogate.
                """
            ),
            encoding="utf-8",
        )
        (process_dir / "ticker.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: ticker
                  deps:
                    planner: { path: ./planner.process.md, as: path }
                  outputs:
                    final: { path: "{{run.dir}}/final.txt", as: path }
                  steps:
                    - id: query-plan
                      mode: composite
                      uses: deps.planner
                      outputs:
                        plan: { path: "{{run.dir}}/query-plan/plan.txt", kind: file }
                    - id: fetch
                      mode: code
                      needs: [query-plan]
                      outputs:
                        final: { path: "{{run.dir}}/final.txt", kind: file }
                      command: /bin/sh -c 'printf fetched > "{{run.dir}}/final.txt"'
                ---
                Provider-free ticker surrogate.
                """
            ),
            encoding="utf-8",
        )
        (process_dir / "parent.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: parent
                  deps:
                    roster: { path: ./roster.md, as: path }
                    ticker: { path: ./ticker.process.md, as: path }
                  outputs:
                    final: { path: "{{run.dir}}/depth/AFL/final.txt", as: path }
                  steps:
                    - id: depth
                      mode: composite
                      uses: deps.ticker
                      for_each:
                        over: deps.roster
                        bind: ticker
                        bind_fields: [ticker]
                        key: "{{ticker}}"
                      outputs:
                        final: { path: "{{run.dir}}/depth/{{ticker}}/final.txt", kind: file }
                ---
                Provider-free mapped parent.
                """
            ),
            encoding="utf-8",
        )
        runs_dir = tmp_path / "runs"
        run_dir = runs_dir / "selected-planner"
        args = [
            "run-process",
            str(process_dir / "parent.process.md"),
            "--var",
            f"RUNS_DIR={runs_dir}",
            "--var",
            "RUN_ID=selected-planner",
        ]
        runner = CliRunner()
        selected = runner.invoke(
            app,
            [*args, "--only", "depth", "--only-scope-step", "depth/AFL/query-plan/plan-queries"],
        )
        assert selected.exit_code == 0, selected.output
        assert (run_dir / "depth/AFL/query-plan/plan.txt").read_text() == "plan"
        assert (run_dir / "depth/AFL/query-plan/plan-calls.txt").read_text() == "x"
        assert not (run_dir / "depth/AFL/final.txt").exists()
        assert not (run_dir / "depth/BBB").exists()
        root_status = read_yaml_file(run_dir / STATE_DIR / "process-status.yaml")
        assert root_status["selected_scope_step"] == "depth/AFL/query-plan/plan-queries"
        assert root_status["steps"]["depth"]["state"] == "skipped"
        item_dir = run_dir / STATE_DIR / "tasks/depth/AFL"

        def _item_status() -> StatusRecord:
            status = read_status_at(item_dir)
            assert status is not None
            return status

        assert _item_status().state == "deferred"
        assert not (item_dir / "result.yaml").exists()
        reconcile_stale_running(run_dir)
        assert _item_status().state == "deferred"
        outcomes = build_outcome_manifest(run_dir, "depth", ["AFL", "BBB"]).payload[
            "fan_in_outcomes"
        ]
        assert outcomes["succeeded"] == 0
        assert {item["key"]: item["state"] for item in outcomes["items"]} == {
            "AFL": "deferred",
            "BBB": "not_reached",
        }

        ordinary = runner.invoke(app, args)
        assert ordinary.exit_code == 0, ordinary.output
        assert (run_dir / "depth/AFL/final.txt").read_text() == "fetched"
        assert (run_dir / "depth/BBB/final.txt").read_text() == "fetched"
        assert (run_dir / "depth/AFL/query-plan/plan-calls.txt").read_text() == "x"
        assert _item_status().state == "completed"
        assert read_yaml_file(item_dir / "result.yaml")["validated"] is True
        root_status = read_yaml_file(run_dir / STATE_DIR / "process-status.yaml")
        assert "selected_scope_step" not in root_status

        # A scoped retry over a previously complete item must not reuse its old
        # whole-item result as proof that the new attempt accepted every output.
        prior_result = read_yaml_file(item_dir / "result.yaml")
        rescoped = runner.invoke(
            app,
            [*args, "--only", "depth", "--only-scope-step", "depth/AFL/query-plan/plan-queries"],
        )
        assert rescoped.exit_code == 0, rescoped.output
        assert _item_status().state == "deferred"
        assert read_yaml_file(item_dir / "result.yaml") == prior_result
        assert _item_status().attempt_id != prior_result["attempt_id"]
        (item_dir / "status.yaml").unlink()
        reconcile_stale_running(run_dir)
        assert _item_status().state == "deferred"
        outcomes = build_outcome_manifest(run_dir, "depth", ["AFL", "BBB"]).payload[
            "fan_in_outcomes"
        ]
        assert outcomes["succeeded"] == 1
        assert {item["key"]: item["state"] for item in outcomes["items"]} == {
            "AFL": "deferred",
            "BBB": "completed",
        }
        second_ordinary = runner.invoke(app, args)
        assert second_ordinary.exit_code == 0, second_ordinary.output
        assert _item_status().state == "completed"
        assert read_yaml_file(item_dir / "result.yaml")["attempt_id"] != prior_result["attempt_id"]

        # Selection relaxes only ancestor contracts. The selected leaf still
        # has to publish its own declared output.
        planner_path = process_dir / "planner.process.md"
        planner_path.write_text(
            planner_path.read_text(encoding="utf-8").replace(
                'printf draft > "{{run.dir}}/draft.txt"', "true"
            ),
            encoding="utf-8",
        )
        missing_draft = runner.invoke(
            app,
            [
                "run-process",
                str(process_dir / "parent.process.md"),
                "--var",
                f"RUNS_DIR={runs_dir}",
                "--var",
                "RUN_ID=selected-missing-draft",
                "--only",
                "depth",
                "--only-scope-step",
                "depth/AFL/query-plan/plan-queries",
            ],
        )
        assert missing_draft.exit_code != 0
        assert "draft.txt" in missing_draft.output

    def test_selected_nested_fetch_preserves_planner_and_pending_sibling(
        self, tmp_path: Path
    ) -> None:
        process_dir = tmp_path / "process"
        process_dir.mkdir()
        (process_dir / "roster.md").write_text(
            "---\nprogress:\n  items:\n    - ticker: AFL\n    - ticker: BBB\n---\n",
            encoding="utf-8",
        )
        (process_dir / "postprocess.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: synthetic-postprocess
                  outputs:
                    done: { path: "{{run.dir}}/done.txt", as: path }
                  steps:
                    - id: write-done
                      mode: code
                      outputs:
                        done: { path: "{{run.dir}}/done.txt", kind: file }
                      command: /bin/sh -c 'printf done > "{{run.dir}}/done.txt"'
                ---
                Nested deterministic descendant.
                """
            ),
            encoding="utf-8",
        )
        (process_dir / "fetch.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: synthetic-fetch
                  inputs:
                    ticker: { param: TICKER, as: string }
                    prior_report_file: { param: PRIOR_REPORT_FILE, as: string, required: false, default: none }
                  deps:
                    postprocess: { path: ./postprocess.process.md, as: path }
                  outputs:
                    report: { path: "{{run.dir}}/report.txt", as: path }
                  steps:
                    - id: build-plan
                      mode: code
                      outputs:
                        plan: { path: "{{run.dir}}/plan.txt", kind: file }
                      command: /bin/sh -c 'printf plan > "{{run.dir}}/plan.txt"'
                    - id: collect
                      mode: code
                      needs: [build-plan]
                      outputs:
                        report: { path: "{{run.dir}}/report.txt", kind: file }
                      command: /bin/sh -c 'printf x >> "{{run.dir}}/calls.txt"; printf report > "{{run.dir}}/report.txt"; printf "%s" "{{PRIOR_REPORT_FILE}}" > "{{run.dir}}/prior-used.txt"'
                    - id: postprocess
                      mode: composite
                      uses: deps.postprocess
                      needs: [collect]
                      outputs:
                        done: { path: "{{run.dir}}/postprocess/done.txt", kind: file }
                ---
                Provider-free fetch surrogate.
                """
            ),
            encoding="utf-8",
        )
        (process_dir / "ticker.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: synthetic-ticker
                  inputs:
                    ticker: { param: TICKER, as: string }
                  deps:
                    fetch: { path: ./fetch.process.md, as: path }
                  outputs:
                    final: { path: "{{run.dir}}/final.txt", as: path }
                  steps:
                    - id: paid-plan-surrogate
                      mode: code
                      outputs:
                        query: { path: "{{run.dir}}/query.txt", kind: file }
                      command: /bin/sh -c 'printf x >> "{{run.dir}}/plan-calls.txt"; printf query > "{{run.dir}}/query.txt"'
                    - id: fetch
                      mode: composite
                      uses: deps.fetch
                      needs: [paid-plan-surrogate]
                      with:
                        TICKER: "{{TICKER}}"
                      outputs:
                        report: { path: "{{run.dir}}/fetch/report.txt", kind: file }
                    - id: interpret
                      mode: code
                      needs: [fetch]
                      outputs:
                        measurement: { path: "{{run.dir}}/measurement.txt", kind: file }
                      command: /bin/sh -c 'printf x >> "{{run.dir}}/interpret-calls.txt"; printf measurement > "{{run.dir}}/measurement.txt"'
                    - id: seal
                      mode: code
                      needs: [interpret]
                      outputs:
                        final: { path: "{{run.dir}}/final.txt", kind: file }
                      command: /bin/sh -c 'printf final > "{{run.dir}}/final.txt"'
                ---
                Provider-free ticker surrogate.
                """
            ),
            encoding="utf-8",
        )
        (process_dir / "parent.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: synthetic-parent
                  deps:
                    roster: { path: ./roster.md, as: path }
                    ticker: { path: ./ticker.process.md, as: path }
                  steps:
                    - id: depth
                      mode: composite
                      uses: deps.ticker
                      for_each:
                        over: deps.roster
                        bind: ticker
                        bind_fields: [ticker]
                        key: "{{ticker}}"
                      with:
                        TICKER: "{{ticker}}"
                      outputs:
                        final: { path: "{{run.dir}}/depth/{{ticker}}/final.txt", kind: file }
                    - id: review
                      mode: code
                      outputs:
                        note: { path: "{{run.dir}}/review.txt", kind: file }
                      command: /bin/sh -c 'printf reviewed > "{{run.dir}}/review.txt"'
                ---
                Provider-free mapped parent.
                """
            ),
            encoding="utf-8",
        )
        runs_dir = tmp_path / "runs"
        args = [
            "run-process",
            str(process_dir / "parent.process.md"),
            "--var",
            f"RUNS_DIR={runs_dir}",
            "--var",
            "RUN_ID=synthetic-run",
            "--only",
            "depth",
        ]
        runner = CliRunner()
        preview = runner.invoke(app, [*args, "--only-scope-step", "depth/AFL/fetch", "--dry-run"])
        assert preview.exit_code != 0
        assert preview.exception is not None
        assert "root-only dry-run cannot preview the selected nested plan" in str(preview.exception)
        assert not runs_dir.exists()
        first = runner.invoke(app, [*args, "--only-scope-step", "depth/AFL/paid-plan-surrogate"])
        assert first.exit_code == 0, first.output
        run_dir = runs_dir / "synthetic-run"
        afl = run_dir / "depth" / "AFL"
        bbb = run_dir / "depth" / "BBB"
        assert not bbb.exists()
        root_status = read_yaml_file(run_dir / STATE_DIR / "process-status.yaml")
        assert root_status["steps"]["depth"]["state"] == "skipped"
        assert "only selected nested scope" in root_status["steps"]["depth"]["note"]
        assert (afl / "plan-calls.txt").read_text() == "x"
        assert (afl / "fetch" / "calls.txt").read_text() == "x"
        assert (afl / "interpret-calls.txt").read_text() == "x"

        prior_report = afl / "fetch" / "report.txt"
        selected = runner.invoke(
            app,
            [
                *args,
                "--var",
                f"PRIOR_REPORT_FILE={prior_report}",
                "--only-scope-step",
                "depth/AFL/fetch",
            ],
        )
        assert selected.exit_code == 0, selected.output
        assert not bbb.exists()
        assert (afl / "plan-calls.txt").read_text() == "x"
        assert (afl / "fetch" / "calls.txt").read_text() == "xx"
        assert (afl / "fetch" / "postprocess" / "done.txt").read_text() == "done"
        assert (afl / "fetch" / "prior-used.txt").read_text() == str(prior_report)
        assert (afl / "interpret-calls.txt").read_text() == "xx"
        fetch_plan = read_run_plan(afl / "fetch")
        assert fetch_plan is not None
        assert fetch_plan.run_id == "synthetic-parent/synthetic-run/depth/AFL/fetch"

        # A later partial invocation cannot turn a scoped result into a
        # whole-run completion while the other mapped item remains untouched.
        review_only = runner.invoke(app, [*args[:-2], "--only", "review"])
        assert review_only.exit_code == 0, review_only.output
        root_status = read_yaml_file(run_dir / STATE_DIR / "process-status.yaml")
        assert root_status["selected_scope_step"] == "depth/AFL/fetch"
        assert scan_run_status(run_dir).selected_scope_step == "depth/AFL/fetch"

        ordinary = runner.invoke(app, args[:-2])
        assert ordinary.exit_code == 0, ordinary.output
        assert (bbb / "final.txt").read_text() == "final"
        assert (afl / "plan-calls.txt").read_text() == "x"
        assert (afl / "fetch" / "calls.txt").read_text() == "xx"
        root_status = read_yaml_file(run_dir / STATE_DIR / "process-status.yaml")
        assert root_status["steps"]["depth"]["state"] == "completed"
        assert "selected_scope_step" not in root_status

    def test_composite_loads_child_spec(self, tmp_path: Path) -> None:
        """Composite step resolves uses path and loads child spec."""

        # Create child process.md
        child_dir = tmp_path / "child"
        child_dir.mkdir()
        child_spec_content = textwrap.dedent("""\
            ---
            type: process
            process:
              name: child-test
              steps:
                - id: noop
                  mode: code
                  command: "true"
            ---
            Child process for testing.
        """)
        (child_dir / "test.process.md").write_text(child_spec_content)

        # Create a step_def that uses the child dep.
        step_def = ProcessStep(id="preflight", mode="composite", uses="deps.child_process")
        target = ResolvedStep(
            step_id="preflight",
            mode="composite",
            uses_path=str(child_dir / "test.process.md"),
        )

        with _test_execution_context() as execution_context:
            result = asyncio.run(
                _execute_composite_step(
                    step_def=step_def,
                    target=target,
                    variables={"RUN_ID": "test-run"},
                    process_dir=tmp_path,
                    run_dir=tmp_path / "run",
                    run_id="test/run",
                    scope_path=(),
                    execution_context=execution_context,
                    scope_execution_profile=None,
                    out=FakeOut(),
                )
            )
        assert result is True

        # Child run dir should be scoped under parent
        assert (tmp_path / "run" / "preflight").exists()
        snapshot = read_run_plan(tmp_path / "run" / "preflight")
        assert snapshot is not None
        assert snapshot.run_id == "test/run/preflight"
        assert snapshot.scope_path == ["preflight"]
        assert [step.step_id for step in snapshot.steps] == ["noop"]
        assert snapshot.steps[0].task_shape == "scalar"

    def test_force_reexecutes_a_real_composite_child(self, tmp_path: Path) -> None:
        process_dir = tmp_path / "process"
        process_dir.mkdir()
        (process_dir / "child.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: force-child
                  outputs:
                    count: { path: "{{run.dir}}/count.txt", as: path }
                  steps:
                    - id: increment
                      mode: code
                      outputs:
                        count: { path: "{{run.dir}}/count.txt", kind: file }
                      command: >-
                        /bin/sh -c 'value=0; test ! -f "{{run.dir}}/count.txt" || value=$(cat "{{run.dir}}/count.txt");
                        printf "%s\\n" "$((value + 1))" > "{{run.dir}}/count.txt"'
                ---
                Deterministic child used to prove force propagation.
                """
            ),
            encoding="utf-8",
        )
        parent_path = process_dir / "parent.process.md"
        parent_path.write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: force-parent
                  deps:
                    child: { path: ./child.process.md, as: path }
                  steps:
                    - id: child
                      mode: composite
                      uses: deps.child
                ---
                Parent used to prove force reaches a real child evaluator.
                """
            ),
            encoding="utf-8",
        )
        runs_dir = tmp_path / "runs"
        args = [
            "run-process",
            str(parent_path),
            "--var",
            f"RUNS_DIR={runs_dir}",
            "--var",
            "RUN_ID=force-composite",
        ]
        runner = CliRunner()
        count_path = runs_dir / "force-composite" / "child" / "count.txt"

        first = runner.invoke(app, args)
        assert first.exit_code == 0, first.output
        assert count_path.read_text(encoding="utf-8") == "1\n"
        projection = scan_task_output_projection(runs_dir / "force-composite")
        assert [task.key.model_dump() for task in projection.tasks] == [
            {
                "step_id": "increment",
                "item_key": None,
                "scope_path": ["child"],
            }
        ]
        assert projection.coverage_gaps == []

        resume = runner.invoke(app, args)
        assert resume.exit_code == 0, resume.output
        assert count_path.read_text(encoding="utf-8") == "1\n"

        forced = runner.invoke(app, [*args, "--force"])
        assert forced.exit_code == 0, forced.output
        assert count_path.read_text(encoding="utf-8") == "2\n"

    def test_composite_plans_its_child_with_the_scope_profile_override(
        self, tmp_path: Path
    ) -> None:
        """A composite child is planned with the profile override of the scope that runs it."""

        child_dir = tmp_path / "child"
        child_dir.mkdir()
        child_spec_content = textwrap.dedent("""\
            ---
            process:
              name: child-test
              defaults:
                default_adapter: claude-code-cli
                adapters:
                  claude-code-cli:
                    type: claude-code-cli
                    config:
                      permission_mode: bypassPermissions
                      output_format: stream-json
                      verbose: true
                      no_session_persistence: true
                  codex-cli:
                    type: codex-cli
                    config:
                      permission_mode: bypassPermissions
                      model: gpt-5.5
                      effort: high
              steps:
                - id: child-agent
                  mode: agent
                  prompt_prefix: "do the thing"
                  output_root: child-agent
                  adapter:
                    config:
                      permission_mode: bypassPermissions
                      tools: [Read, Write]
                  outputs:
                    child_output:
                      path: out.md
                      kind: file
            ---
            Child process for testing.
        """)
        (child_dir / "test.process.md").write_text(child_spec_content)

        step_def = ProcessStep(id="preflight", mode="composite", uses="deps.child_process")
        target = ResolvedStep(
            step_id="preflight",
            mode="composite",
            uses_path=str(child_dir / "test.process.md"),
        )

        captured: dict[str, Plan] = {}

        async def fake_orchestrate(**kwargs: object) -> None:
            captured["plan"] = cast(Plan, kwargs["plan"])

        with (
            _test_execution_context() as execution_context,
            patch("metaproc.commands.run_process._orchestrate", fake_orchestrate),
        ):
            result = asyncio.run(
                _execute_composite_step(
                    step_def=step_def,
                    target=target,
                    variables={"RUN_ID": "test-run"},
                    process_dir=tmp_path,
                    run_dir=tmp_path / "run",
                    run_id="test/run",
                    scope_path=(),
                    execution_context=execution_context,
                    scope_execution_profile="codex-cli",
                    out=FakeOut(),
                )
            )

        assert result is True
        assert captured["plan"].steps[0].adapter.type == "codex-cli"
        assert "output_format" not in captured["plan"].steps[0].adapter.config

    def test_composite_propagates_profile_files_to_child_plan(self, tmp_path: Path) -> None:
        """Composite child plans must resolve execution profiles from CLI profile files."""

        profile_file = tmp_path / "profiles.yaml"
        profile_file.write_text(
            textwrap.dedent("""\
                profiles:
                  local-codex:
                    schema: metaproc:ExecutionProfile/0.1
                    adapter: codex-cli
                    provider: openai
                    model: gpt-5.5
                    resources:
                      max_concurrency_hint: 4
                      host_max_concurrency: 4
                    config:
                      model: gpt-5.5
                      effort: high
            """),
            encoding="utf-8",
        )

        child_dir = tmp_path / "child"
        child_dir.mkdir()
        child_spec_content = textwrap.dedent("""\
            ---
            process:
              name: child-test
              defaults:
                adapters:
                  codex-cli:
                    type: codex-cli
                    config:
                      permission_mode: bypassPermissions
              steps:
                - id: child-agent
                  mode: agent
                  prompt_prefix: "do the thing"
                  output_root: child-agent
                  outputs:
                    child_output:
                      path: out.md
                      kind: file
            ---
            Child process for testing.
        """)
        (child_dir / "test.process.md").write_text(child_spec_content, encoding="utf-8")

        step_def = ProcessStep(id="preflight", mode="composite", uses="deps.child_process")
        target = ResolvedStep(
            step_id="preflight",
            mode="composite",
            uses_path=str(child_dir / "test.process.md"),
        )

        captured: dict[str, Plan] = {}

        async def fake_orchestrate(**kwargs: object) -> None:
            captured["plan"] = cast(Plan, kwargs["plan"])

        with (
            _test_execution_context(profile_files=[profile_file]) as execution_context,
            patch("metaproc.commands.run_process._orchestrate", fake_orchestrate),
        ):
            result = asyncio.run(
                _execute_composite_step(
                    step_def=step_def,
                    target=target,
                    variables={"RUN_ID": "test-run"},
                    process_dir=tmp_path,
                    run_dir=tmp_path / "run",
                    run_id="test/run",
                    scope_path=(),
                    execution_context=execution_context,
                    scope_execution_profile="local-codex",
                    out=FakeOut(),
                )
            )

        assert result is True
        assert captured["plan"].execution_profile == "local-codex"
        assert captured["plan"].steps[0].adapter.type == "codex-cli"
        assert captured["plan"].steps[0].adapter.config["model"] == "gpt-5.5"

    def test_composite_opens_child_process_event_log(self, tmp_path: Path) -> None:

        child_dir = tmp_path / "child"
        child_dir.mkdir()
        child_spec_content = textwrap.dedent("""\
            ---
            process:
              name: child-test
              steps:
                - id: noop
                  mode: code
                  command: "true"
            ---
            Child process for testing.
        """)
        (child_dir / "test.process.md").write_text(child_spec_content)
        step_def = ProcessStep(id="preflight", mode="composite", uses="deps.child_process")
        target = ResolvedStep(
            step_id="preflight",
            mode="composite",
            uses_path=str(child_dir / "test.process.md"),
        )

        async def fake_orchestrate(**kwargs: object) -> None:
            events = cast(ProcessEventLogger, kwargs["events"])
            events.process_start("child-test", "test/run/preflight", "local", 1)

        with (
            _test_execution_context() as execution_context,
            patch("metaproc.commands.run_process._orchestrate", fake_orchestrate),
        ):
            result = asyncio.run(
                _execute_composite_step(
                    step_def=step_def,
                    target=target,
                    variables={"RUN_ID": "test-run"},
                    process_dir=tmp_path,
                    run_dir=tmp_path / "run",
                    run_id="test/run",
                    scope_path=(),
                    execution_context=execution_context,
                    scope_execution_profile=None,
                    out=FakeOut(),
                )
            )

        assert result is True
        event_log = tmp_path / "run" / "preflight" / LOGS_DIR / "process-events.jsonl"
        assert "process_start" in event_log.read_text(encoding="utf-8")

    def test_composite_missing_uses_raises(self, tmp_path: Path) -> None:
        """Composite step without uses field raises CLIError."""

        step_def = ProcessStep(id="bad", mode="composite", uses="deps.child_process")
        target = ResolvedStep(step_id="bad", mode="composite")

        with (
            _test_execution_context() as execution_context,
            pytest.raises(CLIError, match="requires a resolved child process"),
        ):
            asyncio.run(
                _execute_composite_step(
                    step_def=step_def,
                    target=target,
                    variables={},
                    process_dir=tmp_path,
                    run_dir=tmp_path / "run",
                    run_id="test/run",
                    scope_path=(),
                    execution_context=execution_context,
                    scope_execution_profile=None,
                    out=FakeOut(),
                )
            )

    def test_composite_validates_declared_child_process_outputs(self, tmp_path: Path) -> None:
        """A composite succeeds only after its child's declared output ports validate."""

        child_spec_path = tmp_path / "child.process.md"
        child_spec_path.write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: child
                  outputs:
                    report:
                      path: "{{run.dir}}/missing.md"
                      as: path
                  steps:
                    - id: noop
                      mode: code
                      command: "true"
                ---
                Child process with an intentionally missing declared output.
                """
            ),
            encoding="utf-8",
        )
        step_def = ProcessStep(id="child", mode="composite", uses="deps.child")
        target = ResolvedStep(
            step_id="child",
            mode="composite",
            uses_path=str(child_spec_path),
        )
        out = FakeOut()

        with _test_execution_context() as execution_context:
            failure = pytest.raises(
                CLIError,
                asyncio.run,
                _execute_composite_step(
                    step_def=step_def,
                    target=target,
                    variables={"RUNS_DIR": str(tmp_path), "RUN_ID": "run"},
                    process_dir=tmp_path,
                    run_dir=tmp_path / "run",
                    run_id="run",
                    scope_path=(),
                    execution_context=execution_context,
                    scope_execution_profile=None,
                    out=out,
                ),
            )

        assert "child process output validation failed" in str(failure.value)
        assert failure.value.output_failures

    def test_mapped_composite_isolates_failure_and_resumes_only_failed_item(
        self,
        tmp_path: Path,
    ) -> None:
        """One parent run maps child scopes; resume retains successful siblings."""

        process_dir = tmp_path / "process"
        process_dir.mkdir()
        fail_marker = tmp_path / "fail-brvo"
        fail_marker.touch()
        (process_dir / "child.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: ticker-child
                  inputs:
                    ticker: { param: TICKER, as: string }
                    should_fail: { param: SHOULD_FAIL, as: string }
                    fail_marker: { param: FAIL_MARKER, as: path }
                  outputs:
                    report:
                      path: "{{run.dir}}/report.txt"
                      as: path
                    internal-index:
                      path: "{{run.dir}}/internal-index.txt"
                      as: path
                  steps:
                    - id: write-report
                      mode: code
                      outputs:
                        report:
                          path: "{{run.dir}}/report.txt"
                          kind: file
                        internal-index:
                          path: "{{run.dir}}/internal-index.txt"
                          kind: file
                      command: >-
                        /bin/sh -c 'if [ "{{SHOULD_FAIL}}" = "true" ] && [ -f "{{FAIL_MARKER}}" ]; then exit 7; fi;
                        mkdir -p "{{run.dir}}";
                        printf "%s\\n" "{{TICKER}}" > "{{run.dir}}/report.txt";
                        printf "indexed %s\\n" "{{TICKER}}" > "{{run.dir}}/internal-index.txt"'
                ---
                One deterministic child scope per item.
                """
            ),
            encoding="utf-8",
        )
        (process_dir / "parent.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: mapped-composite-smoke
                  inputs:
                    fail_marker: { param: FAIL_MARKER, as: path }
                  deps:
                    roster:
                      path: "{{run.dir}}/roster.md"
                      as: path
                      produced_by: write-roster.roster
                    child:
                      path: ./child.process.md
                      as: path
                  steps:
                    - id: write-roster
                      mode: code
                      outputs:
                        roster:
                          path: "{{run.dir}}/roster.md"
                          kind: file
                          format: frontmatter-md
                      command: >-
                        /bin/sh -c 'mkdir -p "{{run.dir}}";
                        printf "%s\\n" "---" "progress:" "  schema: metaproc:ProgressSpec/0.1" "  process: mapped-composite-smoke" "  items:" "    - ticker: alfa" "      should_fail: false" "    - ticker: brvo" "      should_fail: true" "    - ticker: chrl" "      should_fail: false" "---" "Three synthetic items." > "{{run.dir}}/roster.md"'
                    - id: ticker-flow
                      mode: composite
                      uses: deps.child
                      needs: [write-roster]
                      for_each:
                        over: deps.roster
                        bind: ticker
                        bind_fields: [ticker, should_fail]
                        key: "{{ticker}}"
                        max_concurrency: 3
                      with:
                        TICKER: "{{ticker}}"
                        SHOULD_FAIL: "{{should_fail}}"
                        FAIL_MARKER: "{{FAIL_MARKER}}"
                      outputs:
                        report:
                          path: "{{run.dir}}/ticker-flow/{{ticker}}/report.txt"
                          kind: file
                ---
                Minimal mapped-composite parent.
                """
            ),
            encoding="utf-8",
        )

        runs_dir = tmp_path / "runs"
        args = [
            "run-process",
            str(process_dir / "parent.process.md"),
            "--var",
            f"RUNS_DIR={runs_dir}",
            "--var",
            "RUN_ID=mapped-composite-m0",
            "--var",
            f"FAIL_MARKER={fail_marker}",
            "--max-concurrency",
            "2",
        ]
        runner = CliRunner()

        first = runner.invoke(app, args)
        assert first.exit_code != 0
        run_dir = runs_dir / "mapped-composite-m0"
        state_root = run_dir / STATE_DIR / "tasks" / "ticker-flow"
        alfa_status = read_status_at(state_root / "alfa")
        brvo_status = read_status_at(state_root / "brvo")
        chrl_status = read_status_at(state_root / "chrl")
        assert alfa_status is not None and alfa_status.state == "completed"
        assert brvo_status is not None and brvo_status.state == "failed"
        assert chrl_status is not None and chrl_status.state == "completed"
        assert brvo_status.error
        expected_error = f"1 of 3 items failed (1 x {brvo_status.error})"
        process_status = read_yaml_file(run_dir / STATE_DIR / "process-status.yaml")
        assert process_status["steps"]["ticker-flow"]["error"] == expected_error
        assert scan_run_status(run_dir).process_error == f"ticker-flow: {expected_error}"
        assert expected_error in first.output
        assert (run_dir / "ticker-flow" / "alfa" / STATE_DIR / "process-status.yaml").exists()
        assert (run_dir / "ticker-flow" / "brvo" / STATE_DIR / "process-status.yaml").exists()
        assert (run_dir / "ticker-flow" / "chrl" / STATE_DIR / "process-status.yaml").exists()
        root_snapshot = read_run_plan(run_dir)
        assert root_snapshot is not None
        assert root_snapshot.run_id == "mapped-composite-smoke/mapped-composite-m0"
        assert root_snapshot.scope_path == []
        mapped_snapshot = next(
            step for step in root_snapshot.steps if step.step_id == "ticker-flow"
        )
        assert mapped_snapshot.item_keys == ["alfa", "brvo", "chrl"]
        for item_key in ("alfa", "brvo", "chrl"):
            child_snapshot = read_run_plan(run_dir / "ticker-flow" / item_key)
            assert child_snapshot is not None
            assert child_snapshot.run_id == (
                f"mapped-composite-smoke/mapped-composite-m0/ticker-flow/{item_key}"
            )
            assert child_snapshot.scope_path == ["ticker-flow", item_key]
            assert [step.step_id for step in child_snapshot.steps] == ["write-report"]
        assert not list((run_dir / "ticker-flow").rglob(ORCHESTRATOR_LEASE_FILE))
        process_events_path = run_dir / LOGS_DIR / "process-events.jsonl"
        first_events = [
            json.loads(line)
            for line in process_events_path.read_text(encoding="utf-8").splitlines()
        ]
        assert sorted(
            event["item_key"] for event in first_events if event["event"] == "item_start"
        ) == ["alfa", "brvo", "chrl"]
        assert sorted(
            event["item_key"] for event in first_events if event["event"] == "item_complete"
        ) == ["alfa", "chrl"]
        assert [event["item_key"] for event in first_events if event["event"] == "item_fail"] == [
            "brvo"
        ]
        assert (
            next(event for event in first_events if event["event"] == "step_fail")["error"]
            == expected_error
        )

        # A targeted retry of one completed child must neither enter the failed
        # sibling nor spend work on another completed sibling.
        selected = runner.invoke(
            app,
            [
                *args,
                "--only",
                "ticker-flow",
                "--only-scope-step",
                "ticker-flow/alfa/write-report",
            ],
        )
        assert selected.exit_code == 0, selected.output
        assert len(read_attempt_history_at(state_root / "alfa")) == 2
        assert len(read_attempt_history_at(state_root / "brvo")) == 1
        assert len(read_attempt_history_at(state_root / "chrl")) == 1

        fail_marker.unlink()
        second = runner.invoke(app, args)
        assert second.exit_code == 0, second.output
        bundle = load_plan_bundle_from_run(run_dir)
        assert bundle is not None
        projection = scan_task_output_projection(run_dir, bundle)
        assert projection.tasks
        assert projection.coverage_gaps == []
        assert all(task.step_binding != "mismatch" for task in projection.tasks)
        assert not [
            output
            for task in projection.tasks
            for output in task.unaccepted_outputs
            if output.reason == "step-mismatch"
        ]
        # The scoped attempt did not validate the whole mapped item. Ordinary
        # resume evaluates that item once more without rerunning its child leaf.
        assert [record.disposition for record in read_attempt_history_at(state_root / "alfa")] == [
            AttemptDisposition.succeeded,
            AttemptDisposition.succeeded,
            AttemptDisposition.succeeded,
        ]
        assert [record.disposition for record in read_attempt_history_at(state_root / "brvo")] == [
            AttemptDisposition.permanent,
            AttemptDisposition.succeeded,
        ]
        assert [record.disposition for record in read_attempt_history_at(state_root / "chrl")] == [
            AttemptDisposition.succeeded
        ]
        assert {
            child_dir.name: (child_dir / "report.txt").read_text(encoding="utf-8").strip()
            for child_dir in (run_dir / "ticker-flow").iterdir()
            if child_dir.is_dir()
        } == {"alfa": "alfa", "brvo": "brvo", "chrl": "chrl"}
        all_events = [
            json.loads(line)
            for line in process_events_path.read_text(encoding="utf-8").splitlines()
        ]
        assert [event["item_key"] for event in all_events if event["event"] == "item_start"].count(
            "brvo"
        ) == 2
        assert [
            event["item_key"] for event in all_events if event["event"] == "item_complete"
        ].count("brvo") == 1

        # The parent deliberately publishes only report.txt. Resume must still
        # revalidate every declared child-process output before reusing the parent
        # item, so deleting an internal child output reruns only that scope.
        (run_dir / "ticker-flow" / "alfa" / "internal-index.txt").unlink()
        third = runner.invoke(app, args)
        assert third.exit_code == 0, third.output
        assert (run_dir / "ticker-flow" / "alfa" / "internal-index.txt").exists()
        assert [record.disposition for record in read_attempt_history_at(state_root / "alfa")] == [
            AttemptDisposition.succeeded,
            AttemptDisposition.succeeded,
            AttemptDisposition.succeeded,
            AttemptDisposition.succeeded,
        ]
        assert [record.disposition for record in read_attempt_history_at(state_root / "brvo")] == [
            AttemptDisposition.permanent,
            AttemptDisposition.succeeded,
        ]
        assert [record.disposition for record in read_attempt_history_at(state_root / "chrl")] == [
            AttemptDisposition.succeeded
        ]

    def test_mapped_scalar_agents_share_one_real_run_pool(self, tmp_path: Path) -> None:
        process_dir = tmp_path / "process"
        process_dir.mkdir()
        (process_dir / "roster.md").write_text(
            "---\nprogress:\n  items:\n    - ticker: alfa\n    - ticker: brvo\n---\n",
            encoding="utf-8",
        )
        (process_dir / "child.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: agent-child
                  inputs:
                    ticker: { param: TICKER, as: string }
                  outputs:
                    analysis: { path: "{{run.dir}}/analysis.txt", as: path }
                  steps:
                    - id: analyze
                      mode: agent
                      prompt_prefix: "Analyze {{TICKER}}."
                      outputs:
                        analysis: { path: "{{run.dir}}/analysis.txt", kind: file }
                ---
                One scalar agent leaf.
                """
            ),
            encoding="utf-8",
        )
        (process_dir / "parent.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: mapped-agent-pool-smoke
                  deps:
                    roster: { path: ./roster.md, as: path }
                    child: { path: ./child.process.md, as: path }
                  steps:
                    - id: ticker-flow
                      mode: composite
                      uses: deps.child
                      for_each:
                        over: deps.roster
                        bind: ticker
                        bind_fields: [ticker]
                        key: "{{ticker}}"
                      with:
                        TICKER: "{{ticker}}"
                      outputs:
                        analysis:
                          path: "{{run.dir}}/ticker-flow/{{ticker}}/analysis.txt"
                          kind: file
                ---
                Two mapped scalar leaves.
                """
            ),
            encoding="utf-8",
        )
        adapter = MagicMock()
        adapter.preflight.return_value = None

        def build_command(
            _prompt_file: Path,
            _config: dict[str, object],
            variables: dict[str, str],
        ) -> list[str]:
            output_path = Path(variables["run.dir"]) / "analysis.txt"
            command = (
                f"sleep 0.05; mkdir -p {shlex.quote(str(output_path.parent))}; "
                f"printf done > {shlex.quote(str(output_path))}"
            )
            return ["/bin/sh", "-c", command]

        adapter.build_command.side_effect = build_command
        adapter.prepare_env.side_effect = lambda env, _config: env
        adapter.working_directory.return_value = None
        real_run_pool = RunPool

        def fast_run_pool(
            pool_config: RunPoolConfig | None = None,
            backend: LaunchBackend | None = None,
        ) -> RunPool:
            assert pool_config is not None
            return real_run_pool(
                pool_config.model_copy(update={"monitor_interval_s": 0.01}),
                backend=backend,
            )

        runs_dir = tmp_path / "runs"
        direct_launch = AsyncMock(side_effect=AssertionError("direct scalar launch used"))
        with (
            patch("metaproc.commands.run_process.get_adapter", return_value=adapter),
            patch("metaproc.commands.run_process.RunPool", side_effect=fast_run_pool),
            patch(
                "metaproc.commands.run_process._run_agent_subprocess",
                direct_launch,
            ),
        ):
            result = CliRunner().invoke(
                app,
                [
                    "run-process",
                    str(process_dir / "parent.process.md"),
                    "--var",
                    f"RUNS_DIR={runs_dir}",
                    "--var",
                    "RUN_ID=mapped-composite-pool-m0",
                    "--max-concurrency",
                    "1",
                ],
            )

        assert result.exit_code == 0, result.output
        assert direct_launch.await_count == 0
        run_dir = runs_dir / "mapped-composite-pool-m0"
        status = read_yaml_file(run_dir / STATE_DIR / "runpool-status.yaml")
        assert status["max_concurrency"] == 1
        assert status["completed_count"] == 2
        assert status["failed_count"] == 0
        assert status["lanes"][0]["completed_count"] == 2
        pool_events = [
            json.loads(line)
            for line in (run_dir / LOGS_DIR / "runpool" / "events.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert sum(event["event"] == "pool_start" for event in pool_events) == 1
        assert sum(event["event"] == "process_start" for event in pool_events) == 2
        assert sum(event["event"] == "process_exit" for event in pool_events) == 2
        assert [
            event["event"]
            for event in pool_events
            if event["event"] in {"process_start", "process_exit"}
        ] == ["process_start", "process_exit", "process_start", "process_exit"]


class TestCodeStepLogs:
    def test_command_stdout_lands_under_task_logs(self, tmp_path: Path) -> None:
        command = "/bin/sh -c 'printf hello; sleep 0.2'"
        step_def = ProcessStep(id="echo-output", mode="code", command=command)
        target = ResolvedStep(step_id="echo-output", mode="code", command=command)
        run_dir = tmp_path / "run"

        result = asyncio.run(
            _execute_code_step(
                spec=ProcessSpec(name="test"),
                step_def=step_def,
                target=target,
                variables={},
                process_dir=tmp_path,
                run_dir=run_dir,
                run_id="run-1",
                out=FakeOut(),
            )
        )

        assert result is True
        task_logs = sorted((run_dir / LOGS_DIR / "tasks" / "echo-output").glob("process_*.log"))
        assert len(task_logs) == 1
        assert task_logs[0].read_text(encoding="utf-8") == "hello"
        assert not list((run_dir / LOGS_DIR).glob("echo-output_*.log"))

        events = read_events(run_dir / LOGS_DIR / "resource-events.jsonl")
        samples = [event for event in events if isinstance(event, SampleEvent)]
        assert samples
        assert {event.hierarchy.step_node_id for event in samples} == {"echo-output"}
        assert all(event.metrics.rss_bytes_max is not None for event in samples)


# ── CLI integration via typer.testing ────────────────────────────


class TestCLIDryRun:
    """Test --dry-run via the CLI runner."""

    @pytest.mark.parametrize(
        ("extra_args", "env_value"),
        [
            (["--max-concurrency", "0"], None),
            ([], "0"),
        ],
    )
    def test_invalid_leaf_ceiling_fails_before_process_resolution(
        self,
        monkeypatch: pytest.MonkeyPatch,
        extra_args: list[str],
        env_value: str | None,
    ) -> None:
        monkeypatch.delenv("METAPROC_DEFAULT_MAX_CONCURRENCY", raising=False)
        if env_value is not None:
            monkeypatch.setenv("METAPROC_DEFAULT_MAX_CONCURRENCY", env_value)
        resolver = MagicMock()

        with patch(
            "metaproc.commands.run_process.resolve_process_path",
            resolver,
        ):
            result = CliRunner().invoke(
                app,
                ["run-process", "missing.process.md", "--dry-run", *extra_args],
            )

        assert result.exit_code != 0
        assert result.exception is not None
        assert "max_concurrency must be at least 1" in str(result.exception)
        resolver.assert_not_called()

    def test_dry_run_synthetic_process(self) -> None:
        """Dry-run on the checked-in synthetic process spec."""

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                _SYNTHETIC_PROCESS,
                "--var",
                "RUNS_DIR=/tmp/metaproc-test-runs",
                "--var",
                "RUN_ID=test-dry",
                "--dry-run",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Level 0" in result.output
        assert "s1" in result.output
        assert "s3" in result.output

    def test_dry_run_with_skip(self) -> None:

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                _SYNTHETIC_PROCESS,
                "--var",
                "RUNS_DIR=/tmp/metaproc-test-runs",
                "--var",
                "RUN_ID=test-dry",
                "--dry-run",
                "--skip",
                "s2",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "[SKIP]" in result.output

    def test_invalid_skip_step(self) -> None:

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                _SYNTHETIC_PROCESS,
                "--var",
                "RUNS_DIR=/tmp/metaproc-test-runs",
                "--var",
                "RUN_ID=test-dry",
                "--skip",
                "nonexistent-step",
            ],
        )
        assert result.exit_code != 0
        assert result.exception is not None
        assert "not found" in str(result.exception)

    def test_continue_on_error_default_is_true(self) -> None:
        """Regression for P3.1.1 I1: the --continue-on-error flag defaults to True.

        Deadline-run reliability depends on per-step failures not aborting the whole
        DAG; the default must stay enabled so operators don't have to remember the
        flag on every live run. Per-item isolation within fan-out steps is separate
        and always on.
        """

        sig = inspect.signature(run_process_command)
        default = sig.parameters["continue_on_error"].default
        # typer.Option wraps the actual default; unwrap via its .default attribute.
        assert getattr(default, "default", default) is True

    def test_invalid_from_step(self) -> None:

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                _SYNTHETIC_PROCESS,
                "--var",
                "RUNS_DIR=/tmp/metaproc-test-runs",
                "--var",
                "RUN_ID=test-dry",
                "--from",
                "nonexistent-step",
            ],
        )
        assert result.exit_code != 0
        assert result.exception is not None
        assert "not found" in str(result.exception)


class TestCloudAuthDispatch:
    def test_repeated_cloud_profile_keeps_its_last_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("METAPROC_REPO_URL", raising=False)
        first = tmp_path / "team.yml"
        second = tmp_path / "development.yml"
        first.write_text("profiles: {}\n", encoding="utf-8")
        second.write_text("# defaults\nprofiles: {}\n", encoding="utf-8")
        digests = _cloud_profile_digests(tmp_path, [first, second, first])
        assert list(digests.items()) == [
            (second.name, file_sha256(second)),
            (first.name, file_sha256(first)),
        ]

    def test_cloud_carries_step_profiles_and_workspace_relative_profile_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(_REPO_ROOT)
        monkeypatch.delenv("METAPROC_REPO_URL", raising=False)
        profile_rel = "src/metaproc/data/execution-profiles.default.yaml"
        profile_file = _REPO_ROOT / profile_rel
        external = tmp_path / "local-only.yaml"
        external.write_bytes(profile_file.read_bytes())
        dispatch = AsyncMock(return_value=MagicMock(job_id="test-job", state="OK", exit_code=0))
        args = [
            "run-process",
            _SYNTHETIC_PROCESS,
            "--backend",
            "gcp-worker",
            "--cloud",
            "--var",
            f"RUNS_DIR={tmp_path.resolve()}",
            "--var",
            "RUN_ID=cloud-step-profiles",
            "--artifact-namespace",
            "run-namespace",
            "--step-variant",
            "s1=claude-opus",
        ]
        with (
            patch("metaproc.engine.preflight.run_cloud_preflight_warnings", return_value=[]),
            patch("metaproc.engine.preflight.run_cloud_preflight", return_value=[]),
            patch("metaproc.cloud.gcp.worker_dispatch.build_gcp_config_from_env"),
            patch("metaproc.cloud.gcp.orchestrator_dispatch.dispatch_orchestrator", dispatch),
        ):
            runner = CliRunner()
            refused = runner.invoke(app, [*args, "--profile-file", str(external)])
            assert refused.exit_code != 0
            assert "must be inside the repository checkout" in str(refused.exception)
            dispatch.assert_not_awaited()

            with monkeypatch.context() as checkout:
                checkout.setenv("METAPROC_REPO_URL", "https://example.invalid/repo")
                checkout.setenv("METAPROC_RUN_BRANCH", "main")
                checkout.setenv("METAPROC_REPO_SPARSE_PATHS", "tests/fixtures")
                checkout.delenv("METAPROC_WORKSPACE_GCS", raising=False)
                excluded = runner.invoke(app, [*args, "--profile-file", profile_rel])
            assert excluded.exit_code != 0
            assert "outside the sparse checkout" in str(excluded.exception)
            dispatch.assert_not_awaited()

            launched = runner.invoke(
                app, [*args, "--variant-file", profile_rel, "--profile-file", str(profile_file)]
            )

        assert launched.exit_code == 0, launched.output
        assert dispatch.await_args is not None
        config = dispatch.await_args.args[0]
        assert config.step_variants == {"s1": "claude-opus"}
        assert config.profile_files == {profile_rel: file_sha256(profile_file)}
        assert config.artifact_namespace == "run-namespace"

    @pytest.mark.parametrize(
        ("variant", "adapter_model", "namespace", "namespace_vars"),
        [
            ("codex-cli", "gpt-5.5", "", {}),
            ("codex-cli", "gpt-5.5", "explicit-namespace", {"VARIANT": "legacy-variable"}),
            ("gemini-flash", None, "", {}),
        ],
    )
    def test_cloud_dispatch_leaves_namespace_planning_to_the_remote_run_record(
        self,
        tmp_path: Path,
        variant: str,
        adapter_model: str | None,
        namespace: str,
        namespace_vars: dict[str, str],
    ) -> None:
        dispatch_result = MagicMock(job_id="test-job", state="SUCCEEDED", exit_code=0)
        dispatch_orchestrator = AsyncMock(return_value=dispatch_result)
        variables = {"RUNS_DIR": str(tmp_path.resolve()), "RUN_ID": "remote-run", **namespace_vars}
        args = ["run-process", _SYNTHETIC_PROCESS, "--backend", "gcp-worker", "--cloud"]
        for key, value in variables.items():
            args.extend(["--var", f"{key}={value}"])
        args.extend(["--variant", variant])
        if adapter_model is not None:
            args.extend(["--adapter-config", f"model={adapter_model}"])
        if namespace:
            args.extend(["--artifact-namespace", namespace])

        with (
            patch("metaproc.engine.preflight.run_cloud_preflight_warnings", return_value=[]),
            patch("metaproc.engine.preflight.run_cloud_preflight", return_value=[]),
            patch(
                "metaproc.cloud.gcp.worker_dispatch.build_gcp_config_from_env",
                return_value=MagicMock(),
            ),
            patch(
                "metaproc.cloud.gcp.orchestrator_dispatch.dispatch_orchestrator",
                dispatch_orchestrator,
            ),
        ):
            runner = CliRunner()
            refused = runner.invoke(app, [*args, "--skip", "nonexistent-step"])
            assert refused.exit_code != 0
            assert "not found" in str(refused.exception)
            dispatch_orchestrator.assert_not_awaited()

            result = runner.invoke(app, args)

        assert result.exit_code == 0, result.output
        await_args = dispatch_orchestrator.await_args
        assert await_args is not None
        config = await_args.args[0]
        assert config.variables == variables
        assert config.variant == variant
        assert config.artifact_namespace == namespace
        assert config.adapter_config == ({"model": adapter_model} if adapter_model else None)

    def test_cli_carries_complete_auth_cohort_to_orchestrator(self) -> None:
        dispatch_result = MagicMock(job_id="test-job", state="SUCCEEDED", exit_code=0)
        dispatch_orchestrator = AsyncMock(return_value=dispatch_result)

        with (
            patch(
                "metaproc.engine.preflight.run_cloud_preflight_warnings",
                return_value=[],
            ),
            patch("metaproc.engine.preflight.run_cloud_preflight", return_value=[]),
            patch(
                "metaproc.cloud.gcp.worker_dispatch.build_gcp_config_from_env",
                return_value=MagicMock(),
            ),
            patch(
                "metaproc.cloud.gcp.orchestrator_dispatch.dispatch_orchestrator",
                dispatch_orchestrator,
            ),
        ):
            result = CliRunner().invoke(
                app,
                [
                    "run-process",
                    _SYNTHETIC_PROCESS,
                    "--var",
                    "RUNS_DIR=/tmp/metaproc-test-runs",
                    "--var",
                    "RUN_ID=test-cloud-auth",
                    "--backend",
                    "gcp-worker",
                    "--cloud",
                    "--auth-account",
                    "claude-code-cli",
                    "--auth-backend",
                    "gcp-secret-manager",
                    "--auth-fallback-policy",
                    "same-provider",
                    "--auth-policy",
                    "least-active",
                    "--auth-include-labels",
                    "primary",
                    "--auth-include-labels",
                    "alternate",
                    "--no-auth-cross-quota-group",
                    "--auth-preflight-quota-guard",
                    "off",
                ],
            )

        assert result.exit_code == 0, result.output
        await_args = dispatch_orchestrator.await_args
        assert await_args is not None
        dispatch_config = await_args.args[0]
        assert dispatch_config.auth_flags == AuthPoolFlags(
            auth_account="claude-code-cli",
            auth_backend="gcp-secret-manager",
            auth_fallback_policy="same-provider",
            auth_policy="least-active",
            auth_include_labels=("primary", "alternate"),
            auth_cross_quota_group=False,
        )


class TestCLIStaleMetaprocWarning:
    """The stale-wheel warning must fire for GCP worker launch previews.

    Uses --dry-run so no Batch job is submitted; the warning is hoisted above
    dry-run so operators see it while iterating on an invocation.
    """

    def _invoke(self, *extra_args: str) -> tuple[int, str]:

        runner = CliRunner()
        # Pretend the tracked branch has metaproc/ edits and no wheel override.
        warning_tuple = (
            False,
            (
                "Metaproc artifact: tracked branch has 1 commit(s) ahead of "
                "origin/main under metaproc/ but METAPROC_WHEEL_GCS is not set — "
                "Batch will run the image-baked metaproc code."
            ),
        )
        with patch(
            "metaproc.engine.preflight.run_cloud_preflight_warnings",
            return_value=[warning_tuple],
        ):
            result = runner.invoke(
                app,
                [
                    "run-process",
                    _SYNTHETIC_PROCESS,
                    "--var",
                    "RUNS_DIR=/tmp/metaproc-test-runs",
                    "--var",
                    "RUN_ID=test-preflight-warn",
                    "--dry-run",
                    *extra_args,
                ],
            )
        # CliRunner merges stdout + stderr into result.output.
        return result.exit_code, result.output

    def test_gcp_worker_dry_run_emits_warning(self) -> None:
        exit_code, output = self._invoke("--backend", "gcp-worker")
        assert exit_code == 0, output
        assert "Cloud preflight warning" in output
        assert "METAPROC_WHEEL_GCS" in output

    def test_full_cloud_emits_warning(self) -> None:
        exit_code, output = self._invoke("--backend", "gcp-worker", "--cloud")
        assert exit_code == 0, output
        assert "Cloud preflight warning" in output
        assert "METAPROC_WHEEL_GCS" in output

    def test_local_backend_skips_warning(self) -> None:
        exit_code, output = self._invoke()  # default --backend local
        assert exit_code == 0, output
        assert "Cloud preflight warning" not in output


class TestManualStepExecution:
    def test_execute_manual_step_waits_for_ack(self, tmp_path: Path) -> None:

        out = MagicMock()
        step_def = ProcessStep(id="approve", mode="manual")
        target = ResolvedStep(step_id="approve", mode="manual")
        run_dir = tmp_path / "run"
        state_dir = _task_state_dir_for(run_dir, "approve")

        real_sleep = asyncio.sleep

        async def writer() -> None:
            await real_sleep(0)
            state_dir.mkdir(parents=True, exist_ok=True)
            write_manual_ack_at(
                state_dir,
                ManualAckRecord(
                    run_id="manual-test/test-run",
                    step_id="approve",
                    operator="alice",
                    acknowledged_at="2026-04-17T12:00:00",
                ),
            )

        async def fast_sleep(delay: float) -> None:
            await real_sleep(0)

        async def exercise() -> bool:
            writer_task = asyncio.create_task(writer())
            with patch("metaproc.commands.run_process.asyncio.sleep", side_effect=fast_sleep):
                result = await _execute_manual_step(
                    step_def=step_def,
                    target=target,
                    variables={"RUN_ID": "test-run"},
                    process_path=tmp_path / "test-manual.process.md",
                    run_dir=run_dir,
                    run_id="manual-test/test-run",
                    out=out,
                )
            await writer_task
            return result

        assert asyncio.run(exercise()) is True
        status = _read_step_status(run_dir, "approve")
        assert status is not None
        assert status.state == "completed"
        ack = read_manual_ack_at(state_dir)
        assert ack is not None
        assert ack.operator == "alice"

    def test_run_step_manual_writes_ack_and_status(self, tmp_path: Path) -> None:

        process_dir = tmp_path / "manual-process"
        process_dir.mkdir()
        (process_dir / "test.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: manual-process
                  steps:
                    - id: approve
                      mode: manual
                ---
                """
            )
        )

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-step",
                str(process_dir / "test.process.md"),
                "--step",
                "approve",
                "--var",
                f"RUNS_DIR={tmp_path / 'runs'}",
                "--var",
                "RUN_ID=test-run",
                "--operator",
                "alice",
            ],
        )

        assert result.exit_code == 0, result.output
        run_dir = tmp_path / "runs" / "test-run"
        status = _read_step_status(run_dir, "approve")
        assert status is not None
        assert status.state == "completed"
        ack = read_manual_ack_at(_task_state_dir_for(run_dir, "approve"))
        assert ack is not None
        assert ack.operator == "alice"

    def test_run_process_uses_existing_manual_ack(self, tmp_path: Path) -> None:

        process_dir = tmp_path / "manual-process"
        process_dir.mkdir()
        (process_dir / "test.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: manual-process
                  steps:
                    - id: approve
                      mode: manual
                ---
                """
            )
        )

        runner = CliRunner()
        ack_result = runner.invoke(
            app,
            [
                "run-step",
                str(process_dir / "test.process.md"),
                "--step",
                "approve",
                "--var",
                f"RUNS_DIR={tmp_path / 'runs'}",
                "--var",
                "RUN_ID=test-run",
                "--operator",
                "alice",
            ],
        )
        assert ack_result.exit_code == 0, ack_result.output

        result = runner.invoke(
            app,
            [
                "run-process",
                str(process_dir / "test.process.md"),
                "--var",
                f"RUNS_DIR={tmp_path / 'runs'}",
                "--var",
                "RUN_ID=test-run",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "already completed" in result.output


# ── gcp-worker backend integration ─────────────────────────────


class TestGCPWorkerBackendFlags:
    """Test that --backend gcp-worker flags are accepted and parsed correctly."""

    def test_gcp_worker_flags_in_dry_run(self, tmp_path: Path) -> None:
        """Verify gcp-worker-specific flags parse without error in dry-run mode.

        Uses a synthetic process spec to avoid path resolution issues.
        """

        # Create a minimal process spec in tmp_path
        process_dir = tmp_path / "test-process"
        process_dir.mkdir()
        spec_content = textwrap.dedent(
            """\
            ---
            process:
              name: test
              steps:
                - id: step-a
                  mode: code
                  handler: "echo:hello"
            ---
        """
        )
        (process_dir / "test.process.md").write_text(spec_content)

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                str(process_dir / "test.process.md"),
                "--dry-run",
                "--backend",
                "gcp-worker",
                "--num-workers",
                "3",
                "--machine-type",
                "n2-highmem-16",
                "--no-spot",
            ],
        )
        assert result.exit_code == 0, (
            f"exit={result.exit_code}, output={result.output}, exc={result.exception}"
        )
        assert "step-a" in result.output

    def test_default_flag_values(self, tmp_path: Path) -> None:
        """Verify default values for gcp-worker flags."""

        process_dir = tmp_path / "test-process"
        process_dir.mkdir()
        spec_content = textwrap.dedent(
            """\
            ---
            process:
              name: test
              steps:
                - id: step-a
                  mode: code
                  handler: "echo:hello"
            ---
        """
        )
        (process_dir / "test.process.md").write_text(spec_content)

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                str(process_dir / "test.process.md"),
                "--dry-run",
                "--backend",
                "gcp-worker",
            ],
        )
        assert result.exit_code == 0, (
            f"exit={result.exit_code}, output={result.output}, exc={result.exception}"
        )

    def test_laptop_orchestrator_is_rejected(self) -> None:
        for task_index in (None, "", "  "):
            with pytest.raises(CLIError, match="without --cloud"):
                validate_gcp_worker_topology(
                    "gcp-worker",
                    cloud=False,
                    batch_task_index=task_index,
                )

    def test_batch_orchestrator_inner_leg_is_allowed(self) -> None:
        validate_gcp_worker_topology(
            "gcp-worker",
            cloud=False,
            batch_task_index="0",
        )

    def test_cli_rejects_laptop_orchestrator_before_creating_run_dir(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runs_dir = tmp_path / "runs"
        monkeypatch.delenv("BATCH_TASK_INDEX", raising=False)
        with (
            patch("metaproc.commands.run_process._preflight_plan_adapters", return_value=[]),
            patch("metaproc.engine.preflight.run_cloud_preflight_warnings", return_value=[]),
        ):
            result = CliRunner().invoke(
                app,
                [
                    "run-process",
                    _SYNTHETIC_PROCESS,
                    "--var",
                    f"RUNS_DIR={runs_dir}",
                    "--var",
                    "RUN_ID=unsupported-laptop-orchestrator",
                    "--backend",
                    "gcp-worker",
                ],
            )

        assert result.exit_code != 0
        assert isinstance(result.exception, CLIError)
        assert "without --cloud" in str(result.exception)
        assert not runs_dir.exists()


class TestProcessContractValidation:
    def test_deferred_fan_out_keeps_already_accepted_resume_item(self, tmp_path: Path) -> None:
        step = ProcessStep(
            id="predict",
            mode="agent",
            for_each=ForEach(
                over="deps.tickers",
                bind="ticker",
                bind_fields=["ticker"],
                key="{{ticker}}",
            ),
        )
        item_context = {"ticker": "AAPL"}
        state_dir = compute_task_state_dir(tmp_path, step, item_context)
        running = mark_running_at(
            state_dir,
            run_id="process/run",
            step_id="predict",
            item=item_context,
            item_key="AAPL",
        )
        mark_completed_at(state_dir, running_record=running)

        results = _finish_deferred_fan_out_attempts(
            results=[("AAPL", 0)],
            item_contexts=[item_context],
            each="ticker",
            variables={},
            step_def=step,
            step_id="predict",
            run_dir=tmp_path,
            run_id="process/run",
            outputs={},
            boundary_error="write boundary violated: current-attempt-stray.md",
            step_hash=None,
        )

        assert results == [("AAPL", 0)]
        status = read_status_at(state_dir)
        assert status is not None
        assert status.state == "completed"
        history = read_attempt_history_at(state_dir)
        assert [record.disposition for record in history] == [AttemptDisposition.succeeded]

    @pytest.mark.parametrize(
        ("boundary_error", "expected_state", "expected_disposition", "expected_code"),
        [
            (None, "completed", AttemptDisposition.succeeded, 0),
            (
                "write boundary violated: stray.md",
                "failed",
                AttemptDisposition.permanent,
                1,
            ),
        ],
    )
    def test_deferred_fan_out_attempt_finishes_after_boundary_validation(
        self,
        tmp_path: Path,
        boundary_error: str | None,
        expected_state: str,
        expected_disposition: AttemptDisposition,
        expected_code: int,
    ) -> None:
        step = ProcessStep(
            id="predict",
            mode="agent",
            for_each=ForEach(
                over="deps.tickers",
                bind="ticker",
                bind_fields=["ticker"],
                key="{{ticker}}",
            ),
        )
        item_context = {"ticker": "AAPL"}
        state_dir = compute_task_state_dir(tmp_path, step, item_context)
        mark_running_at(
            state_dir,
            run_id="process/run",
            step_id="predict",
            item=item_context,
            item_key="AAPL",
        )

        results = _finish_deferred_fan_out_attempts(
            results=[("AAPL", 0)],
            item_contexts=[item_context],
            each="ticker",
            variables={},
            step_def=step,
            step_id="predict",
            run_dir=tmp_path,
            run_id="process/run",
            outputs={},
            boundary_error=boundary_error,
            step_hash=None,
        )

        assert results == [("AAPL", expected_code)]
        status = read_status_at(state_dir)
        assert status is not None
        assert status.state == expected_state
        history = read_attempt_history_at(state_dir)
        assert [record.disposition for record in history] == [expected_disposition]

    def test_process_output_ref_reexport_resolves_step_output(self, tmp_path: Path) -> None:

        process_dir = tmp_path / "output-ref-contract"
        process_dir.mkdir()
        (process_dir / "test.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: output-ref-contract
                  outputs:
                    final_report:
                      ref: build.report
                      as: path
                  steps:
                    - id: build
                      mode: code
                      command: >-
                        mkdir -p {{run.dir}}/final &&
                        touch {{run.dir}}/final/out.md
                      output_root: "{{run.dir}}/final"
                      outputs:
                        report:
                          path: out.md
                ---
                """
            )
        )

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                str(process_dir / "test.process.md"),
                "--var",
                f"RUNS_DIR={tmp_path / 'runs'}",
                "--var",
                "RUN_ID=test-run",
            ],
        )

        assert result.exit_code == 0, result.output
        assert (tmp_path / "runs" / "test-run" / "final" / "out.md").exists()

    def test_missing_process_output_fails_after_execution(self, tmp_path: Path) -> None:

        process_dir = tmp_path / "output-contract"
        process_dir.mkdir()
        (process_dir / "test.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: output-contract
                  outputs:
                    final_report:
                      path: "{{run.dir}}/final/out.md"
                      as: path
                  steps:
                    - id: noop
                      mode: code
                      command: "true"
                ---
                """
            )
        )

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                str(process_dir / "test.process.md"),
                "--var",
                f"RUNS_DIR={tmp_path / 'runs'}",
                "--var",
                "RUN_ID=test-run",
            ],
        )

        assert result.exit_code != 0
        error_text = result.output
        if result.exception is not None:
            error_text += f"\n{result.exception}"
        assert "process output validation failed" in error_text
        assert "final_report" in error_text
        assert "out.md" in error_text

    def test_composite_child_inputs_are_validated(self, tmp_path: Path) -> None:

        parent_dir = tmp_path / "parent"
        child_dir = parent_dir / "child"
        child_dir.mkdir(parents=True)

        (parent_dir / "test.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: parent
                  deps:
                    child_process:
                      path: "./child/test.process.md"
                      as: path
                      role: process
                  steps:
                    - id: child
                      mode: composite
                      uses: deps.child_process
                ---
                """
            )
        )
        (child_dir / "test.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: child
                  inputs:
                    ticker:
                      param: TICKER
                      as: string
                  steps:
                    - id: noop
                      mode: manual
                ---
                """
            )
        )

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                str(parent_dir / "test.process.md"),
                "--var",
                f"RUNS_DIR={tmp_path / 'runs'}",
                "--var",
                "RUN_ID=test-run",
            ],
        )

        assert result.exit_code != 0
        error_text = result.output
        if result.exception is not None:
            error_text += f"\n{result.exception}"
        assert "child process input validation failed" in error_text
        assert "TICKER" in error_text

    def test_run_process_fails_agent_write_outside_declared_boundary(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        repo_dir = tmp_path / "boundary-repo"
        process_dir = repo_dir / "boundary-process"
        process_dir.mkdir(parents=True)
        subprocess.run(
            ["git", "init"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
            text=True,
        )

        allowed_path = repo_dir / "runs" / "test-run" / "boundary" / "out.md"
        rogue_path = repo_dir / "runs" / "test-run" / "boundary" / "stray.md"

        (process_dir / "test.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: boundary
                  defaults:
                    default_adapter: boundary-test
                    adapters:
                      boundary-test:
                        type: boundary-test
                  inputs:
                    allowed_path: { param: ALLOWED_PATH, as: path }
                    rogue_path: { param: ROGUE_PATH, as: path }
                  steps:
                    - id: agent-step
                      mode: agent
                      prompt_prefix: write both files
                      outputs:
                        main:
                          path: "{{ALLOWED_PATH}}"
                          kind: file
                ---
                """
            )
        )

        class BoundaryAdapter:
            adapter_type = "boundary-test"
            short_name = "boundary-test"
            default_model = None

            def build_command(self, prompt_file, merged_config, variables):
                script = (
                    "from pathlib import Path; "
                    f"allowed = Path({variables['ALLOWED_PATH']!r}); "
                    "allowed.parent.mkdir(parents=True, exist_ok=True); "
                    "allowed.write_text('ok'); "
                    f"rogue = Path({variables['ROGUE_PATH']!r}); "
                    "rogue.parent.mkdir(parents=True, exist_ok=True); "
                    "rogue.write_text('bad')"
                )
                return [sys.executable, "-c", script]

            def prepare_env(self, env, merged_config):
                return env

            def working_directory(self, merged_config):
                return None

            def parse_result_event(self, line):
                return None

            def check_auth(self):
                raise NotImplementedError

            def auth_info(self):
                return ""

        monkeypatch.setitem(ADAPTER_REGISTRY, "boundary-test", BoundaryAdapter())

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                str(process_dir / "test.process.md"),
                "--var",
                f"RUNS_DIR={repo_dir / 'runs'}",
                "--var",
                "RUN_ID=test-run",
                "--var",
                f"ALLOWED_PATH={allowed_path}",
                "--var",
                f"ROGUE_PATH={rogue_path}",
            ],
        )

        assert result.exit_code != 0
        assert rogue_path.exists()
        # Per-task state lives at <run>/.state/tasks/<step_id>/ under the
        # new run-dir layout (plan-2026-05-10-metaproc-run-dir-layout.md).
        step_state_dir = _task_state_dir_for(repo_dir / "runs" / "test-run", "agent-step")
        status = read_status_at(step_state_dir)
        assert status is not None
        assert status.state == "failed"
        assert status.error is not None
        assert "write boundary violated" in status.error
        assert "stray.md" in status.error

    def test_boundary_check_ignores_external_changes_outside_observation_zone(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Concurrent writes outside run_dir must not fail the step.

        Regression test for the fix: boundary snapshot formerly covered
        the entire repo, so any external write during the step (e.g. another
        process editing source files) was falsely attributed to the agent.
        The observation zone must be scoped to run_dir.
        """

        repo_dir = tmp_path / "boundary-repo"
        process_dir = repo_dir / "boundary-process"
        process_dir.mkdir(parents=True)
        subprocess.run(
            ["git", "init"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
            text=True,
        )

        allowed_path = repo_dir / "runs" / "test-run" / "boundary" / "out.md"
        external_path = repo_dir / "external-concurrent.txt"

        (process_dir / "test.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: boundary
                  defaults:
                    default_adapter: boundary-test
                    adapters:
                      boundary-test:
                        type: boundary-test
                  inputs:
                    allowed_path: { param: ALLOWED_PATH, as: path }
                    external_path: { param: EXTERNAL_PATH, as: path }
                  steps:
                    - id: agent-step
                      mode: agent
                      prompt_prefix: write allowed and simulate concurrent external write
                      outputs:
                        main:
                          path: "{{ALLOWED_PATH}}"
                          kind: file
                ---
                """
            )
        )

        class BoundaryAdapter:
            adapter_type = "boundary-test"
            short_name = "boundary-test"
            default_model = None

            def build_command(self, prompt_file, merged_config, variables):
                script = (
                    "from pathlib import Path; "
                    f"allowed = Path({variables['ALLOWED_PATH']!r}); "
                    "allowed.parent.mkdir(parents=True, exist_ok=True); "
                    "allowed.write_text('ok'); "
                    f"external = Path({variables['EXTERNAL_PATH']!r}); "
                    "external.parent.mkdir(parents=True, exist_ok=True); "
                    "external.write_text('concurrent external write')"
                )
                return [sys.executable, "-c", script]

            def prepare_env(self, env, merged_config):
                return env

            def working_directory(self, merged_config):
                return None

            def parse_result_event(self, line):
                return None

            def check_auth(self):
                raise NotImplementedError

            def auth_info(self):
                return ""

        monkeypatch.setitem(ADAPTER_REGISTRY, "boundary-test", BoundaryAdapter())

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                str(process_dir / "test.process.md"),
                "--var",
                f"RUNS_DIR={repo_dir / 'runs'}",
                "--var",
                "RUN_ID=test-run",
                "--var",
                f"ALLOWED_PATH={allowed_path}",
                "--var",
                f"EXTERNAL_PATH={external_path}",
            ],
        )

        assert result.exit_code == 0, (
            f"step should succeed when external changes are outside observation zone; "
            f"stdout={result.stdout!r}"
        )
        assert external_path.exists()
        assert allowed_path.exists()
        # Per-task state lives at <run>/.state/tasks/<step_id>/ under the
        # new run-dir layout (plan-2026-05-10-metaproc-run-dir-layout.md).
        step_state_dir = _task_state_dir_for(repo_dir / "runs" / "test-run", "agent-step")
        status = read_status_at(step_state_dir)
        assert status is not None
        assert status.state == "completed"

    def test_agent_adapter_receives_existing_prompt_file(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Adapters that inline prompts must receive a real file before dispatch."""

        repo_dir = tmp_path / "prompt-repo"
        process_dir = repo_dir / "prompt-process"
        process_dir.mkdir(parents=True)
        subprocess.run(
            ["git", "init"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
            text=True,
        )

        output_path = repo_dir / "runs" / "test-run" / "prompt" / "out.md"
        (process_dir / "test.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: prompt-order
                  defaults:
                    default_adapter: prompt-test
                    adapters:
                      prompt-test:
                        type: prompt-test
                  inputs:
                    output_path: { param: OUTPUT_PATH, as: path }
                  steps:
                    - id: agent-step
                      mode: agent
                      prompt_prefix: write the declared output
                      outputs:
                        main:
                          path: "{{OUTPUT_PATH}}"
                          kind: file
                ---
                """
            )
        )

        class PromptInliningAdapter:
            adapter_type = "prompt-test"
            short_name = "prompt-test"
            default_model = None

            def build_command(self, prompt_file, merged_config, variables):
                path = Path(prompt_file)
                assert path.exists()
                assert "write the declared output" in path.read_text(encoding="utf-8")
                script = (
                    "from pathlib import Path; "
                    f"target = Path({variables['OUTPUT_PATH']!r}); "
                    "target.parent.mkdir(parents=True, exist_ok=True); "
                    "target.write_text('ok')"
                )
                return [sys.executable, "-c", script]

            def prepare_env(self, env, merged_config):
                return env

            def working_directory(self, merged_config):
                return None

            def parse_result_event(self, line):
                return None

            def check_auth(self):
                raise NotImplementedError

            def auth_info(self):
                return ""

        monkeypatch.setitem(ADAPTER_REGISTRY, "prompt-test", PromptInliningAdapter())

        result = CliRunner().invoke(
            app,
            [
                "run-process",
                str(process_dir / "test.process.md"),
                "--var",
                f"RUNS_DIR={repo_dir / 'runs'}",
                "--var",
                "RUN_ID=test-run",
                "--var",
                f"OUTPUT_PATH={output_path}",
            ],
        )

        assert result.exit_code == 0, result.stdout
        assert output_path.read_text() == "ok"

    def test_scalar_agent_rejects_terminal_result_contract_failure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo_dir = tmp_path / "terminal-contract-repo"
        process_dir = repo_dir / "terminal-contract-process"
        process_dir.mkdir(parents=True)
        subprocess.run(
            ["git", "init"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
            text=True,
        )
        output_path = repo_dir / "runs" / "test-run" / "artifact.md"
        spec = process_dir / "test.process.md"
        spec.write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: terminal-contract
                  defaults:
                    default_adapter: terminal-contract-test
                    adapters:
                      terminal-contract-test:
                        type: terminal-contract-test
                  inputs:
                    output_path: { param: OUTPUT_PATH, as: path }
                  steps:
                    - id: agent-step
                      mode: agent
                      prompt_prefix: write the declared output
                      outputs:
                        main:
                          path: "{{OUTPUT_PATH}}"
                          kind: file
                ---
                """
            )
        )

        class RejectingAdapter:
            adapter_type = "terminal-contract-test"
            short_name = "terminal-contract-test"
            default_model = None

            def build_command(self, prompt_file, merged_config, variables):  # noqa: ARG002
                script = (
                    "import json; from pathlib import Path; "
                    f"target = Path({variables['OUTPUT_PATH']!r}); "
                    "target.parent.mkdir(parents=True, exist_ok=True); "
                    "target.write_text('complete output'); "
                    "print(json.dumps({'type': 'result', 'status': 'success'}))"
                )
                return [sys.executable, "-c", script]

            def prepare_env(self, env, merged_config):  # noqa: ARG002
                return env

            def working_directory(self, merged_config):  # noqa: ARG002
                return None

            def parse_result_event(self, line):
                event = json.loads(line)
                return event if event.get("type") == "result" else None

            def validate_result_event(self, event, merged_config):  # noqa: ARG002
                return "synthetic terminal result contract failure"

            def check_auth(self):
                raise NotImplementedError

            def auth_info(self):
                return ""

        monkeypatch.setitem(ADAPTER_REGISTRY, "terminal-contract-test", RejectingAdapter())

        result = CliRunner().invoke(
            app,
            [
                "run-process",
                str(spec),
                "--var",
                f"RUNS_DIR={repo_dir / 'runs'}",
                "--var",
                "RUN_ID=test-run",
                "--var",
                f"OUTPUT_PATH={output_path}",
            ],
        )

        assert result.exit_code != 0
        assert output_path.read_text() == "complete output"
        status = read_status_at(_task_state_dir_for(repo_dir / "runs" / "test-run", "agent-step"))
        assert status is not None
        assert status.state == "failed"
        assert status.error == "synthetic terminal result contract failure"

    def test_boundary_check_accepts_relative_runs_dir(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Legitimate writes must not be flagged when RUNS_DIR is relative.

        Regression test for the fix. Previously, allowed_targets came
        out as relative paths (from ``Path(resolve_templates(...))`` with a
        relative ``RUNS_DIR``) while changed_paths were absolute (resolved
        against repo_root). ``is_path_under`` rejected the mismatch and
        flagged every legitimate write as a boundary violation. The bug
        hid behind the ``failed_count == 0`` gate and behind the test
        suite's use of absolute ``tmp_path`` paths.
        """

        repo_dir = tmp_path / "boundary-repo"
        process_dir = repo_dir / "boundary-process"
        process_dir.mkdir(parents=True)
        subprocess.run(
            ["git", "init"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
            text=True,
        )

        allowed_rel = Path("runs") / "test-run" / "boundary" / "out.md"

        (process_dir / "test.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: boundary
                  defaults:
                    default_adapter: boundary-test
                    adapters:
                      boundary-test:
                        type: boundary-test
                  inputs:
                    allowed_path: { param: ALLOWED_PATH, as: path }
                  steps:
                    - id: agent-step
                      mode: agent
                      prompt_prefix: write allowed file
                      outputs:
                        main:
                          path: "{{ALLOWED_PATH}}"
                          kind: file
                ---
                """
            )
        )

        class BoundaryAdapter:
            adapter_type = "boundary-test"
            short_name = "boundary-test"
            default_model = None

            def build_command(self, prompt_file, merged_config, variables):
                script = (
                    "from pathlib import Path; "
                    f"allowed = Path({variables['ALLOWED_PATH']!r}); "
                    "allowed.parent.mkdir(parents=True, exist_ok=True); "
                    "allowed.write_text('ok')"
                )
                return [sys.executable, "-c", script]

            def prepare_env(self, env, merged_config):
                return env

            def working_directory(self, merged_config):
                return None

            def parse_result_event(self, line):
                return None

            def check_auth(self):
                raise NotImplementedError

            def auth_info(self):
                return ""

        monkeypatch.setitem(ADAPTER_REGISTRY, "boundary-test", BoundaryAdapter())

        monkeypatch.chdir(repo_dir)

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                "boundary-process/test.process.md",
                "--var",
                "RUNS_DIR=runs",
                "--var",
                "RUN_ID=test-run",
                "--var",
                f"ALLOWED_PATH={allowed_rel}",
            ],
        )

        assert result.exit_code == 0, (
            f"step should succeed when RUNS_DIR is relative and all writes are "
            f"inside the declared boundary; stdout={result.stdout!r}"
        )
        allowed_abs = repo_dir / allowed_rel
        assert allowed_abs.exists()
        # Per-task state lives at <run>/.state/tasks/<step_id>/ under the
        # new run-dir layout (plan-2026-05-10-metaproc-run-dir-layout.md).
        step_state_dir = _task_state_dir_for(repo_dir / "runs" / "test-run", "agent-step")
        status = read_status_at(step_state_dir)
        assert status is not None
        assert status.state == "completed"

    def test_two_nonforeach_agent_steps_sharing_output_parent_keep_state_separate(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two non-for_each agent steps that output sibling files in the same dir
        must each keep their own .state/status.yaml.

        Before the fix, both steps used compute_item_dir which returned the
        output's parent — `<run_dir>/mine/<variant>/`. Both wrote
        `.state/status.yaml` and `.state/attempt.yaml` to that shared dir, so
        whichever step ran second clobbered the first's status. If the first
        step had failed, its error context was lost.

        Post-fix: each step writes to its canonical step-scoped path,
        `<run_dir>/<step_id>/.state/`. State for both steps is recoverable.
        """

        repo_dir = tmp_path / "collision-repo"
        process_dir = repo_dir / "collision-process"
        process_dir.mkdir(parents=True)
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True, text=True)

        # Two outputs share the same parent dir — `<run_dir>/shared/`.
        summary_path = repo_dir / "runs" / "test-run" / "shared" / "summary.md"
        review_path = repo_dir / "runs" / "test-run" / "shared" / "review.md"

        (process_dir / "test.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: collision
                  defaults:
                    default_adapter: collision-test
                    adapters:
                      collision-test:
                        type: collision-test
                  inputs:
                    summary_path: { param: SUMMARY_PATH, as: path }
                    review_path: { param: REVIEW_PATH, as: path }
                  steps:
                    - id: write-summary
                      mode: agent
                      prompt_prefix: write summary
                      outputs:
                        main:
                          path: "{{SUMMARY_PATH}}"
                          kind: file
                    - id: write-review
                      mode: agent
                      prompt_prefix: write review
                      needs: [write-summary]
                      outputs:
                        main:
                          path: "{{REVIEW_PATH}}"
                          kind: file
                ---
                """
            )
        )

        class CollisionAdapter:
            adapter_type = "collision-test"
            short_name = "collision-test"
            default_model = None

            def build_command(self, prompt_file, merged_config, variables):
                prompt_text = Path(prompt_file).read_text(encoding="utf-8")
                if "summary" in prompt_text:
                    target_path = variables["SUMMARY_PATH"]
                else:
                    target_path = variables["REVIEW_PATH"]
                script = (
                    "from pathlib import Path; "
                    f"target = Path({target_path!r}); "
                    "target.parent.mkdir(parents=True, exist_ok=True); "
                    "target.write_text('---\\nstatus: ok\\n---\\n')"
                )
                return [sys.executable, "-c", script]

            def prepare_env(self, env, merged_config):
                return env

            def working_directory(self, merged_config):
                return None

            def parse_result_event(self, line):
                return None

            def check_auth(self):
                raise NotImplementedError

            def auth_info(self):
                return ""

        monkeypatch.setitem(ADAPTER_REGISTRY, "collision-test", CollisionAdapter())

        runner = CliRunner()
        result = runner.invoke(
            app,
            [
                "run-process",
                str(process_dir / "test.process.md"),
                "--var",
                f"RUNS_DIR={repo_dir / 'runs'}",
                "--var",
                "RUN_ID=test-run",
                "--var",
                f"SUMMARY_PATH={summary_path}",
                "--var",
                f"REVIEW_PATH={review_path}",
            ],
        )

        assert result.exit_code == 0, result.stdout
        assert summary_path.exists()
        assert review_path.exists()

        # Both step states are recoverable, NOT clobbered. Each non-fan-out
        # step writes status to its own <run>/.state/tasks/<step_id>/status.yaml,
        # so two steps that share an output parent dir keep separate state.
        run_dir = repo_dir / "runs" / "test-run"
        summary_status = read_status_at(_task_state_dir_for(run_dir, "write-summary"))
        review_status = read_status_at(_task_state_dir_for(run_dir, "write-review"))
        assert summary_status is not None
        assert summary_status.state == "completed"
        assert summary_status.step_id == "write-summary"
        assert review_status is not None
        assert review_status.state == "completed"
        assert review_status.step_id == "write-review"

        # Run-level .state/ holds only run-level state (process-status.yaml,
        # run-config.yaml) plus the steps/ and tasks/ sub-namespaces — never
        # an unscoped status.yaml or attempt.yaml.
        run_state_files = sorted((run_dir / ".state").iterdir())
        run_state_names = [p.name for p in run_state_files]
        assert "status.yaml" not in run_state_names
        assert "attempt.yaml" not in run_state_names


class TestGCPWorkerResumeAdoption:
    def test_reconciled_workers_are_not_redispatched(self, tmp_path: Path) -> None:
        out = MagicMock()
        gcp_config = MagicMock()
        gcp_config.filestore_server = "10.0.0.1"
        gcp_config.filestore_mount_path = "/mnt/filestore"

        async def fake_reconcile(**kwargs):
            return [MagicMock(exit_code=0)]

        async def fail_dispatch(**kwargs):
            raise AssertionError("dispatch_to_workers should not be called")

        with (
            patch(
                "metaproc.commands.run_process.build_gcp_config_from_env",
                return_value=gcp_config,
            ),
            patch(
                "metaproc.commands.run_process.reconcile_dispatched_workers",
                side_effect=fake_reconcile,
            ),
            patch(
                "metaproc.commands.run_process.dispatch_to_workers",
                side_effect=fail_dispatch,
            ),
        ):
            success = asyncio.run(
                _execute_gcp_worker_dispatch(
                    item_contexts=[{"EVENT_ID": "AAPL"}],
                    each="EVENT_ID",
                    step_id="generate-record",
                    process_path=tmp_path / "test.process.md",
                    variables={"RUN_ID": "run-1"},
                    run_dir=tmp_path,
                    num_workers=2,
                    max_concurrency=5,
                    machine_type="n2-standard-4",
                    spot=True,
                    variant="pi-test",
                    adapter_config={},
                    max_retries=None,
                    out=out,
                )
            )

        assert success is True

    def test_initial_dispatch_runs_when_no_manifest_exists(self, tmp_path: Path) -> None:
        out = MagicMock()
        gcp_config = MagicMock()
        gcp_config.filestore_server = "10.0.0.1"
        gcp_config.filestore_mount_path = "/mnt/filestore"
        captured: dict[str, object] = {}

        async def fake_reconcile(**kwargs):
            return None

        async def fake_dispatch(**kwargs):
            captured["item_contexts"] = kwargs["item_contexts"]
            return [MagicMock(exit_code=0)]

        with (
            patch(
                "metaproc.commands.run_process.build_gcp_config_from_env",
                return_value=gcp_config,
            ),
            patch(
                "metaproc.commands.run_process.reconcile_dispatched_workers",
                side_effect=fake_reconcile,
            ),
            patch(
                "metaproc.commands.run_process.dispatch_to_workers",
                side_effect=fake_dispatch,
            ),
        ):
            success = asyncio.run(
                _execute_gcp_worker_dispatch(
                    item_contexts=[{"EVENT_ID": "AAPL"}, {"EVENT_ID": "MSFT"}],
                    each="EVENT_ID",
                    step_id="generate-record",
                    process_path=tmp_path / "test.process.md",
                    variables={"RUN_ID": "run-1"},
                    run_dir=tmp_path,
                    num_workers=2,
                    max_concurrency=5,
                    machine_type="n2-standard-4",
                    spot=True,
                    variant="pi-test",
                    adapter_config={},
                    max_retries=None,
                    out=out,
                )
            )

        assert success is True
        assert captured["item_contexts"] == [{"EVENT_ID": "AAPL"}, {"EVENT_ID": "MSFT"}]


class TestCompositePoolDispatchPropagation:
    """Regression tests for recursive auth-pool policy propagation.

    The parent and child must use the same execution context. Otherwise, a
    composite-child fan-out can lose its pool dispatch policy and fall back to ambient
    credentials instead of the pool's load-balancing policy.

    The failure mode discovered 2026-05-21: tier1 ran 3 hours of Claude work but
    `metaproc auth usage <tier1>` reported 0 invocations on alt1/alt2.
    """

    def test_execute_composite_step_accepts_one_execution_context(self) -> None:
        """Recursive auth policy travels through the shared run context."""

        sig = inspect.signature(_execute_composite_step)
        params = sig.parameters
        assert "execution_context" in params
        assert "pool_dispatch_template" not in params
        assert "auth_flags" not in params
        assert "preflight_quota_guard" not in params

    def test_execute_composite_step_passes_pool_dispatch_to_child_orchestrate(self, tmp_path: Path):
        """The child orchestrator receives the parent's pool dispatch policy."""

        # Build a minimal composite step definition + target
        # The function early-returns if child_spec_path doesn't exist.
        child_spec_path = tmp_path / "child.process.md"
        child_spec_path.write_text("---\nprocess:\n  name: child\n  steps: []\n---\n# Child\n")

        step_def = MagicMock()
        step_def.id = "analysis-research"
        step_def.with_ = None
        step_def.for_each = None

        target = ResolvedStep(
            step_id=step_def.id,
            mode="composite",
            uses_path=str(child_spec_path),
            artifact_namespace="test-ns",
        )

        # Use a sentinel — we only care that THIS object survives the trip;
        # don't need a real coordinator etc. to validate propagation.
        sentinel_pool = MagicMock(spec=PoolDispatchConfig)

        captured: dict[str, object] = {}

        async def fake_orchestrate(**kwargs: object) -> None:
            captured["execution_context"] = kwargs["execution_context"]

        with (
            _test_execution_context(
                max_concurrency=4,
                pool_dispatch_template=sentinel_pool,
            ) as execution_context,
            patch(
                "metaproc.commands.run_process.load_process_spec",
                return_value=MagicMock(steps=[]),
            ),
            patch(
                "metaproc.commands.run_process.expand_process_vars",
                side_effect=lambda spec, vars, process_dir: vars,
            ),
            patch(
                "metaproc.commands.run_process.validate_spec_placeholders",
                return_value=[],
            ),
            patch(
                "metaproc.commands.run_process.validate_process_inputs",
                return_value=[],
            ),
            patch(
                "metaproc.commands.run_process.build_plan",
                return_value=Plan(process=str(child_spec_path), steps=[]),
            ),
            patch(
                "metaproc.commands.run_process._orchestrate",
                side_effect=fake_orchestrate,
            ),
        ):
            out = MagicMock()
            asyncio.run(
                _execute_composite_step(
                    step_def=step_def,
                    target=target,
                    variables={"RUN_ID": "test-run"},
                    process_dir=tmp_path,
                    run_dir=tmp_path,
                    run_id="test-run",
                    scope_path=(),
                    execution_context=execution_context,
                    scope_execution_profile=None,
                    out=out,
                )
            )

        child_context = cast(RunExecutionContext, captured["execution_context"])
        assert child_context.pool_dispatch_template is sentinel_pool, (
            "pool_dispatch_template was DROPPED at the composite-child boundary — "
            "this is this regression: child run_parallel calls "
            "will see pool_dispatch=None and bypass the auth pool."
        )


class TestNonFanOutContentRetry:
    """A non-fan-out agent step recovers from a content failure the way a fan-out item does.

    ``on_invalid`` is declared on the output, so it has to be honored wherever the
    output is produced. Reading it on only one execution path makes the same
    declaration mean different things depending on whether the step happens to fan
    out, which is what these tests pin down.
    """

    @staticmethod
    def _write_process(
        process_dir: Path,
        on_invalid: str,
        *,
        max_retries: int = 3,
        output_extra: str = "",
    ) -> Path:
        """Write the spec. ``on_invalid`` and ``output_extra`` are YAML nested under
        the output, or empty."""
        body = textwrap.dedent("""\
            ---
            process:
              name: flaky
              defaults:
                default_adapter: flaky-test
                adapters:
                  flaky-test:
                    type: flaky-test
                retry:
                  max_retries: 3
                  initial_backoff_s: 0
              inputs:
                target_path: { param: TARGET_PATH, as: path }
              steps:
                - id: write-thing
                  mode: agent
                  prompt_prefix: write the thing
                  outputs:
                    main:
                      path: "{{TARGET_PATH}}"
                      kind: file
            ---
            """)
        assert "max_retries: 3" in body
        body = body.replace("max_retries: 3", f"max_retries: {max_retries}")
        extra = "\n".join(part for part in (output_extra, on_invalid) if part)
        if extra:
            # Sit beside `path:`/`kind:` under the output, at the dedented indent.
            anchor = " " * 10 + "kind: file\n"
            assert anchor in body
            clause = textwrap.indent(textwrap.dedent(extra).strip("\n"), " " * 10)
            body = body.replace(anchor, f"{anchor}{clause}\n")
        spec = process_dir / "test.process.md"
        spec.write_text(body)
        return spec

    @staticmethod
    def _register_adapter(
        monkeypatch: pytest.MonkeyPatch,
        counter: Path,
        *,
        succeed_after: int = 1,
        invalid_content: str | None = None,
        require_prompt_fragment: str | None = None,
        observed_prompts: list[str] | None = None,
    ) -> None:
        """An adapter whose first ``succeed_after`` calls write ``invalid_content``
        (or nothing when ``None``), and whose later calls write a valid artifact."""

        class FlakyAdapter:
            adapter_type = "flaky-test"
            short_name = "flaky-test"
            default_model = None

            def build_command(self, prompt_file, merged_config, variables):  # noqa: ANN001, ARG002
                prompt = Path(prompt_file).read_text(encoding="utf-8")
                if observed_prompts is not None:
                    observed_prompts.append(prompt)
                prompt_allows_success = (
                    require_prompt_fragment is None or require_prompt_fragment in prompt
                )
                target_path = variables["TARGET_PATH"]
                bad_write = (
                    f"target.write_text({invalid_content!r})"
                    if invalid_content is not None
                    else "None"
                )
                script = (
                    "from pathlib import Path; "
                    f"counter = Path({str(counter)!r}); "
                    "n = len(counter.read_text()) if counter.exists() else 0; "
                    "counter.write_text('x' * (n + 1)); "
                    f"target = Path({target_path!r}); "
                    "target.parent.mkdir(parents=True, exist_ok=True); "
                    "target.write_text('---\\nstatus: ok\\n---\\n') "
                    f"if n >= {succeed_after} and {prompt_allows_success!r} else {bad_write}"
                )
                return [sys.executable, "-c", script]

            def prepare_env(self, env, merged_config):  # noqa: ANN001, ARG002
                return env

            def working_directory(self, merged_config):  # noqa: ANN001, ARG002
                return None

            def parse_result_event(self, line):  # noqa: ANN001, ARG002
                return None

            def check_auth(self):
                raise NotImplementedError

            def auth_info(self):
                return ""

        monkeypatch.setitem(ADAPTER_REGISTRY, "flaky-test", FlakyAdapter())

    def _run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        on_invalid: str,
        run_id: str,
        *,
        max_retries: int = 3,
        output_extra: str = "",
        succeed_after: int = 1,
        invalid_content: str | None = None,
        require_prompt_fragment: str | None = None,
    ):
        """Run the spec once. ``run_id`` also keys the scalar-admission pool, so two
        tests sharing one would contend for the same host slots."""
        repo_dir = tmp_path / "flaky-repo"
        process_dir = repo_dir / "flaky-process"
        process_dir.mkdir(parents=True)
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True, text=True)

        target = repo_dir / "runs" / run_id / "thing.md"
        counter = repo_dir / "counter.txt"
        spec = self._write_process(
            process_dir, on_invalid, max_retries=max_retries, output_extra=output_extra
        )
        observed_prompts: list[str] = []
        self._register_adapter(
            monkeypatch,
            counter,
            succeed_after=succeed_after,
            invalid_content=invalid_content,
            require_prompt_fragment=require_prompt_fragment,
            observed_prompts=observed_prompts,
        )

        result = CliRunner().invoke(
            app,
            [
                "run-process",
                str(spec),
                "--var",
                f"RUNS_DIR={repo_dir / 'runs'}",
                "--var",
                f"RUN_ID={run_id}",
                "--var",
                f"TARGET_PATH={target}",
            ],
        )
        status = read_status_at(_task_state_dir_for(repo_dir / "runs" / run_id, "write-thing"))
        calls = len(counter.read_text()) if counter.exists() else 0
        return result, status, calls, target, observed_prompts

    def test_repeat_keeps_a_content_retry_inside_the_same_iteration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        spec = self._write_process(tmp_path, "")
        spec.write_text(
            spec.read_text().replace(
                "prompt_prefix: write the thing",
                "repeat: {max_iterations: 2}\n      prompt_prefix: pass {{step.iteration}}",
            )
        )
        prompts: list[str] = []
        self._register_adapter(monkeypatch, tmp_path / "counter", observed_prompts=prompts)
        run = tmp_path / "runs" / "repeat-agent"
        result = CliRunner().invoke(
            app,
            [
                "run-process",
                str(spec),
                "--var",
                f"RUNS_DIR={run.parent}",
                "--var",
                f"RUN_ID={run.name}",
                "--var",
                f"TARGET_PATH={run / 'thing.md'}",
            ],
        )
        assert result.exit_code == 0, (result.output, result.exception)
        assert [prompt.splitlines()[0] for prompt in prompts] == ["pass 1", "pass 1", "pass 2"]
        history = read_attempt_history_at(_task_state_dir_for(run, "write-thing"))
        assert [record.disposition for record in history] == [
            AttemptDisposition.retryable,
            AttemptDisposition.succeeded,
            AttemptDisposition.succeeded,
        ]

    def test_missing_output_is_retried_and_the_second_attempt_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, status, calls, target, _prompts = self._run(
            tmp_path, monkeypatch, on_invalid="", run_id="retry-run"
        )

        assert result.exit_code == 0, result.stdout
        assert calls == 2, f"the adapter ran {calls}x; a missing output should be retried once"
        assert target.exists()
        assert status is not None
        assert status.state == "completed"
        assert status.attempt == 2, "the recovering attempt should be recorded, not hidden"
        history = read_attempt_history_at(_task_state_dir_for(target.parent, "write-thing"))
        assert [record.disposition for record in history] == [
            AttemptDisposition.retryable,
            AttemptDisposition.succeeded,
        ]

    def test_on_invalid_fail_makes_the_same_failure_terminal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, status, calls, _, _prompts = self._run(
            tmp_path,
            monkeypatch,
            on_invalid="on_invalid:\n  missing: fail",
            run_id="no-retry-run",
        )

        assert result.exit_code != 0
        assert calls == 1, f"the adapter ran {calls}x; `missing: fail` must not retry"
        assert status is not None
        assert status.state == "failed"
        assert status.attempt == 1

    def test_retries_stop_at_the_content_cap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, status, calls, target, _prompts = self._run(
            tmp_path,
            monkeypatch,
            on_invalid="",
            run_id="exhaust-run",
            max_retries=1,
            succeed_after=99,
        )

        assert result.exit_code != 0
        assert calls == 2, f"the adapter ran {calls}x; max_retries=1 allows exactly one retry"
        assert not target.exists()
        assert status is not None
        assert status.state == "failed"
        assert status.attempt == 2, "the exhausted attempt should be the one recorded"
        history = read_attempt_history_at(_task_state_dir_for(target.parent, "write-thing"))
        assert [record.disposition for record in history] == [
            AttemptDisposition.retryable,
            AttemptDisposition.retryable,
        ]

    def test_repair_saves_the_attempt_instead_of_burning_a_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A repairable frontmatter defect is fixed in place, with no second call.

        The adapter here never produces a clean artifact on its own, so this passes
        only if the repair pass actually ran before validation on the scalar path.
        """
        broken = "---\nrecord:\n  detail: Strong beat (Note: actually Q1 not Q2)\n---\nbody\n"
        result, status, calls, target, _prompts = self._run(
            tmp_path,
            monkeypatch,
            on_invalid="",
            run_id="repair-run",
            output_extra="format: frontmatter-md",
            succeed_after=99,
            invalid_content=broken,
        )

        assert result.exit_code == 0, result.stdout
        assert calls == 1, f"the adapter ran {calls}x; repair should save the first attempt"
        assert '"Strong beat (Note: actually Q1 not Q2)"' in target.read_text()
        assert status is not None
        assert status.state == "completed"
        assert status.attempt == 1

    def test_invalid_output_retry_tells_the_second_attempt_what_to_correct(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        feedback_header = "The prior attempt's declared output failed validation."
        result, status, calls, target, prompts = self._run(
            tmp_path,
            monkeypatch,
            on_invalid="",
            run_id="feedback-run",
            max_retries=1,
            require_prompt_fragment=feedback_header,
        )

        assert result.exit_code == 0, result.stdout
        assert calls == 2
        assert target.exists()
        assert status is not None
        assert status.state == "completed"
        assert feedback_header not in prompts[0]
        assert feedback_header in prompts[1]
        assert 'output: "main"' in prompts[1]
        assert 'kind: "missing"' in prompts[1]
        assert "path:" in prompts[1]
        prompt_files = sorted(
            (target.parent / ".logs" / "tasks" / "write-thing").glob("prompt-*.txt")
        )
        assert len(prompt_files) == 2
        assert sorted(feedback_header in path.read_text() for path in prompt_files) == [False, True]


class TestNonFanOutTransientRetry:
    """A non-fan-out agent step survives a transient failure the way a fan-out item does.

    `UND_ERR_BODY_TIMEOUT` means undici gave up waiting for the response body;
    the CLI can exit 1 having produced nothing. `run_parallel` retries exactly
    this. These tests pin both halves of the behavior, because a retry
    that cannot tell a body timeout from an exhausted quota is worse than none.
    """

    @staticmethod
    def _write_process(process_dir: Path) -> Path:
        body = textwrap.dedent("""\
            ---
            process:
              name: flaky-exit
              defaults:
                default_adapter: exit-test
                adapters:
                  exit-test:
                    type: exit-test
                retry:
                  max_retries: 3
                  initial_backoff_s: 0
              inputs:
                target_path: { param: TARGET_PATH, as: path }
              steps:
                - id: write-thing
                  mode: agent
                  prompt_prefix: write the thing
                  outputs:
                    main:
                      path: "{{TARGET_PATH}}"
                      kind: file
            ---
            """)
        spec = process_dir / "test.process.md"
        spec.write_text(body)
        return spec

    @staticmethod
    def _register_adapter(
        monkeypatch: pytest.MonkeyPatch,
        counter: Path,
        message: str,
        observed_prompts: list[str],
        timeout_attempts: int = 0,
    ) -> None:
        """An adapter whose initial attempts time out or exit before writing output."""

        class ExitAdapter:
            adapter_type = "exit-test"
            short_name = "exit-test"
            default_model = None

            def build_command(self, prompt_file, merged_config, variables):  # noqa: ANN001, ARG002
                observed_prompts.append(Path(prompt_file).read_text(encoding="utf-8"))
                target_path = variables["TARGET_PATH"]
                script = (
                    "import sys, time; from pathlib import Path; "
                    f"counter = Path({str(counter)!r}); "
                    "n = len(counter.read_text()) if counter.exists() else 0; "
                    "counter.write_text('x' * (n + 1)); "
                    f"time.sleep(30) if n < {timeout_attempts} else None; "
                    f"print({message!r}) or sys.exit(1) if n < 1 else None; "
                    f"target = Path({target_path!r}); "
                    "target.parent.mkdir(parents=True, exist_ok=True); "
                    "target.write_text('---\\nstatus: ok\\n---\\n')"
                )
                return [sys.executable, "-c", script]

            def prepare_env(self, env, merged_config):  # noqa: ANN001, ARG002
                return env

            def working_directory(self, merged_config):  # noqa: ANN001, ARG002
                return None

            def parse_result_event(self, line):  # noqa: ANN001, ARG002
                return None

            def check_auth(self):
                raise NotImplementedError

            def auth_info(self):
                return ""

        monkeypatch.setitem(ADAPTER_REGISTRY, "exit-test", ExitAdapter())

    def _run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        message: str,
        run_id: str,
        *,
        timeout_attempts: int = 0,
        max_retries: int = 3,
    ) -> tuple[Result, StatusRecord | None, int, Path, list[str]]:
        repo_dir = tmp_path / "exit-repo"
        process_dir = repo_dir / "exit-process"
        process_dir.mkdir(parents=True)
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True, text=True)

        target = repo_dir / "runs" / run_id / "thing.md"
        counter = repo_dir / "counter.txt"
        spec = self._write_process(process_dir)
        body = spec.read_text().replace("max_retries: 3", f"max_retries: {max_retries}")
        if timeout_attempts:
            body = body.replace(
                "type: exit-test", "type: exit-test\n        config:\n          timeout_s: 1"
            )
        spec.write_text(body)
        observed_prompts: list[str] = []
        self._register_adapter(monkeypatch, counter, message, observed_prompts, timeout_attempts)

        result = CliRunner().invoke(
            app,
            [
                "run-process",
                str(spec),
                "--var",
                f"RUNS_DIR={repo_dir / 'runs'}",
                "--var",
                f"RUN_ID={run_id}",
                "--var",
                f"TARGET_PATH={target}",
            ],
        )
        status = read_status_at(_task_state_dir_for(repo_dir / "runs" / run_id, "write-thing"))
        calls = len(counter.read_text()) if counter.exists() else 0
        return result, status, calls, target, observed_prompts

    @pytest.mark.parametrize(
        ("timeout_attempts", "max_retries", "expected_calls", "succeeds"),
        [(1, 1, 2, True), (2, 1, 2, False), (1, 0, 1, False)],
        ids=["retry-succeeds", "retry-exhausted", "retry-disabled"],
    )
    def test_subprocess_timeout_uses_the_retry_policy(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        timeout_attempts: int,
        max_retries: int,
        expected_calls: int,
        succeeds: bool,
    ) -> None:
        result, status, calls, target, prompts = self._run(
            tmp_path,
            monkeypatch,
            message="",
            run_id="subprocess-timeout-run",
            timeout_attempts=timeout_attempts,
            max_retries=max_retries,
        )

        assert (result.exit_code == 0) is succeeds, result.output
        assert calls == expected_calls
        assert target.exists() is succeeds
        assert status is not None
        assert status.state == ("completed" if succeeds else "failed")
        assert status.attempt == expected_calls
        history = read_attempt_history_at(_task_state_dir_for(target.parent, "write-thing"))
        timed_out = history[:-1] if succeeds else history
        assert len(timed_out) == min(timeout_attempts, expected_calls)
        assert all(record.disposition is AttemptDisposition.retryable for record in timed_out)
        assert all(record.failure_class == "timeout" for record in timed_out)
        assert all(record.error == "timeout after 1s" for record in timed_out)
        assert all(
            "The prior attempt's declared output failed validation." not in prompt
            for prompt in prompts
        )
        if succeeds:
            assert history[-1].disposition is AttemptDisposition.succeeded

    def test_a_body_timeout_is_retried_and_the_second_attempt_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, status, calls, target, prompts = self._run(
            tmp_path, monkeypatch, message="UND_ERR_BODY_TIMEOUT", run_id="transient-run"
        )

        assert result.exit_code == 0, result.stdout
        assert calls == 2, f"the adapter ran {calls}x; a body timeout should be retried once"
        assert target.exists()
        assert status is not None
        assert status.state == "completed"
        assert status.attempt == 2
        history = read_attempt_history_at(_task_state_dir_for(target.parent, "write-thing"))
        assert [record.disposition for record in history] == [
            AttemptDisposition.retryable,
            AttemptDisposition.succeeded,
        ]
        assert all(
            "The prior attempt's declared output failed validation." not in prompt
            for prompt in prompts
        )

    def test_an_exhausted_quota_is_not_retried(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result, status, calls, _, _prompts = self._run(
            tmp_path, monkeypatch, message="quota exceeded for this project", run_id="quota-run"
        )

        assert result.exit_code != 0
        assert calls == 1, f"the adapter ran {calls}x; an exhausted quota must not be retried"
        assert status is not None
        assert status.state == "failed"
        assert status.attempt == 1
        # The recorded error carries the log line, not a bare exit code: a bare
        # `exit code 1` says nothing about why the adapter stopped.
        assert "quota" in (status.error or "")


class TestRunOwnedPoolExecutionProfiles:
    """One run-owned RunPool serves every execution profile its agent leaves pin."""

    ADAPTER = "profile-lane-test"

    @classmethod
    def _register_adapter(cls, monkeypatch: pytest.MonkeyPatch) -> None:
        """An adapter whose process writes its execution profile to the prompt's ``OUTPUT_FILE``."""

        class ProfileLaneAdapter:
            adapter_type = cls.ADAPTER
            short_name = cls.ADAPTER
            default_model = None

            def build_command(self, prompt_file, merged_config, variables):  # noqa: ANN001, ARG002
                target = next(
                    line.removeprefix("OUTPUT_FILE=")
                    for line in Path(prompt_file).read_text(encoding="utf-8").splitlines()
                    if line.startswith("OUTPUT_FILE=")
                )
                profile = str(variables["EXECUTION_PROFILE"])
                script = (
                    "from pathlib import Path; "
                    f"target = Path({str(target)!r}); "
                    "target.parent.mkdir(parents=True, exist_ok=True); "
                    f"target.write_text({profile + chr(10)!r})"
                )
                return [sys.executable, "-c", script]

            def prepare_env(self, env, merged_config):  # noqa: ANN001, ARG002
                return env

            def working_directory(self, merged_config):  # noqa: ANN001, ARG002
                return None

            def parse_result_event(self, line):  # noqa: ANN001, ARG002
                return None

            def check_auth(self):
                raise NotImplementedError

            def auth_info(self):
                return ""

        monkeypatch.setitem(ADAPTER_REGISTRY, cls.ADAPTER, ProfileLaneAdapter())

    @classmethod
    def _write_repo_profiles(cls, repo_dir: Path, resources: dict[str, dict[str, object]]) -> None:
        path = repo_dir / ".metaproc" / "execution-profiles.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "profiles": {
                        name: {"adapter": cls.ADAPTER, "status": "tested", "resources": values}
                        for name, values in resources.items()
                    }
                }
            ),
            encoding="utf-8",
        )

    @staticmethod
    def _agent_step(step_id: str, profile: str | None, *, needs: str | None = None) -> str:
        lines = [
            f"- id: {step_id}",
            "  mode: agent",
            *([f"  execution_profile: {profile}"] if profile else []),
            f'  prompt_prefix: "OUTPUT_FILE={{{{run.dir}}}}/{step_id}.md"',
            *([f"  needs: [{needs}]"] if needs else []),
            "  outputs:",
            "    decision:",
            f'      path: "{{{{run.dir}}}}/{step_id}.md"',
            "      kind: file",
        ]
        return "".join(f"    {line}\n" for line in lines)

    @staticmethod
    def _repo(tmp_path: Path) -> tuple[Path, Path]:
        repo_dir = tmp_path / "repo"
        process_dir = repo_dir / "process"
        process_dir.mkdir(parents=True)
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
        return repo_dir, process_dir

    @staticmethod
    def _invoke(spec: Path, run_dir: Path, *options: str) -> Result:
        """Run ``spec`` into ``run_dir``, which sits outside the repository.

        Keeping the run tree out of the repository keeps these checks about the pool
        rather than about repository write-boundary snapshots.
        """
        return CliRunner().invoke(
            app,
            [
                "run-process",
                str(spec),
                "--var",
                f"RUNS_DIR={run_dir.parent}",
                "--var",
                f"RUN_ID={run_dir.name}",
                *options,
            ],
        )

    @pytest.mark.parametrize(
        (
            "run_limit",
            "step_limit",
            "profile_limit",
            "expected_per_step",
            "expected_total",
            "free_disk_gb",
        ),
        [
            (None, None, None, 1, 2, 50),
            (3, None, None, 3, 3, 50),
            (3, 2, None, 2, 3, 50),
            (3, None, 2, 2, 2, 50),
            pytest.param(None, None, None, 0, 0, 2, id="below-disk-floor"),
        ],
    )
    def test_mapped_agent_shared_pool_preserves_step_admission_limits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        run_limit: int | None,
        step_limit: int | None,
        profile_limit: int | None,
        expected_per_step: int,
        expected_total: int,
        free_disk_gb: int,
    ) -> None:
        # Exercise the real preflight with deterministic disk samples, independent
        # of the test host. The low-space case must refuse before any launch.
        monkeypatch.delenv("METAPROC_PREFLIGHT_MIN_DISK_GB", raising=False)
        monkeypatch.setattr(
            "metaproc.engine.preflight.shutil.disk_usage",
            lambda _path: MagicMock(
                total=100 * 1024**3,
                used=(100 - free_disk_gb) * 1024**3,
                free=free_disk_gb * 1024**3,
            ),
        )
        repo_dir, process_dir = self._repo(tmp_path)
        self._register_adapter(monkeypatch)
        resources: dict[str, object] = (
            {"max_concurrency_hint": profile_limit} if profile_limit is not None else {}
        )
        self._write_repo_profiles(repo_dir, {"fixture": resources})
        (process_dir / "roster.md").write_text(
            "---\nprogress:\n  items:\n    - item: alfa\n    - item: brvo\n    - item: charlie\n---\n",
            encoding="utf-8",
        )
        steps = []
        for step_id in ("first", "second"):
            steps.append(
                {
                    "id": step_id,
                    "mode": "agent",
                    "execution_profile": "fixture",
                    "prompt_prefix": f"OUTPUT_FILE={{{{run.dir}}}}/{step_id}/{{{{item}}}}.txt",
                    "outputs": {
                        "result": {
                            "path": f"{{{{run.dir}}}}/{step_id}/{{{{item}}}}.txt",
                            "kind": "file",
                        }
                    },
                    "for_each": {
                        "over": "deps.roster",
                        "bind": "item",
                        "bind_fields": ["item"],
                        "key": "{{item}}",
                        "batch_size": 1,
                        **({"max_concurrency": step_limit} if step_limit is not None else {}),
                    },
                }
            )
        spec = process_dir / "mapped.process.md"
        spec.write_text(
            "---\n"
            + json.dumps(
                {
                    "process": {
                        "name": "mapped-admission",
                        "deps": {"roster": {"path": "./roster.md", "as": "path"}},
                        "steps": steps,
                    }
                }
            )
            + "\n---\n",
            encoding="utf-8",
        )
        active = {"first": 0, "second": 0}
        peaks = dict(active)
        total_peak = 0
        original_launch = RunPool._launch_and_monitor

        async def measured_launch(pool: RunPool, config: Any, **kwargs: Any) -> Any:
            nonlocal total_peak
            step_id = config.metadata["shared"]["state_dir"].parent.name
            active[step_id] += 1
            peaks[step_id] = max(peaks[step_id], active[step_id])
            total_peak = max(total_peak, sum(active.values()))
            try:
                # Keep admitted provider-free processes overlapping long enough
                # for both sibling schedulers to fill their available slots.
                await asyncio.sleep(0.05)
                return await original_launch(pool, config, **kwargs)
            finally:
                active[step_id] -= 1

        async def no_host_slot(_pool: RunPool, _config: Any) -> None:
            return None

        monkeypatch.setattr(RunPool, "_launch_and_monitor", measured_launch)
        monkeypatch.setattr(RunPool, "_acquire_host_slot", no_host_slot)
        monkeypatch.setattr(run_parallel, "_POOL_FILL_POLL_INTERVAL_S", 0.01)
        options = ["--initial-concurrency", "3"]
        if run_limit is not None:
            options.extend(["--max-concurrency", str(run_limit)])
        result = self._invoke(spec, tmp_path / "runs" / "mapped-limits", *options)
        if expected_total == 0:
            assert result.exit_code != 0, result.output
            assert "Disk: 2.0 GB free — below 5.0 GB minimum" in result.output
            assert peaks == {"first": 0, "second": 0}
            assert total_peak == 0
            return
        assert result.exit_code == 0, result.output
        assert peaks == {"first": expected_per_step, "second": expected_per_step}
        assert total_peak == expected_total

    def test_mapped_composite_leaves_on_two_equal_profiles_share_one_pool(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_dir, process_dir = self._repo(tmp_path)
        self._register_adapter(monkeypatch)
        # Two spellings of one estimate: pool resources compare as resolved values.
        self._write_repo_profiles(
            repo_dir,
            {
                "judge-a": {"estimated_process_rss_mb": 250, "initial_memory_budget_fraction": 0.5},
                "judge-b": {"estimated_process_rss_bytes": 250 * 1024 * 1024},
            },
        )
        (process_dir / "child.process.md").write_text(
            "---\nprocess:\n  name: judge-pair\n  steps:\n"
            + self._agent_step("judge-a", "judge-a")
            + self._agent_step("judge-b", "judge-b")
            + "---\n",
            encoding="utf-8",
        )
        (process_dir / "parent.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: judge-each
                  deps:
                    roster:
                      path: "{{run.dir}}/roster.md"
                      as: path
                      produced_by: write-roster.roster
                    child:
                      path: ./child.process.md
                      as: path
                  steps:
                    - id: write-roster
                      mode: code
                      outputs:
                        roster:
                          path: "{{run.dir}}/roster.md"
                          kind: file
                          format: frontmatter-md
                      command: >-
                        /bin/sh -c 'mkdir -p "{{run.dir}}";
                        printf "%s\\n" "---" "progress:" "  schema: metaproc:ProgressSpec/0.1" "  process: judge-each" "  items:" "    - item: alfa" "    - item: brvo" "---" > "{{run.dir}}/roster.md"'
                    - id: judge-item
                      mode: composite
                      uses: deps.child
                      needs: [write-roster]
                      for_each:
                        over: deps.roster
                        bind: item
                        bind_fields: [item]
                        key: "{{item}}"
                ---
                """
            ),
            encoding="utf-8",
        )

        run_dir = tmp_path / "runs" / "two-lanes"
        result = self._invoke(process_dir / "parent.process.md", run_dir)

        assert result.exit_code == 0, result.output
        for item in ("alfa", "brvo"):
            for step_id in ("judge-a", "judge-b"):
                assert (run_dir / "judge-item" / item / f"{step_id}.md").is_file()
        status = read_yaml_file(run_dir / STATE_DIR / "runpool-status.yaml")
        lanes = {lane["lane_id"]: lane for lane in status["lanes"]}
        assert set(lanes) == {"judge-a", "judge-b"}
        assert all(lane["execution_profile"] == lane_id for lane_id, lane in lanes.items())
        assert all(lane["completed_count"] == 2 for lane in lanes.values())
        assert all(lane["failed_count"] == 0 for lane in lanes.values())
        assert status["concurrency_plan"]["execution_profile"] in lanes
        assert status["concurrency_plan"]["estimated_process_rss_bytes"] == 250 * 1024 * 1024
        rendered = CliRunner().invoke(app, ["pool", "status", str(run_dir)])
        assert rendered.exit_code == 0, rendered.output
        for lane_id in ("judge-a", "judge-b"):
            assert (
                f"  {lane_id} (profile={lane_id}): active=0, completed=2, failed=0, killed=0"
                in rendered.output
            )

    def test_a_profile_with_different_pool_resources_is_refused_by_name_and_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_dir, process_dir = self._repo(tmp_path)
        self._register_adapter(monkeypatch)
        self._write_repo_profiles(
            repo_dir,
            {
                "light": {"estimated_process_rss_mb": 250, "initial_memory_budget_fraction": 0.5},
                "heavy": {
                    "estimated_process_rss_mb": 1024,
                    "initial_memory_budget_fraction": 0.5,
                    "max_concurrency_hint": 20,
                },
            },
        )
        spec = process_dir / "mixed.process.md"
        spec.write_text(
            "---\nprocess:\n  name: mixed\n  steps:\n"
            + self._agent_step("first", "light")
            + self._agent_step("second", "heavy", needs="first")
            + "---\n",
            encoding="utf-8",
        )

        run_dir = tmp_path / "runs" / "mixed-lanes"
        result = self._invoke(spec, run_dir)

        assert result.exit_code != 0
        first = read_status_at(_task_state_dir_for(run_dir, "first"))
        assert first is not None and first.state == "completed", result.output
        assert (run_dir / "first.md").is_file()
        assert not (run_dir / "second.md").exists()
        steps = read_yaml_file(run_dir / STATE_DIR / "process-status.yaml")["steps"]
        assert steps["second"]["state"] == "failed", result.output
        error = steps["second"]["error"]
        light_rss, heavy_rss = 250 * 1024 * 1024, 1024 * 1024 * 1024
        assert "'heavy' cannot share the run-owned RunPool sized from 'light'" in error
        assert (
            f"estimated_process_rss_bytes {light_rss} for 'light', {heavy_rss} for 'heavy'" in error
        )
        assert "max_concurrency 200 for 'light', 20 for 'heavy'" in error
        assert "host_max_concurrency 200 for 'light', 20 for 'heavy'" in error
        assert "initial_memory_budget_fraction 0.5" not in error
        status = read_yaml_file(run_dir / STATE_DIR / "runpool-status.yaml")
        assert [lane["lane_id"] for lane in status["lanes"]] == ["light"]

    def test_a_composite_pin_runs_its_subtree_on_that_profile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_dir, process_dir = self._repo(tmp_path)
        self._register_adapter(monkeypatch)
        equal: dict[str, object] = {
            "estimated_process_rss_mb": 250,
            "initial_memory_budget_fraction": 0.5,
        }
        self._write_repo_profiles(repo_dir, {"run-a": equal, "pin-b": equal, "leaf-c": equal})
        (process_dir / "grandchild.process.md").write_text(
            "---\nprocess:\n  name: grandchild\n  steps:\n"
            + self._agent_step("grandchild-leaf", None)
            + "---\n",
            encoding="utf-8",
        )
        (process_dir / "child.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: pinned-child
                  deps:
                    grandchild:
                      path: ./grandchild.process.md
                      as: path
                  steps:
                    - id: record-profile
                      mode: code
                      command: >-
                        /bin/sh -c 'mkdir -p "{{run.dir}}";
                        printf "%s\\n" "{{run.execution_profile}}" > "{{run.dir}}/profile.txt"'
                      outputs:
                        profile:
                          path: "{{run.dir}}/profile.txt"
                          kind: file
                    - id: nested
                      mode: composite
                      uses: deps.grandchild
                """
            )
            + self._agent_step("child-leaf", None)
            + self._agent_step("pinned-leaf", "leaf-c")
            + "---\n",
            encoding="utf-8",
        )
        (process_dir / "parent.process.md").write_text(
            textwrap.dedent(
                """\
                ---
                process:
                  name: pinned-parent
                  deps:
                    roster:
                      path: "{{run.dir}}/roster.md"
                      as: path
                      produced_by: write-roster.roster
                    child:
                      path: ./child.process.md
                      as: path
                  steps:
                    - id: write-roster
                      mode: code
                      outputs:
                        roster:
                          path: "{{run.dir}}/roster.md"
                          kind: file
                          format: frontmatter-md
                      command: >-
                        /bin/sh -c 'mkdir -p "{{run.dir}}";
                        printf "%s\\n" "---" "progress:" "  schema: metaproc:ProgressSpec/0.1" "  process: pinned" "  items:" "    - batch: alfa" "---" > "{{run.dir}}/roster.md"'
                    - id: pinned
                      mode: composite
                      uses: deps.child
                      execution_profile: pin-b
                      needs: [write-roster]
                      for_each:
                        over: deps.roster
                        bind: batch
                        bind_fields: [batch]
                        key: "{{batch}}"
                """
            )
            + self._agent_step("root-leaf", None)
            + "---\n",
            encoding="utf-8",
        )

        run_dir = tmp_path / "runs" / "pinned-subtree"
        result = self._invoke(process_dir / "parent.process.md", run_dir, "--variant", "run-a")

        assert result.exit_code == 0, result.output
        child = run_dir / "pinned" / "alfa"
        served = {
            "root-leaf": run_dir / "root-leaf.md",
            "child-leaf": child / "child-leaf.md",
            "pinned-leaf": child / "pinned-leaf.md",
            "grandchild-leaf": child / "nested" / "grandchild-leaf.md",
        }
        assert {step: path.read_text().strip() for step, path in served.items()} == {
            "root-leaf": "run-a",
            "child-leaf": "pin-b",
            "pinned-leaf": "leaf-c",
            "grandchild-leaf": "pin-b",
        }
        assert (child / "profile.txt").read_text().strip() == "pin-b"
        status = read_yaml_file(run_dir / STATE_DIR / "runpool-status.yaml")
        lanes = {lane["lane_id"]: lane["completed_count"] for lane in status["lanes"]}
        assert lanes == {"run-a": 1, "pin-b": 2, "leaf-c": 1}
        assert not (child / STATE_DIR / "runpool-status.yaml").exists()

    @staticmethod
    def _launch_config_changes(run_dir: Path) -> list[list[dict[str, object]]]:
        """Return the ``changes`` of every ``launch_config_change`` event the run recorded."""
        path = run_dir / LOGS_DIR / "dispatch-config-changes.jsonl"
        if not path.is_file():
            return []
        events = [
            json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line
        ]
        return [event["changes"] for event in events if event["event"] == "launch_config_change"]

    @staticmethod
    def _resolved_profiles_change(old: list[str], new: list[str]) -> dict[str, object]:
        """The ``resolved_profiles`` change between two sets of this class's profiles."""

        def profiles(names: list[str]) -> list[dict[str, object]]:
            return [{"name": name, "adapter": "profile-lane-test"} for name in names]

        return {"field": "resolved_profiles", "diff": {"old": profiles(old), "new": profiles(new)}}

    def test_a_resume_reapplies_recorded_step_variants_and_records_a_different_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A step override is part of the run: a resume and `status` follow the recorded set,
        and a resume that passes a different set runs with it and records the change."""
        repo_dir, process_dir = self._repo(tmp_path)
        self._register_adapter(monkeypatch)
        same: dict[str, object] = {
            "estimated_process_rss_mb": 250,
            "initial_memory_budget_fraction": 0.5,
        }
        self._write_repo_profiles(repo_dir, {"run-a": same, "judge-b": same})
        spec = process_dir / "judged.process.md"
        spec.write_text(
            "---\nprocess:\n  name: judged\n  steps:\n"
            + self._agent_step("draft", None)
            + self._agent_step("judge", None, needs="draft")
            + "---\n",
            encoding="utf-8",
        )
        run_dir = tmp_path / "runs" / "judged-resume"

        launched = self._invoke(
            spec,
            run_dir,
            "--variant",
            "run-a",
            "--step-variant",
            "judge=judge-b",
            "--only",
            "draft",
        )
        assert launched.exit_code == 0, launched.output
        assert read_yaml_file(run_dir / STATE_DIR / "run-config.yaml")["step_variants"] == {
            "judge": "judge-b"
        }

        resumed = self._invoke(spec, run_dir, "--variant", "run-a")
        assert resumed.exit_code == 0, resumed.output
        assert (run_dir / "draft.md").read_text().strip() == "run-a"
        assert (run_dir / "judge.md").read_text().strip() == "judge-b"
        assert self._launch_config_changes(run_dir) == []
        plan = _load_plan_from_run(run_dir)
        assert plan is not None
        assert {step.step_id: step.execution_profile for step in plan.steps} == {
            "draft": "run-a",
            "judge": "judge-b",
        }

        changed = self._invoke(spec, run_dir, "--variant", "run-a", "--step-variant", "judge=run-a")
        assert changed.exit_code == 0, changed.output
        assert "Resume changes step_variants.judge: 'judge-b' -> 'run-a'" in changed.output
        # The plan no longer uses ``judge-b``, so its resolved profiles change with the set.
        assert self._launch_config_changes(run_dir) == [
            [
                self._resolved_profiles_change(["judge-b", "run-a"], ["run-a"]),
                {"field": "step_variants.judge", "diff": {"old": "judge-b", "new": "run-a"}},
            ]
        ]
        # The judge's profile is in its fingerprint, so it re-runs on the new one; the
        # draft's is not affected and it is reused.
        assert (run_dir / "judge.md").read_text(encoding="utf-8").strip() == "run-a"
        assert (run_dir / "draft.md").read_text(encoding="utf-8").strip() == "run-a"
        assert read_yaml_file(run_dir / STATE_DIR / "run-config.yaml")["step_variants"] == {
            "judge": "run-a"
        }
        plan = _load_plan_from_run(run_dir)
        assert plan is not None
        assert {step.step_id: step.execution_profile for step in plan.steps} == {
            "draft": "run-a",
            "judge": "run-a",
        }

    def test_a_resume_adopts_the_step_variants_a_run_recorded_none_of(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`--step-variant` shipped in v0.4.1 without a record, so a run from that
        version carries none. Repeating the flag on a resume records it as a change from
        no override, and later resumes compare against it."""
        repo_dir, process_dir = self._repo(tmp_path)
        self._register_adapter(monkeypatch)
        same: dict[str, object] = {
            "estimated_process_rss_mb": 250,
            "initial_memory_budget_fraction": 0.5,
        }
        self._write_repo_profiles(repo_dir, {"run-a": same, "judge-b": same})
        spec = process_dir / "judged.process.md"
        spec.write_text(
            "---\nprocess:\n  name: judged\n  steps:\n"
            + self._agent_step("draft", None)
            + self._agent_step("judge", None, needs="draft")
            + "---\n",
            encoding="utf-8",
        )
        run_dir = tmp_path / "runs" / "judged-unrecorded"

        launched = self._invoke(
            spec,
            run_dir,
            "--variant",
            "run-a",
            "--step-variant",
            "judge=judge-b",
            "--only",
            "draft",
        )
        assert launched.exit_code == 0, launched.output
        # What a v0.4.1 run leaves behind: the overrides took effect, nothing recorded them.
        config_path = run_dir / STATE_DIR / "run-config.yaml"
        config = read_yaml_file(config_path)
        del config["step_variants"]
        config_path.write_text(to_yaml_string(config), encoding="utf-8")

        resumed = self._invoke(
            spec, run_dir, "--variant", "run-a", "--step-variant", "judge=judge-b"
        )

        assert resumed.exit_code == 0, resumed.output
        assert (run_dir / "judge.md").read_text().strip() == "judge-b"
        assert self._launch_config_changes(run_dir) == [
            [{"field": "step_variants.judge", "diff": {"old": None, "new": "judge-b"}}]
        ]
        # Adopting rewrites the config, so every other field it carries must survive —
        # the resource snapshot the terminal finalizer reads from it above all.
        recorded = read_yaml_file(config_path)
        assert recorded["step_variants"] == {"judge": "judge-b"}
        assert set(recorded) == set(config) | {"step_variants"}
        assert {key: value for key, value in recorded.items() if key != "step_variants"} == config

        changed = self._invoke(spec, run_dir, "--variant", "run-a", "--step-variant", "judge=run-a")

        assert changed.exit_code == 0, changed.output
        assert self._launch_config_changes(run_dir)[-1] == [
            self._resolved_profiles_change(["judge-b", "run-a"], ["run-a"]),
            {"field": "step_variants.judge", "diff": {"old": "judge-b", "new": "run-a"}},
        ]
        assert read_yaml_file(config_path)["step_variants"] == {"judge": "run-a"}
