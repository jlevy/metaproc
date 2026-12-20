"""Integration test: metaproc kill CLI command."""

from __future__ import annotations

import json
import os
import platform
import signal
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import NoReturn
from unittest.mock import patch

import psutil
import pytest
from strif import atomic_output_file
from typer.testing import CliRunner

from metaproc.cli import app
from metaproc.io import process_liveness as pl
from metaproc.io import to_yaml_string
from metaproc.io.process_liveness import (
    local_boot_id,
    local_machine_id,
    local_pidns,
    local_timens,
)
from metaproc.osutils.memory_pressure import PressureLevel
from metaproc.paths import (
    ORCHESTRATOR_LEASE_FILE,
    POOL_KILL_SENTINEL_FILE,
    POOL_STATUS_FILE,
    STATE_DIR,
)
from metaproc.runpool.status import (
    PressureStatus,
    ProcessStatus,
    RunPoolStatus,
    write_status,
)

runner = CliRunner()


def _write_pool_status(run_dir: Path) -> RunPoolStatus:
    status = RunPoolStatus(
        pool_id="pool-integration-test",
        pid=os.getpid(),
        started_at="2026-04-06T14:00:00",
        updated_at="2026-04-06T14:05:00",
        backend="local",
        max_concurrency=10,
        current_concurrency=3,
        active_count=2,
        pending_count=5,
        completed_count=3,
        failed_count=0,
        killed_count=0,
        pressure=PressureStatus(
            level=PressureLevel.NORMAL,
            available_pct=60.0,
            swap_used_gb=1.0,
            total_memory_gb=32.0,
            source="test",
        ),
        processes=[
            ProcessStatus(
                pid=99991,
                backend="local",
                label="model-a / TICKER-1",
                started_at="2026-04-06T14:01:00",
                elapsed_s=240.0,
                status="running",
            ),
            ProcessStatus(
                pid=99992,
                backend="local",
                label="model-a / TICKER-2",
                started_at="2026-04-06T14:02:00",
                elapsed_s=180.0,
                status="running",
            ),
        ],
    )
    state_dir = run_dir / STATE_DIR
    state_dir.mkdir(parents=True, exist_ok=True)
    write_status(state_dir / POOL_STATUS_FILE, status)
    return status


def test_kill_cli_no_pool(tmp_path: Path) -> None:
    result = runner.invoke(app, ["kill", str(tmp_path)])
    assert result.exit_code == 1
    assert "No pool status file" in result.output


def test_kill_cli_orchestrator_only(tmp_path: Path) -> None:
    """Before a runpool exists, kill targets the local orchestrator lease owner.

    The lease is a v0.7.0 one, which records no process start, so its owner is signaled
    by PID; a stand-in process holds that PID.
    """
    lease_dir = tmp_path / STATE_DIR
    lease_dir.mkdir(parents=True)
    lease_path = lease_dir / ORCHESTRATOR_LEASE_FILE
    owner = subprocess.Popen(["sleep", "600"])
    try:
        data = {
            "owner_type": "local",
            "owner_host": os.uname().nodename,
            "owner_pid": owner.pid,
            "owner_token": "tok",
            "started_at": "2026-05-14T23:00:00",
            "last_heartbeat_at": "2026-05-14T23:00:00",
            "command_summary": "run-process test",
        }
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        result = runner.invoke(app, ["kill", str(tmp_path), "--format", "json"])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["scope"] == "orchestrator"
        assert payload["status"] == "terminated"
        assert payload["lease_cleared"] is True
        assert not lease_path.exists()
        assert owner.wait(timeout=5) == -signal.SIGTERM
    finally:
        if owner.poll() is None:
            owner.kill()
            owner.wait()


