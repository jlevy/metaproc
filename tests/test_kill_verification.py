"""`metaproc kill` signals only recorded processes it can verify (security review G).

- G1: the pool path verifies each PID from `runpool-status.yaml` (scope, PID and start)
  before signaling it, as the lease path does.
- G2: records reached through a symbolic link are refused, and so are records that a
  user other than the run directory's owner wrote, or that name another user's process,
  unless `--force` is given.
- G3: text read from records reaches the terminal with its control characters escaped.

The processes signaled here are stand-ins started by each test, never the test process.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from strif import atomic_output_file
from typer.testing import CliRunner

from metaproc.cli import app
from metaproc.io import to_yaml_string
from metaproc.io.process_liveness import (
    current_process_identity,
    is_local_pid_alive,
    local_boot_id,
    local_host,
    local_machine_id,
    local_pidns,
    local_timens,
    process_create_time,
    process_start_ticks,
)
from metaproc.osutils.memory_pressure import PressureLevel
from metaproc.paths import (
    ORCHESTRATOR_LEASE_FILE,
    POOL_KILL_SENTINEL_FILE,
    POOL_STATUS_FILE,
    STATE_DIR,
)
from metaproc.runpool.backend import PreparedLaunch
from metaproc.runpool.kill import judge_target
from metaproc.runpool.pool import ProcessConfig, RunPool, RunPoolConfig
from metaproc.runpool.status import (
    PoolOwner,
    PressureStatus,
    ProcessStatus,
    RunPoolStatus,
    read_status,
    write_status,
)

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="uses Linux process groups and /proc"
)

runner = CliRunner()
NOBODY = 65534


class StandIns:
    """Processes that hold the PIDs a status names: a pool and a group leader with a member."""

    def __init__(self, tmp_path: Path) -> None:
        self.pool = subprocess.Popen(["sleep", "600"])
        member_file = tmp_path / "member.pid"
        self.leader = subprocess.Popen(
            ["sh", "-c", f"sleep 600 & echo $! > {member_file}; wait"],
            start_new_session=True,
        )
        deadline = time.monotonic() + 10
        while not member_file.exists() or not member_file.read_text().strip():
            assert time.monotonic() < deadline, "the group member never started"
            time.sleep(0.02)
        self.member = int(member_file.read_text())

    def alive(self) -> dict[str, bool]:
        return {
            "pool": is_local_pid_alive(self.pool.pid),
            "leader": is_local_pid_alive(self.leader.pid),
            "member": is_local_pid_alive(self.member),
        }

    def stop(self) -> None:
        for proc in (self.pool, self.leader):
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        if is_local_pid_alive(self.member):
            os.kill(self.member, signal.SIGKILL)


@pytest.fixture
def stand_ins(tmp_path: Path) -> Iterator[StandIns]:
    procs = StandIns(tmp_path)
    try:
        yield procs
    finally:
        procs.stop()


def _owner_of(pid: int, **overrides: object) -> PoolOwner:
    fields: dict[str, object] = {
        "host": local_host(),
        "machine_id": local_machine_id(),
        "boot_id": local_boot_id(),
        "pidns": local_pidns(),
        "timens": local_timens(),
        "start_ticks": process_start_ticks(pid),
        "create_time": process_create_time(pid),
    }
    fields.update(overrides)
    return PoolOwner.model_validate(fields)


def _status(
    pool_pid: int,
    child_pid: int,
    *,
    owner: PoolOwner | None,
    child_start: tuple[int | None, float | None] = (None, None),
    pool_id: str = "pool-crashed-last-week",
) -> RunPoolStatus:
    return RunPoolStatus(
        pool_id=pool_id,
        pid=pool_pid,
        started_at="2026-12-13T14:00:00",
        updated_at="2026-12-13T14:05:00",
        backend="local",
        max_concurrency=4,
        current_concurrency=1,
        active_count=1,
        pending_count=0,
        completed_count=0,
        failed_count=0,
        killed_count=0,
        pressure=PressureStatus(
            level=PressureLevel.NORMAL,
            available_pct=60.0,
            swap_used_gb=0.0,
            total_memory_gb=32.0,
            source="test",
        ),
        processes=[
            ProcessStatus(
                pid=child_pid,
                backend="local",
                label="old-child",
                started_at="2026-12-13T14:01:00",
                elapsed_s=240.0,
                status="running",
                start_ticks=child_start[0],
                create_time=child_start[1],
            )
        ],
        owner=owner,
    )


def _write(run_dir: Path, status: RunPoolStatus) -> Path:
    path = run_dir / STATE_DIR / POOL_STATUS_FILE
    write_status(path, status)
    return path


def _kill(run_dir: Path, *args: str) -> tuple[int, dict[str, object] | None, str]:
    result = runner.invoke(app, ["kill", str(run_dir), "--format", "json", *args])
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        payload = None
    return result.exit_code, payload, result.output


def _child_statuses(payload: dict[str, object]) -> list[object]:
    children = payload["killed_processes"]
    assert isinstance(children, list)
    return [cast("dict[str, object]", child)["status"] for child in children]


def _child_start(pid: int) -> tuple[int | None, float | None]:
    return process_start_ticks(pid), process_create_time(pid)


# ── G1: the pool path verifies every PID before signaling it ─────────────


def test_kill_leaves_unrelated_processes_named_by_a_status_without_identity(
    tmp_path: Path, stand_ins: StandIns
) -> None:
    """Review G1's repro: a crashed pool's status names PIDs that unrelated processes hold.

    A status from an earlier release records no identity, so nothing can tell those
    processes from the pool's. They are reported, not signaled, and kill exits 1.
    """
    run_dir = tmp_path / "run"
    _write(run_dir, _status(stand_ins.pool.pid, stand_ins.leader.pid, owner=None))

    code, payload, output = _kill(run_dir)

    assert code == 1, output
    assert payload is not None
    assert _child_statuses(payload) == ["unverified_owner"]
    assert payload["pool_signal"] == "unverified_owner"
    assert payload["left_unsignaled"] is True
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}


def test_kill_force_still_signals_processes_it_cannot_verify(
    tmp_path: Path, stand_ins: StandIns
) -> None:
    """`--force` keeps its meaning: SIGKILL, also for a process that cannot be verified."""
    run_dir = tmp_path / "run"
    _write(run_dir, _status(stand_ins.pool.pid, stand_ins.leader.pid, owner=None))

    code, payload, output = _kill(run_dir, "--force")

    assert code == 0, output
    assert payload is not None
    assert _child_statuses(payload) == ["killed"]
    stand_ins.leader.wait(timeout=5)
    assert stand_ins.leader.returncode == -signal.SIGKILL
    deadline = time.monotonic() + 5
    while is_local_pid_alive(stand_ins.member) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not is_local_pid_alive(stand_ins.member)


def test_kill_signals_the_verified_pool_and_child_group(
    tmp_path: Path, stand_ins: StandIns
) -> None:
    run_dir = tmp_path / "run"
    _write(
        run_dir,
        _status(
            stand_ins.pool.pid,
            stand_ins.leader.pid,
            owner=_owner_of(stand_ins.pool.pid),
            child_start=_child_start(stand_ins.leader.pid),
        ),
    )

    code, payload, output = _kill(run_dir)

    assert code == 0, output
    assert payload is not None
    assert _child_statuses(payload) == ["killed"]
    assert payload["pool_signal"] == "signaled"
    assert payload["pool_alive_after"] is False
    assert stand_ins.leader.wait(timeout=5) == -signal.SIGTERM
    assert stand_ins.pool.wait(timeout=5) == -signal.SIGTERM
    deadline = time.monotonic() + 5
    while is_local_pid_alive(stand_ins.member) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not is_local_pid_alive(stand_ins.member), "the child's group was not signaled"
    assert (run_dir / STATE_DIR / POOL_KILL_SENTINEL_FILE).exists()


def test_kill_skips_a_child_pid_that_a_later_process_reuses(
    tmp_path: Path, stand_ins: StandIns
) -> None:
    run_dir = tmp_path / "run"
    ticks, created = _child_start(stand_ins.leader.pid)
    assert ticks is not None and created is not None
    _write(
        run_dir,
        _status(
            stand_ins.pool.pid,
            stand_ins.leader.pid,
            owner=_owner_of(stand_ins.pool.pid),
            child_start=(ticks - 1, created - 60.0),  # the recorded child started earlier
        ),
    )

    code, payload, output = _kill(run_dir)

    assert code == 0, output
    assert payload is not None
    assert _child_statuses(payload) == ["already_exited"]
    alive = stand_ins.alive()
    assert alive["leader"] and alive["member"]


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"start_ticks": "recorded-earlier"}, id="pool PID reused"),
        pytest.param({"boot_id": "00000000-0000-4000-8000-000000000000"}, id="another boot"),
        pytest.param({"host": "another-host.example"}, id="another host"),
    ],
)
def test_kill_signals_nothing_when_the_recorded_pool_is_not_this_process(
    tmp_path: Path, stand_ins: StandIns, overrides: dict[str, object]
) -> None:
    run_dir = tmp_path / "run"
    if overrides.get("start_ticks") == "recorded-earlier":
        ticks = process_start_ticks(stand_ins.pool.pid)
        assert ticks is not None
        overrides = {"start_ticks": ticks - 1, "create_time": None}
    _write(
        run_dir,
        _status(
            stand_ins.pool.pid,
            stand_ins.leader.pid,
            owner=_owner_of(stand_ins.pool.pid, **overrides),
            child_start=_child_start(stand_ins.leader.pid),
        ),
    )

    code, _payload, output = _kill(run_dir, "--force")

    assert code == 1, output
    assert "not running" in output or "different host" in output, output
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}
    assert not (run_dir / STATE_DIR / POOL_KILL_SENTINEL_FILE).exists()


# ── G2: links and other users' records ───────────────────────────────────


def test_kill_refuses_a_symlinked_state_dir(tmp_path: Path, stand_ins: StandIns) -> None:
    """Review G2's repro: `.state` links to another run, whose pool the drain would stop."""
    victim = tmp_path / "victim"
    _write(
        victim,
        _status(
            stand_ins.pool.pid,
            stand_ins.leader.pid,
            owner=_owner_of(stand_ins.pool.pid),
            child_start=_child_start(stand_ins.leader.pid),
        ),
    )
    attacker = tmp_path / "attacker"
    attacker.mkdir()
    write_status(
        attacker / POOL_STATUS_FILE,
        _status(stand_ins.pool.pid, stand_ins.leader.pid, owner=_owner_of(stand_ins.pool.pid)),
    )
    (attacker / STATE_DIR).symlink_to(victim / STATE_DIR)

    for args in (("--drain",), ()):
        code, _payload, output = _kill(attacker, *args)
        assert code == 1, output
        assert "symbolic link" in output, output
    assert not (victim / STATE_DIR / POOL_KILL_SENTINEL_FILE).exists()
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}


