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
import errno
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn, cast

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
from metaproc.runpool.kill import TargetVerdict, judge_target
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
        pytest.param({"boot_id": "00000000-0000-4000-8000-000000000000"}, id="another boot"),
        pytest.param({"host": "another-host.example"}, id="another host"),
    ],
)
def test_kill_signals_nothing_when_the_recorded_pool_is_not_this_process(
    tmp_path: Path, stand_ins: StandIns, overrides: dict[str, object]
) -> None:
    run_dir = tmp_path / "run"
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


def test_kill_never_signals_a_pool_pid_that_a_later_process_reuses(
    tmp_path: Path, stand_ins: StandIns
) -> None:
    """The recorded pool started before the process that holds its PID now.

    Without `--force` the pool is reported as not running and nothing is signaled. With
    it, the pool's verified children are stopped (review I7), and the process that
    reuses the pool's PID is still left alone.
    """
    run_dir = tmp_path / "run"
    ticks = process_start_ticks(stand_ins.pool.pid)
    assert ticks is not None
    _write(
        run_dir,
        _status(
            stand_ins.pool.pid,
            stand_ins.leader.pid,
            owner=_owner_of(stand_ins.pool.pid, start_ticks=ticks - 1, create_time=None),
            child_start=_child_start(stand_ins.leader.pid),
        ),
    )

    code, _payload, output = _kill(run_dir)

    assert code == 1, output
    assert "not running" in output, output
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}
    assert not (run_dir / STATE_DIR / POOL_KILL_SENTINEL_FILE).exists()

    code, payload, output = _kill(run_dir, "--force")

    assert code == 0, output
    assert payload is not None
    assert payload["pool_signal"] == "already_exited"
    assert _child_statuses(payload) == ["killed"]
    assert stand_ins.leader.wait(timeout=5) == -signal.SIGKILL
    assert stand_ins.alive()["pool"]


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


# ── Review I: the run directory itself, the lease clear, pinned signals ──


def _verified_pool_run(run_dir: Path, stand_ins: StandIns) -> None:
    _write(
        run_dir,
        _status(
            stand_ins.pool.pid,
            stand_ins.leader.pid,
            owner=_owner_of(stand_ins.pool.pid),
            child_start=_child_start(stand_ins.leader.pid),
        ),
    )


def _distrust_every_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every symbolic link look owned by another user, as a CI runner cannot chown."""
    monkeypatch.setattr("metaproc.runpool.kill.trusted_link_owners", frozenset)


@pytest.mark.parametrize("where", ["run directory", "directory above it"])
@pytest.mark.parametrize("variant", ["pool", "lease"])
def test_kill_refuses_a_run_reached_through_another_users_link(
    tmp_path: Path,
    stand_ins: StandIns,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
    where: str,
) -> None:
    """Review I1: whoever owns a link on the way to the run would choose which run is stopped."""
    victim = tmp_path / "victim" / "run"
    lease: Path | None = None
    if variant == "pool":
        _verified_pool_run(victim, stand_ins)
    else:
        lease = _write_lease(victim, _lease_naming(stand_ins.pool.pid))
    attacker = tmp_path / "attacker"
    attacker.mkdir()
    if where == "run directory":
        (attacker / "run").symlink_to(victim)
        named = attacker / "run"
    else:
        (attacker / "runs").symlink_to(victim.parent)
        named = attacker / "runs" / "run"
    _distrust_every_link(monkeypatch)

    code, payload, output = _kill(named)

    assert code == 1, output
    assert payload is not None and "symbolic link" in str(payload["error"]), output
    assert "Nothing was signaled" in str(payload["error"])
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}
    assert not (victim / STATE_DIR / POOL_KILL_SENTINEL_FILE).exists()
    if lease is not None:
        assert lease.exists()


def test_kill_follows_a_link_that_the_caller_owns(tmp_path: Path, stand_ins: StandIns) -> None:
    run_dir = tmp_path / "runs" / "2026-12-20"
    _verified_pool_run(run_dir, stand_ins)
    (tmp_path / "latest").symlink_to(Path("runs") / "2026-12-20")

    code, payload, output = _kill(tmp_path / "latest")

    assert code == 0, output
    assert payload is not None and _child_statuses(payload) == ["killed"]
    assert stand_ins.leader.wait(timeout=5) == -signal.SIGTERM
    assert (run_dir / STATE_DIR / POOL_KILL_SENTINEL_FILE).exists()


@requires_root
@pytest.mark.parametrize("variant", ["pool", "lease"])
def test_kill_as_root_refuses_a_link_that_another_user_planted(
    tmp_path: Path, stand_ins: StandIns, variant: str
) -> None:
    """Review I1's repro: uid 65534 links a path it owns to a root-owned run."""
    victim = tmp_path / "victim" / "run"
    lease: Path | None = None
    if variant == "pool":
        _verified_pool_run(victim, stand_ins)
    else:
        lease = _write_lease(victim, _lease_naming(stand_ins.pool.pid))
    attacker = tmp_path / "attacker"
    attacker.mkdir()
    os.chown(attacker, NOBODY, NOBODY)
    (attacker / "run").symlink_to(victim)
    os.lchown(attacker / "run", NOBODY, NOBODY)

    code, _payload, output = _kill(attacker / "run")

    assert code == 1, output
    assert f"owned by uid {NOBODY}" in output, output
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}
    assert not (victim / STATE_DIR / POOL_KILL_SENTINEL_FILE).exists()
    if lease is not None:
        assert lease.exists()


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def _swap_state_dir_for_a_link(run_dir: Path, target: Path) -> None:
    """Move the run's real `.state` aside and put a link to *target* in its place."""
    (run_dir / STATE_DIR).rename(run_dir / ".real-state")
    (run_dir / STATE_DIR).symlink_to(target)