def test_kill_cli_refuses_mismatched_boot_id_and_recycled_pid(tmp_path: Path) -> None:
    """Kill must never signal a process across boot sessions or after PID recycling."""
    lease_dir = tmp_path / STATE_DIR
    lease_dir.mkdir(parents=True)
    lease_path = lease_dir / ORCHESTRATOR_LEASE_FILE

    # 1. Mismatched boot_id -> refused without calling os.kill.
    data: dict[str, object] = {
        "lease_schema": 2,
        "owner_type": "local",
        "owner_host": platform.node(),
        "owner_machine_id": local_machine_id(),
        "owner_boot_id": "different-boot-session",
        "owner_pidns": local_pidns(),
        "owner_timens": local_timens(),
        "owner_pid": os.getpid(),
        "owner_create_time": psutil.Process(os.getpid()).create_time(),
        "owner_token": "tok-boot",
        "started_at": "2026-05-14T23:00:00",
        "last_heartbeat_at": "2026-05-14T23:00:00",
    }
    with atomic_output_file(lease_path) as tmp:
        Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

    with patch("metaproc.commands.kill.signal_verified", return_value="killed") as mock_kill:
        result = runner.invoke(app, ["kill", str(tmp_path), "--format", "json"])
    assert result.exit_code == 1
    mock_kill.assert_not_called()
    assert json.loads(result.output)["status"] == "remote_orchestrator"
    assert lease_path.exists()

    # 2. Recycled PID (same host/boot/pidns, mismatched create_time) -> no signal, clears lease.
    data["owner_boot_id"] = local_boot_id()
    data["owner_create_time"] = psutil.Process(os.getpid()).create_time() - 60.0
    with atomic_output_file(lease_path) as tmp:
        Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

    with patch("metaproc.commands.kill.signal_verified", return_value="killed") as mock_kill:
        result = runner.invoke(app, ["kill", str(tmp_path), "--format", "json"])
    assert result.exit_code == 0
    mock_kill.assert_not_called()
    payload = json.loads(result.output)
    assert payload["status"] == "already_exited"
    assert payload["lease_cleared"] is True
    assert not lease_path.exists()