@pytest.mark.parametrize("name", [POOL_STATUS_FILE, ORCHESTRATOR_LEASE_FILE])
def test_kill_refuses_a_symlinked_record(tmp_path: Path, name: str) -> None:
    run_dir = tmp_path / "run"
    (run_dir / STATE_DIR).mkdir(parents=True)
    target = tmp_path / "elsewhere.yaml"
    target.write_text("owner_pid: 1\n", encoding="utf-8")
    (run_dir / STATE_DIR / name).symlink_to(target)

    code, _payload, output = _kill(run_dir)

    assert code == 1, output
    assert "symbolic link" in output, output
    assert target.read_text(encoding="utf-8") == "owner_pid: 1\n"


def test_kill_refuses_a_status_that_another_user_wrote(
    tmp_path: Path, stand_ins: StandIns, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    _write(
        run_dir,
        _status(
            stand_ins.pool.pid,
            stand_ins.leader.pid,
            owner=_owner_of(stand_ins.pool.pid),
            child_start=_child_start(stand_ins.leader.pid),
        ),
    )
    monkeypatch.setattr("metaproc.runpool.kill._owner_uid_of", lambda _st: os.getuid() + 1)

    code, _payload, output = _kill(run_dir)

    assert code == 1, output
    assert f"owned by uid {os.getuid() + 1}" in output, output
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}