@pytest.mark.parametrize("lock", ["by descriptor", "by path"])
@pytest.mark.parametrize("swap", ["before the lease lock", "under the lease lock"])
def test_kill_clears_only_the_lease_in_the_state_dir_it_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: str, lock: str
) -> None:
    """Review I2's deterministic repro: `.state` becomes a link to another run's `.state`.

    The attacker's lease names a dead PID and carries the victim's token, which any local
    user can read. Whenever the swap happens, the victim's lease is never removed. With
    the lock taken by path (the fallback where `/proc` is not available), the lock may be
    the victim's, but every lease file operation still goes through the opened `.state/`.
    """
    from metaproc.io import orchestrator_lease  # noqa: PLC0415 -- patched below
    from metaproc.runpool.kill import RunDirectory  # noqa: PLC0415 -- patched below

    victim_lease = _write_lease(
        tmp_path / "victim", {"lease_schema": 2, "owner_pid": 1, "owner_token": "victim-token"}
    )
    attacker = tmp_path / "attacker"
    forged = _lease_naming(_dead_pid())
    forged["owner_start_ticks"] = 12345
    forged["owner_create_time"] = None
    forged["owner_token"] = "victim-token"
    _write_lease(attacker, forged)

    lease_lock = orchestrator_lease._LeaseWriteLock  # pyright: ignore[reportPrivateUsage]
    original_enter = lease_lock.__enter__

    def racing_enter(self: object) -> object:
        if swap == "before the lease lock":
            _swap_state_dir_for_a_link(attacker, victim_lease.parent)
            return original_enter(self)  # pyright: ignore[reportArgumentType]
        entered = original_enter(self)  # pyright: ignore[reportArgumentType]
        _swap_state_dir_for_a_link(attacker, victim_lease.parent)
        return entered

    monkeypatch.setattr(lease_lock, "__enter__", racing_enter)
    if lock == "by path":
        original_handle = RunDirectory.state_dir_handle

        def by_path(self: RunDirectory) -> tuple[int, Path] | None:
            handle = original_handle(self)
            return None if handle is None else (handle[0], self.path / STATE_DIR)

        monkeypatch.setattr(RunDirectory, "state_dir_handle", by_path)

    code, payload, output = _kill(attacker)

    assert code == 0, output
    assert payload is not None and payload["status"] == "already_exited", output
    assert victim_lease.exists(), "the victim's lease was removed"
    assert not (attacker / ".real-state" / ORCHESTRATOR_LEASE_FILE).exists()
    # A lock taken by path and then moved is reported lost by xflock when it is released,
    # so the clear is not confirmed.
    lock_moved = lock == "by path" and swap == "under the lease lock"
    assert payload["lease_cleared"] is not lock_moved