_LEASE_HOLDER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from metaproc.io import orchestrator_lease as ol
    ol.acquire_lease(Path(sys.argv[1]))
    print("HELD", flush=True)
    time.sleep(60)
    """
)


def _dead_owner_lease(run_dir: Path) -> Path:
    """Leave the lease of an orchestrator that was SIGKILLed, as an OOM kill or crash does."""
    owner = subprocess.Popen(
        [sys.executable, "-c", _LEASE_HOLDER, str(run_dir)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert owner.stdout is not None and owner.stdout.readline().strip() == "HELD"
    finally:
        owner.kill()  # SIGKILL: no finally block runs, so the lease stays behind
        owner.wait()
    lease_path = run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE
    assert lease_path.exists()
    return lease_path


def test_kill_cli_exits_zero_for_a_dead_owner(tmp_path: Path) -> None:
    """Review F1: an orchestrator that already exited is `already_exited`, and its lease cleared.

    The lease records a start, so the owner's identity cannot be verified once no process
    has the PID. That is not a process the record cannot describe (`unverified_owner`).
    """
    run_dir = tmp_path / "run"
    lease_path = _dead_owner_lease(run_dir)
    result = runner.invoke(app, ["kill", str(run_dir), "--format", "json"])
    payload = json.loads(result.output)
    assert payload["status"] == "already_exited", payload
    assert payload["lease_cleared"] is True
    assert result.exit_code == 0
    assert not lease_path.exists()


def test_kill_local_orchestrator_reports_a_dead_owner_as_already_exited(
    tmp_path: Path,
) -> None:
    """Review F1, at the function level: nothing is signaled, and the lease is cleared."""
    from metaproc.commands.kill import _kill_local_orchestrator  # noqa: PLC0415 -- unit test

    run_dir = tmp_path / "run"
    lease_path = _dead_owner_lease(run_dir)
    with patch("metaproc.commands.kill.signal_verified") as send_signal:
        result = _kill_local_orchestrator(run_dir, sig="SIGTERM", force=False)
    send_signal.assert_not_called()
    assert result is not None
    assert result["status"] == "already_exited", result
    assert result["lease_cleared"] is True
    assert not lease_path.exists()


def test_kill_keeps_unverified_owner_for_a_process_hidden_from_the_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review F1 with F2: a live process that ``/proc`` hides (``hidepid=2``) is not gone.

    Its start cannot be read and psutil cannot see it, but ``kill(pid, 0)`` reports
    ``EPERM``, so the lease stays and nothing is signaled without ``--force``.
    """
    from metaproc.commands.kill import _kill_local_orchestrator  # noqa: PLC0415 -- unit test

    run_dir = tmp_path / "run"
    lease_path = _dead_owner_lease(run_dir)

    class HiddenProcess:
        def __init__(self, pid: int) -> None:
            raise psutil.NoSuchProcess(pid)

    def eperm(_pid: int, _sig: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(psutil, "Process", HiddenProcess)
    monkeypatch.setattr(os, "kill", eperm)
    result = _kill_local_orchestrator(run_dir, sig="SIGTERM", force=False)
    assert result is not None
    assert result["status"] == "unverified_owner", result
    assert result["lease_cleared"] is False
    assert lease_path.exists()


def test_kill_cli_dead_pool(tmp_path: Path) -> None:
    status = RunPoolStatus(
        pool_id="pool-dead",
        pid=2_000_000_000,
        started_at="2026-04-06T14:00:00",
        updated_at="2026-04-06T14:05:00",
        backend="local",
        max_concurrency=10,
        current_concurrency=0,
        active_count=0,
        pending_count=0,
        completed_count=10,
        failed_count=0,
        killed_count=0,
        pressure=PressureStatus(
            level=PressureLevel.NORMAL,
            available_pct=60.0,
            swap_used_gb=1.0,
            total_memory_gb=32.0,
            source="test",
        ),
    )
    write_status(tmp_path / POOL_STATUS_FILE, status)

    result = runner.invoke(app, ["kill", str(tmp_path)])
    assert result.exit_code == 1
    assert "not running" in result.output


def test_kill_cli_json_output(tmp_path: Path) -> None:
    _write_pool_status(tmp_path)

    with (
        patch("metaproc.runpool.kill._judge_pool", return_value="verified"),
        patch("metaproc.runpool.kill._kill_with_escalation", return_value="killed"),
        patch("metaproc.runpool.kill.signal_verified", return_value="killed"),
        patch("metaproc.runpool.kill.judge_target", return_value="already_exited"),
    ):
        result = runner.invoke(app, ["kill", str(tmp_path), "--format", "json"])

    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["pool_id"] == "pool-integration-test"
    assert data["signal_sent"] == "SIGTERM"
    assert len(data["killed_processes"]) == 2

    # Sentinel file should have been written.
    assert (tmp_path / STATE_DIR / POOL_KILL_SENTINEL_FILE).exists()


def test_kill_cli_drain_mode(tmp_path: Path) -> None:
    _write_pool_status(tmp_path)

    with (
        patch("metaproc.runpool.kill._kill_with_escalation") as mock_kill,
        patch("metaproc.runpool.kill.signal_verified") as mock_signal,
    ):
        result = runner.invoke(app, ["kill", str(tmp_path), "--drain"])

    assert result.exit_code == 0
    mock_kill.assert_not_called()
    mock_signal.assert_not_called()
    assert "Drain mode" in result.output


def test_kill_local_orchestrator_handles_concurrent_removal_and_strict_v2_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from metaproc.commands.kill import _kill_local_orchestrator  # noqa: PLC0415 -- unit test

    # 1. A lease removed concurrently, after `.state` was opened, returns None cleanly.
    from metaproc.runpool.kill import RunDirectory  # noqa: PLC0415 -- unit test

    state_dir = tmp_path / STATE_DIR
    state_dir.mkdir(parents=True)
    lease_path = state_dir / ORCHESTRATOR_LEASE_FILE
    lease_path.write_text("owner_pid: 1\n", encoding="utf-8")
    original_read = RunDirectory.read

    def vanish(self: RunDirectory, name: str, *, in_state: bool = True) -> object:
        lease_path.unlink(missing_ok=True)
        return original_read(self, name, in_state=in_state)

    monkeypatch.setattr(RunDirectory, "read", vanish)
    assert _kill_local_orchestrator(tmp_path, sig="SIGTERM", force=False) is None
    monkeypatch.undo()

    # 2. Schema-v2 lease missing owner_boot_id refuses to signal (fails closed as remote).
    v2_missing_boot = {
        "lease_schema": 2,
        "owner_type": "local",
        "owner_host": platform.node(),
        "owner_boot_id": None,
        "owner_pidns": None,
        "owner_pid": os.getpid(),
        "owner_create_time": psutil.Process(os.getpid()).create_time(),
        "owner_token": "v2-no-boot",
    }
    with atomic_output_file(lease_path) as tmp:
        Path(tmp).write_text(to_yaml_string(v2_missing_boot), encoding="utf-8")
    with patch("metaproc.commands.kill.signal_verified", return_value="killed") as mock_kill:
        out = _kill_local_orchestrator(tmp_path, sig="SIGTERM", force=False)
    assert out is not None and out["status"] == "remote_orchestrator"
    mock_kill.assert_not_called()

    # 3. boot:<int> fallback tolerates +-1s jitter across Windows processes (signals local PID).
    # Simulates a platform without machine ids, PID namespaces, or time namespaces.
    v2_jitter = dict(v2_missing_boot, owner_boot_id="boot:1700000001")
    with atomic_output_file(lease_path) as tmp:
        Path(tmp).write_text(to_yaml_string(v2_jitter), encoding="utf-8")
    monkeypatch.setattr(pl, "_is_linux", lambda: False)
    monkeypatch.setattr(pl, "local_boot_id", lambda: "boot:1700000000")
    monkeypatch.setattr(pl, "local_machine_id", lambda: None)
    monkeypatch.setattr(pl, "local_pidns", lambda: None)
    monkeypatch.setattr(pl, "local_timens", lambda: None)
    with patch("metaproc.commands.kill.signal_verified", return_value="killed") as mock_kill:
        with patch("metaproc.commands.kill.is_local_pid_alive", return_value=False):
            out2 = _kill_local_orchestrator(tmp_path, sig="SIGTERM", force=False)
    assert out2 is not None and out2["status"] == "terminated"
    mock_kill.assert_called_once()

    # 4. Empty owner_host fails closed as remote_orchestrator even if local_host() is empty.
    empty_host = dict(v2_jitter, owner_host="")
    with atomic_output_file(lease_path) as tmp:
        Path(tmp).write_text(to_yaml_string(empty_host), encoding="utf-8")
    monkeypatch.setattr(pl, "local_host", lambda: "")
    with patch("metaproc.commands.kill.signal_verified", return_value="killed") as mock_kill:
        out3 = _kill_local_orchestrator(tmp_path, sig="SIGTERM", force=False)
    assert out3 is not None and out3["status"] == "remote_orchestrator"
    mock_kill.assert_not_called()

    # 5. signal_verified rejects non-positive and boolean PIDs without judging or signaling.
    from metaproc.runpool.kill import signal_verified  # noqa: PLC0415 -- PID safety test

    def judge() -> NoReturn:
        raise AssertionError("a bad PID must not be judged")

    with (
        patch("metaproc.runpool.kill.os.getpgid") as mock_getpgid,
        patch("metaproc.runpool.kill.os.killpg") as mock_killpg,
        patch("metaproc.runpool.kill.os.kill") as mock_os_kill,
    ):
        for bad_pid in (0, -1, -12345, True, False):
            assert signal_verified(bad_pid, signal.SIGTERM, judge, group=True) == "already_exited"
    mock_getpgid.assert_not_called()
    mock_killpg.assert_not_called()
    mock_os_kill.assert_not_called()