def test_kill_does_not_signal_a_process_of_another_user(
    tmp_path: Path, stand_ins: StandIns, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    _write(
        run_dir,
        _status(
            stand_ins.pool.pid,
            stand_ins.leader.pid,
            owner=_owner_of(stand_ins.pool.pid),
            child_start=_child_start(stand_ins.leader.pid),
        ),
    )
    monkeypatch.setattr("metaproc.runpool.kill.process_real_uid", lambda _pid: os.getuid() + 1)

    code, payload, output = _kill(run_dir)

    assert code == 1, output
    assert payload is not None
    assert _child_statuses(payload) == ["foreign_owner"]
    assert payload["pool_signal"] == "foreign_owner"
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}


def _lease_naming(pid: int) -> dict[str, object]:
    return {
        "lease_schema": 2,
        "owner_type": "local",
        "owner_host": local_host(),
        "owner_machine_id": local_machine_id(),
        "owner_boot_id": local_boot_id(),
        "owner_pidns": local_pidns(),
        "owner_timens": local_timens(),
        "owner_pid": pid,
        "owner_create_time": process_create_time(pid),
        "owner_start_ticks": process_start_ticks(pid),
        "owner_token": "forged-token",
        "started_at": "2026-12-20T00:00:00",
        "last_heartbeat_at": "2026-12-20T00:00:00",
    }