def test_kill_never_clears_a_lease_without_a_token(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    data = _lease_naming(_dead_pid())
    data["owner_start_ticks"] = 12345
    data["owner_create_time"] = None
    del data["owner_token"]
    lease = _write_lease(run_dir, data)

    code, payload, output = _kill(run_dir)

    assert code == 0, output
    assert payload is not None and payload["status"] == "already_exited", output
    assert payload["lease_cleared"] is False
    assert lease.exists()


def _pidfd_signals_process_groups() -> bool:
    """Whether this kernel accepts `PIDFD_SIGNAL_PROCESS_GROUP` (Linux 6.9 and later)."""
    pidfd_open = getattr(os, "pidfd_open", None)
    if pidfd_open is None:
        return False
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        pidfd = pidfd_open(proc.pid)
        try:
            signal.pidfd_send_signal(pidfd, 0, None, 4)  # pyright: ignore[reportAttributeAccessIssue]
        except OSError:
            return False
        finally:
            os.close(pidfd)
        return True
    finally:
        proc.kill()
        proc.wait()


requires_pidfd_groups = pytest.mark.skipif(
    not _pidfd_signals_process_groups(), reason="needs PIDFD_SIGNAL_PROCESS_GROUP (Linux 6.9+)"
)


def _never_by_number(*_args: object) -> NoReturn:
    raise AssertionError("a verified group was signaled by number")


@requires_pidfd_groups
def test_kill_signals_a_child_group_through_its_pidfd(
    tmp_path: Path, stand_ins: StandIns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review I3: the child's group is signaled through the pidfd that pinned its leader."""
    run_dir = tmp_path / "run"
    _verified_pool_run(run_dir, stand_ins)
    monkeypatch.setattr("metaproc.runpool.kill.os.killpg", _never_by_number)

    code, payload, output = _kill(run_dir)

    assert code == 0, output
    assert payload is not None and _child_statuses(payload) == ["killed"]
    assert stand_ins.leader.wait(timeout=5) == -signal.SIGTERM
    deadline = time.monotonic() + 5
    while is_local_pid_alive(stand_ins.member) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not is_local_pid_alive(stand_ins.member), "the child's group was not signaled"


@requires_pidfd_groups
def test_a_group_whose_leader_exited_after_verification_is_not_signaled_by_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review I3: between the check and the signal, the verified group ends and its number
    is taken by a new session leader (simulated with `getpgid`). Nothing is signaled."""
    from metaproc.runpool.kill import signal_verified  # noqa: PLC0415 -- unit test

    leader = subprocess.Popen(["sleep", "600"], start_new_session=True)
    signaled_by_number: list[int] = []

    def judge() -> TargetVerdict:
        leader.kill()
        leader.wait()
        return "verified"

    monkeypatch.setattr("metaproc.runpool.kill.os.getpgid", lambda pid: pid)
    monkeypatch.setattr(
        "metaproc.runpool.kill.os.killpg", lambda pid, _sig: signaled_by_number.append(pid)
    )
    try:
        assert signal_verified(leader.pid, signal.SIGTERM, judge, group=True) == "already_exited"
        assert signaled_by_number == []
    finally:
        if leader.poll() is None:
            leader.kill()
            leader.wait()


def test_a_group_is_signaled_by_number_where_the_kernel_lacks_the_pidfd_flag(
    stand_ins: StandIns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documented fallback for kernels before 6.9, which reject the flag with EINVAL."""
    from metaproc.runpool.kill import signal_verified  # noqa: PLC0415 -- unit test

    real = signal.pidfd_send_signal  # pyright: ignore[reportAttributeAccessIssue]

    def old_kernel(pidfd: int, sig: int, siginfo: None = None, flags: int = 0) -> None:
        if flags:
            raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))
        real(pidfd, sig, siginfo, flags)

    monkeypatch.setattr("metaproc.runpool.kill.signal.pidfd_send_signal", old_kernel)

    status = signal_verified(stand_ins.leader.pid, signal.SIGTERM, lambda: "verified", group=True)

    assert status == "killed"
    assert stand_ins.leader.wait(timeout=5) == -signal.SIGTERM
    deadline = time.monotonic() + 5
    while is_local_pid_alive(stand_ins.member) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not is_local_pid_alive(stand_ins.member)


def test_kill_signals_the_lease_owner_through_its_pidfd(
    tmp_path: Path, stand_ins: StandIns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review I3: the verified lease owner is pinned and signaled through a pidfd."""
    run_dir = tmp_path / "run"
    lease = _write_lease(run_dir, _lease_naming(stand_ins.pool.pid))
    real_kill = os.kill

    def kill(pid: int, sig: int) -> None:
        if pid == stand_ins.pool.pid and sig != 0:
            raise AssertionError("the lease owner was signaled by number")
        real_kill(pid, sig)

    monkeypatch.setattr(os, "kill", kill)

    code, payload, output = _kill(run_dir)

    assert code == 0, output
    assert payload is not None and payload["status"] == "terminated", output
    assert stand_ins.pool.wait(timeout=5) == -signal.SIGTERM
    assert payload["lease_cleared"] is True
    assert not lease.exists()


def test_kill_counts_only_the_processes_it_signaled(tmp_path: Path, stand_ins: StandIns) -> None:
    """Review I4: an old-release status signals nothing, so the summary must not say it did."""
    run_dir = tmp_path / "run"
    _write(run_dir, _status(stand_ins.pool.pid, stand_ins.leader.pid, owner=None))

    result = runner.invoke(app, ["kill", str(run_dir)])

    assert result.exit_code == 1, result.output
    assert "Signaled 0 of 1 processes (SIGTERM)" in result.output, result.output
    assert "Killed:" not in result.output


def test_kill_exits_1_when_a_signal_is_denied(
    tmp_path: Path, stand_ins: StandIns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review I4: `permission_denied` exits 1 on the pool path, as it does on the lease path."""
    run_dir = tmp_path / "run"
    _verified_pool_run(run_dir, stand_ins)
    monkeypatch.setattr(
        "metaproc.runpool.kill.signal_verified", lambda *_a, **_k: "permission_denied"
    )

    code, payload, output = _kill(run_dir, "--force")

    assert code == 1, output
    assert payload is not None and payload["permission_denied"] is True
    assert _child_statuses(payload) == ["permission_denied"]


@pytest.mark.parametrize("pid", [2**31, 2**40])
@pytest.mark.parametrize("named", ["pool", "child"])
def test_kill_reports_an_out_of_range_pid_without_writing_anything(
    tmp_path: Path, stand_ins: StandIns, named: str, pid: int
) -> None:
    """Review I6: no traceback, a JSON error, and no sentinel."""
    run_dir = tmp_path / "run"
    status = _status(
        pid if named == "pool" else stand_ins.pool.pid,
        pid if named == "child" else stand_ins.leader.pid,
        owner=None,
    )
    _write(run_dir, status)

    for args in ((), ("--force",)):
        code, payload, output = _kill(run_dir, *args)
        assert code == 1, output
        assert payload is not None, output
        assert f"names PID {pid}, which is out of range" in str(payload["error"])
    assert not (run_dir / STATE_DIR / POOL_KILL_SENTINEL_FILE).exists()
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}