def _write_lease(run_dir: Path, data: dict[str, object]) -> Path:
    path = run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_output_file(path) as tmp:
        Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")
    return path


def test_kill_does_not_signal_a_lease_owner_of_another_user(
    tmp_path: Path, stand_ins: StandIns, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    lease = _write_lease(run_dir, _lease_naming(stand_ins.pool.pid))
    monkeypatch.setattr("metaproc.commands.kill.process_real_uid", lambda _pid: os.getuid() + 1)

    code, payload, output = _kill(run_dir)

    assert code == 1, output
    assert payload is not None and payload["status"] == "foreign_owner", output
    assert payload["lease_cleared"] is False
    assert lease.exists()
    assert stand_ins.alive()["pool"]


requires_root = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() != 0, reason="needs root to write as another uid"
)


@requires_root
def test_kill_as_root_ignores_a_lease_forged_by_another_user(
    tmp_path: Path, stand_ins: StandIns
) -> None:
    """Review G2's repro: uid 65534 owns the run and a lease naming root's process."""
    run_dir = tmp_path / "run"
    lease = _write_lease(run_dir, _lease_naming(stand_ins.pool.pid))
    for path in (run_dir, run_dir / STATE_DIR, lease):
        os.chown(path, NOBODY, NOBODY)

    code, payload, output = _kill(run_dir)

    assert code == 1, output
    assert payload is not None and payload["status"] == "foreign_owner", output
    assert lease.exists()
    assert stand_ins.alive()["pool"]

    code, payload, output = _kill(run_dir, "--force")
    assert code == 0, output
    assert payload is not None and payload["status"] == "terminated", output
    assert stand_ins.pool.wait(timeout=5) == -signal.SIGKILL


@requires_root
def test_kill_as_root_refuses_a_lease_that_another_user_planted_in_the_run(
    tmp_path: Path, stand_ins: StandIns
) -> None:
    run_dir = tmp_path / "run"
    lease = _write_lease(run_dir, _lease_naming(stand_ins.pool.pid))
    os.chown(lease, NOBODY, NOBODY)

    code, _payload, output = _kill(run_dir)

    assert code == 1, output
    assert f"owned by uid {NOBODY}" in output, output
    assert lease.exists()
    assert stand_ins.alive()["pool"]


@requires_root
def test_kill_as_root_signals_nothing_from_a_pool_status_forged_by_another_user(
    tmp_path: Path, stand_ins: StandIns
) -> None:
    run_dir = tmp_path / "run"
    status = _write(
        run_dir,
        _status(
            stand_ins.pool.pid,
            stand_ins.leader.pid,
            owner=_owner_of(stand_ins.pool.pid),
            child_start=_child_start(stand_ins.leader.pid),
        ),
    )
    for path in (run_dir, run_dir / STATE_DIR, status):
        os.chown(path, NOBODY, NOBODY)

    code, payload, output = _kill(run_dir)

    assert code == 1, output
    assert payload is not None
    assert _child_statuses(payload) == ["foreign_owner"]
    assert payload["pool_signal"] == "foreign_owner"
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}


# ── G3: recorded text is escaped before it reaches the terminal ──────────


def test_kill_escapes_control_characters_from_a_lease(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    data = _lease_naming(os.getpid())
    data["owner_host"] = "\x1b]0;spoofed-title\x07\x1b[2Kok"
    _write_lease(run_dir, data)

    result = runner.invoke(app, ["kill", str(run_dir)])

    assert result.exit_code == 1  # another host: remote_orchestrator
    assert "\x1b" not in result.output and "\x07" not in result.output
    assert "\\x1b]0;spoofed-title\\x07\\x1b[2Kok" in result.output


def test_kill_escapes_control_characters_from_a_pool_status(
    tmp_path: Path, stand_ins: StandIns
) -> None:
    run_dir = tmp_path / "run"
    status = _status(
        stand_ins.pool.pid,
        stand_ins.leader.pid,
        owner=None,
        pool_id="pool-\x1b[2J\u202eevil",
    )
    status.processes[0].label = "label-\x1b]0;title\x07"
    _write(run_dir, status)

    result = runner.invoke(app, ["kill", str(run_dir)])

    assert result.exit_code == 1  # unverified_owner
    assert "\x1b" not in result.output and "\u202e" not in result.output
    assert "pool-\\x1b[2J\\u202eevil" in result.output
    assert "label-\\x1b]0;title\\x07" in result.output


def test_a_running_pool_records_identities_that_kill_can_verify(tmp_path: Path) -> None:
    """The pool records its own scope and start, and each child's start, at launch."""

    status_file = tmp_path / "state" / POOL_STATUS_FILE

    async def run() -> tuple[RunPoolStatus, str]:
        pool = RunPool(
            RunPoolConfig(
                max_concurrency=1,
                monitor_interval_s=0.1,
                pressure_check_interval_s=600.0,
                state_dir=tmp_path / "state",
                logs_dir=tmp_path / "logs",
            )
        )
        batch = asyncio.create_task(
            pool.submit_batch(
                [ProcessConfig(launch=PreparedLaunch(command=("sleep", "30")), label="sleeper")]
            )
        )
        try:
            deadline = time.monotonic() + 10
            while True:
                assert time.monotonic() < deadline, "the status never listed the child"
                if status_file.exists():
                    status = read_status(status_file)
                    if status.processes and status.processes[0].pid:
                        break
                await asyncio.sleep(0.05)
            child = status.processes[0]
            assert child.pid is not None
            verdict = judge_target(
                child.pid,
                scope_local=True,
                start_ticks=child.start_ticks,
                create_time=child.create_time,
                record_uid=os.getuid(),
                force=False,
            )
            os.kill(child.pid, signal.SIGKILL)
            await batch
            return status, verdict
        finally:
            await pool.shutdown()

    status, verdict_while_running = asyncio.run(run())
    assert verdict_while_running == "verified"
    me = current_process_identity()
    assert status.owner is not None
    assert (status.owner.host, status.owner.boot_id, status.owner.pidns) == (
        me.host,
        me.boot_id,
        me.pidns,
    )
    assert status.owner.start_ticks == me.start_ticks
    child = status.processes[0]
    assert child.start_ticks is not None and child.create_time is not None
    assert child.pid is not None
    # Once the child is gone, its record names no process.
    assert (
        judge_target(
            child.pid,
            scope_local=True,
            start_ticks=child.start_ticks,
            create_time=child.create_time,
            record_uid=os.getuid(),
            force=False,
        )
        == "already_exited"
    )