def test_kill_reports_a_lease_with_an_out_of_range_pid(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    data = _lease_naming(os.getpid())
    data["owner_pid"] = 2**31
    lease = _write_lease(run_dir, data)

    code, payload, output = _kill(run_dir, "--force")

    assert code == 1, output
    assert payload is not None and payload["status"] == "missing_owner_pid", output
    assert "out of range" in str(payload["message"])
    assert lease.exists()


def test_kill_reports_a_state_dir_it_cannot_write(
    tmp_path: Path, stand_ins: StandIns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review I6: a caller who cannot write `.state/` gets an error, in JSON too."""
    from metaproc.runpool.kill import RunDirectory  # noqa: PLC0415 -- patched below

    run_dir = tmp_path / "run"
    _verified_pool_run(run_dir, stand_ins)

    def denied(self: RunDirectory, name: str, content: str) -> Path:
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(self.path / name))

    monkeypatch.setattr(RunDirectory, "write_state_file", denied)

    code, payload, output = _kill(run_dir)

    assert code == 1, output
    assert payload is not None, output
    assert "Cannot write the kill sentinel" in str(payload["error"])
    assert "Nothing was signaled" in str(payload["error"])
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}


def test_kill_reports_a_run_directory_it_cannot_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(_run_dir: Path) -> int:
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(tmp_path))

    monkeypatch.setattr("metaproc.runpool.kill.open_run_dir", denied)

    code, payload, output = _kill(tmp_path)

    assert code == 1, output
    assert payload is not None and str(payload["error"]).startswith("Permission denied"), output


def test_kill_force_stops_the_verified_children_of_a_dead_pool(
    tmp_path: Path, stand_ins: StandIns
) -> None:
    """Review I7: children run in their own sessions, so they outlive a SIGKILLed pool."""
    run_dir = tmp_path / "run"
    _verified_pool_run(run_dir, stand_ins)
    stand_ins.pool.kill()
    stand_ins.pool.wait()

    code, _payload, output = _kill(run_dir)

    assert code == 1, output
    assert "is not running; its status lists 1 running processes" in output, output
    assert "--force" in output
    alive = stand_ins.alive()
    assert alive["leader"] and alive["member"]

    code, payload, output = _kill(run_dir, "--force")

    assert code == 0, output
    assert payload is not None
    assert payload["pool_signal"] == "already_exited"
    assert _child_statuses(payload) == ["killed"]
    assert stand_ins.leader.wait(timeout=5) == -signal.SIGKILL
    deadline = time.monotonic() + 5
    while is_local_pid_alive(stand_ins.member) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not is_local_pid_alive(stand_ins.member)


def test_kill_force_leaves_the_children_of_a_dead_pool_from_an_earlier_release(
    tmp_path: Path, stand_ins: StandIns
) -> None:
    """A status without the pool's scope cannot vouch for its children's PIDs."""
    run_dir = tmp_path / "run"
    _write(run_dir, _status(_dead_pid(), stand_ins.leader.pid, owner=None))

    code, _payload, output = _kill(run_dir, "--force")

    assert code == 1, output
    assert "not running" in output, output
    assert stand_ins.alive()["leader"] and stand_ins.alive()["member"]


# ── Review J: one lookup per link, dead pools, the lease lock, malformed records ──


def _swap_after_the_links_owner_is_read(
    monkeypatch: pytest.MonkeyPatch, link: Path, replacement: Path
) -> list[str]:
    """Replace *link* with *replacement* right after the walk first reads *link*'s owner.

    The walk reads a link's owner with `fstat` on a descriptor of the link (with O_PATH)
    or with `lstat` by name (without it). Whichever comes first, the swap follows it, so
    a target read by name afterwards is *replacement*'s.
    """
    swaps: list[str] = []
    real_stat, real_fstat = os.stat, os.fstat

    def swap_once(result: os.stat_result) -> os.stat_result:
        if not swaps and stat_is_link(result) and os.path.lexists(link):
            os.replace(replacement, link)
            swaps.append(str(link))
        return result

    def stat_is_link(result: os.stat_result) -> bool:
        import stat as stat_mod  # noqa: PLC0415 -- local to the hook

        return stat_mod.S_ISLNK(result.st_mode)

    def stat_hook(path: object, *args: object, **kwargs: object) -> os.stat_result:
        result = real_stat(path, *args, **kwargs)  # pyright: ignore[reportArgumentType, reportCallIssue]
        if kwargs.get("follow_symlinks") is False and path == link.name:
            return swap_once(result)
        return result

    def fstat_hook(fd: int) -> os.stat_result:
        return swap_once(real_fstat(fd))

    monkeypatch.setattr("metaproc.runpool.kill.os.stat", stat_hook)
    monkeypatch.setattr("metaproc.runpool.kill.os.fstat", fstat_hook)
    return swaps


requires_o_path = pytest.mark.skipif(
    not hasattr(os, "O_PATH"), reason="reads a link through O_PATH (Linux)"
)


@requires_o_path
def test_a_links_owner_and_target_come_from_the_same_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review J1: a rename between the owner check and the target read changes nothing.

    `current` is swapped for another link right after its owner is read. The walk must
    follow the link whose owner it checked, not the one that replaced it.
    """
    from metaproc.runpool.kill import open_run_dir  # noqa: PLC0415 -- unit test

    checked = tmp_path / "runs" / "mine"
    other = tmp_path / "runs" / "theirs"
    checked.mkdir(parents=True)
    other.mkdir()
    (tmp_path / "current").symlink_to(Path("runs") / "mine")
    (tmp_path / "current.swapped").symlink_to(Path("runs") / "theirs")
    swaps = _swap_after_the_links_owner_is_read(
        monkeypatch, tmp_path / "current", tmp_path / "current.swapped"
    )

    fd = open_run_dir(tmp_path / "current")
    try:
        opened = os.fstat(fd)
    finally:
        os.close(fd)

    assert swaps, "the hook never swapped the link"
    assert (opened.st_dev, opened.st_ino) == (checked.stat().st_dev, checked.stat().st_ino)


def test_the_walk_without_o_path_still_judges_links_by_their_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where O_PATH is missing (macOS), links are still followed or refused by owner."""
    from metaproc.runpool.kill import (  # noqa: PLC0415 -- unit test
        UntrustedRunRecordError,
        open_run_dir,
    )

    run_dir = tmp_path / "runs" / "2026-12-20"
    run_dir.mkdir(parents=True)
    (tmp_path / "latest").symlink_to(Path("runs") / "2026-12-20")
    monkeypatch.setattr("metaproc.runpool.kill._O_PATH", 0)

    fd = open_run_dir(tmp_path / "latest")
    try:
        assert os.fstat(fd).st_ino == run_dir.stat().st_ino
    finally:
        os.close(fd)

    _distrust_every_link(monkeypatch)
    with pytest.raises(UntrustedRunRecordError, match="symbolic link"):
        open_run_dir(tmp_path / "latest")


@requires_root
@requires_o_path
def test_kill_as_root_follows_the_link_it_checked_when_another_user_swaps_it(
    tmp_path: Path, stand_ins: StandIns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review J1's deterministic repro: root's link sits in a directory uid 65534 owns.

    uid 65534 swaps its own link to root's run in for root's link right after the walk
    reads the owner. Root's run must be left alone.
    """
    victim = tmp_path / "victim" / "run"
    _verified_pool_run(victim, stand_ins)
    shared = tmp_path / "shared"
    (shared / "myrun").mkdir(parents=True)
    os.chown(shared, NOBODY, NOBODY)
    (shared / "current").symlink_to("myrun")  # root's link
    (shared / "current.evil").symlink_to(victim)
    os.lchown(shared / "current.evil", NOBODY, NOBODY)
    swaps = _swap_after_the_links_owner_is_read(
        monkeypatch, shared / "current", shared / "current.evil"
    )

    code, _payload, output = _kill(shared / "current")

    assert swaps, "the hook never swapped the link"
    assert code == 1, output
    # The pool walk opens `myrun`, which has no status; the lease walk then finds
    # uid 65534's link in place and refuses it.
    assert f"owned by uid {NOBODY}" in output, output
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}
    assert not (victim / STATE_DIR / POOL_KILL_SENTINEL_FILE).exists()


def test_kill_force_leaves_a_worker_of_a_dead_pool_that_has_no_recorded_start(
    tmp_path: Path, stand_ins: StandIns
) -> None:
    """Review J3: with the pool gone, `--force` signals only a worker whose start matches.

    The worker's start was not recorded, so nothing vouches for its PID. It is reported
    as `unverified_owner`, its group is left alone, and the command exits 1.
    """
    run_dir = tmp_path / "run"
    _write(
        run_dir,
        _status(
            stand_ins.pool.pid,
            stand_ins.leader.pid,
            owner=_owner_of(stand_ins.pool.pid),
            child_start=(None, None),
        ),
    )
    stand_ins.pool.kill()
    stand_ins.pool.wait()

    code, _payload, output = _kill(run_dir)
    assert code == 1, output
    assert "Rerun with --force to stop those that can still be verified" in output, output

    code, payload, output = _kill(run_dir, "--force")

    assert code == 1, output
    assert payload is not None
    assert payload["pool_signal"] == "already_exited"
    assert payload["pool_gone"] is True
    assert payload["left_unsignaled"] is True
    assert _child_statuses(payload) == ["unverified_owner"]
    alive = stand_ins.alive()
    assert alive["leader"] and alive["member"]

    result = runner.invoke(app, ["kill", str(run_dir), "--force"])
    assert result.exit_code == 1, result.output
    assert "The pool process is gone, so --force signaled only" in result.output
    assert "rerun with --force" not in result.output


def test_kill_reports_a_lease_it_could_not_clear_by_the_runs_own_lock_path(
    tmp_path: Path, stand_ins: StandIns, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review J4: the lease lock is held while `kill` stops the lease owner.

    The owner is stopped and the result is still printed, with `lease_cleared: false`
    and a `lease_error` that names `<run>/.state/...`, not the `/proc/self/fd` alias.
    """
    from metaproc.io import orchestrator_lease  # noqa: PLC0415 -- patched below

    run_dir = tmp_path / "run"
    lease = _write_lease(run_dir, _lease_naming(stand_ins.pool.pid))
    monkeypatch.setattr(orchestrator_lease, "LEASE_LOCK_TIMEOUT_S", 0.3)
    lease_lock = orchestrator_lease._LeaseWriteLock  # pyright: ignore[reportPrivateUsage]

    with lease_lock(run_dir):
        code, payload, output = _kill(run_dir)

    assert code == 0, output
    assert payload is not None, output
    assert payload["status"] == "terminated"
    assert stand_ins.pool.wait(timeout=5) == -signal.SIGTERM
    assert payload["lease_cleared"] is False
    lease_error = str(payload["lease_error"])
    assert str(run_dir / STATE_DIR / "orchestrator-lease.lock") in lease_error, lease_error
    assert "/proc/self/fd" not in output
    assert "Could not confirm that its lease was cleared" in str(payload["message"])
    assert lease.exists()


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX uid ownership check")
def test_kill_refuses_xflock_when_state_dir_belongs_to_another_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C5: kill reports lease_error instead of running xflock inside another user's .state/."""
    run_dir = tmp_path / "run"
    data = _lease_naming(_dead_pid())
    data["owner_start_ticks"] = 12345
    data["owner_create_time"] = None
    lease = _write_lease(run_dir, data)

    real_fstat = os.fstat

    class _OtherUidStat:
        def __init__(self, st: os.stat_result) -> None:
            self._st = st
            self.st_uid = os.geteuid() + 1

        def __getattr__(self, name: str) -> object:
            return getattr(self._st, name)

    monkeypatch.setattr(
        "metaproc.io.orchestrator_lease.os.fstat", lambda fd: _OtherUidStat(real_fstat(fd))
    )

    code, payload, output = _kill(run_dir)

    assert code == 0, output
    assert payload is not None and payload["status"] == "already_exited", output
    assert payload["lease_cleared"] is False
    assert "refusing to acquire lease lock" in str(payload["lease_error"])
    assert not (run_dir / STATE_DIR / ".orchestrator-lease.lock.locktmp").exists()
    assert lease.exists()


def _status_text(pool_pid: int, child_pid: int, **changes: object) -> str:
    data = _status(pool_pid, child_pid, owner=None).model_dump(mode="json")
    data.update(changes)
    return to_yaml_string(data)


@pytest.mark.parametrize(
    ("record", "content"),
    [
        pytest.param(POOL_STATUS_FILE, b"pool_id: [unclosed\n", id="status: invalid YAML"),
        pytest.param(POOL_STATUS_FILE, b"- 1\n- 2\n", id="status: a list"),
        pytest.param(POOL_STATUS_FILE, None, id="status: pid is text"),
        pytest.param(POOL_STATUS_FILE, b"pool_id: \xff\xfe\n", id="status: not UTF-8"),
        pytest.param(ORCHESTRATOR_LEASE_FILE, b"owner_pid: [unclosed\n", id="lease: invalid YAML"),
    ],
)
def test_kill_reports_a_malformed_record_without_a_traceback(
    tmp_path: Path, stand_ins: StandIns, record: str, content: bytes | None
) -> None:
    """Review J5: each record is reported as an error, in JSON too, and nothing is signaled."""
    run_dir = tmp_path / "run"
    (run_dir / STATE_DIR).mkdir(parents=True)
    if content is None:
        content = _status_text(stand_ins.pool.pid, stand_ins.leader.pid, pid="pool").encode()
    (run_dir / STATE_DIR / record).write_bytes(content)

    for args in ((), ("--force",)):
        result = runner.invoke(app, ["kill", str(run_dir), "--format", "json", *args])
        assert result.exit_code == 1, result.output
        assert isinstance(result.exception, SystemExit), result.exception
        payload = json.loads(result.stdout)
        assert str(payload["error"]).startswith(f"Cannot parse {run_dir / STATE_DIR / record}")
        assert "Nothing was signaled" in str(payload["error"])

    text = runner.invoke(app, ["kill", str(run_dir)])
    assert text.exit_code == 1, text.output
    assert isinstance(text.exception, SystemExit), text.exception
    assert "Traceback" not in text.output
    assert stand_ins.alive() == {"pool": True, "leader": True, "member": True}
    assert not (run_dir / STATE_DIR / POOL_KILL_SENTINEL_FILE).exists()
