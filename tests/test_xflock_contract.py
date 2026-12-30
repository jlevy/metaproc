"""Contract tests for Metaproc's integration with xflock."""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from xflock import (
    InvalidLockContainerError,
    LockCancelledError,
    LockLostError,
    LockTimeoutError,
    acquire_xflock,
    clean_xflock,
    format_release_command,
    inspect_xflock,
    release_xflock,
    xflock,
)

from metaproc.logutil.resource_events import ResourceEventLogger, read_events
from metaproc.models.resources import HierarchyRef, SourceRef, UsageEvent
from metaproc.runpool.events import EventLogger
from metaproc.runpool.process_events import ProcessEventLogger

REPO_ROOT = Path(__file__).resolve().parents[1]
CRASHED_HOLDER = Path(__file__).with_name("crashed_lock_holder.py")


def spawn_crashed_xflock_holder(lock_path: Path) -> None:
    """Acquire ``lock_path`` in a child process that exits without releasing."""
    subprocess.run(
        [sys.executable, str(CRASHED_HOLDER), str(lock_path)],
        check=True,
        timeout=15.0,
    )
    assert inspect_xflock(lock_path).status == "locked"


def test_xflock_acquire_release_and_contention(tmp_path: Path) -> None:
    lock_path = tmp_path / "demo.lock"
    assert inspect_xflock(lock_path).status == "unlocked"
    with xflock(lock_path, timeout=1.0) as lease:
        info = inspect_xflock(lock_path)
        assert info.status == "locked"
        assert info.token == lease.token
        with pytest.raises(LockTimeoutError) as exc_info:
            acquire_xflock(lock_path, timeout=0.0)
        assert exc_info.value.holder_state == "running"
    assert inspect_xflock(lock_path).status == "unlocked"


def test_xflock_reclaims_crashed_local_holder(tmp_path: Path) -> None:
    lock_path = tmp_path / "crashed.lock"
    spawn_crashed_xflock_holder(lock_path)

    with xflock(lock_path, timeout=5.0):
        assert inspect_xflock(lock_path).status == "locked"
    assert inspect_xflock(lock_path).status == "unlocked"
    assert clean_xflock(lock_path) is True
    assert not lock_path.exists()


def test_xflock_fails_closed_on_unowned_or_legacy_lock_dir(tmp_path: Path) -> None:
    lock_path = tmp_path / "foreign.lock"
    lock_path.mkdir()
    (lock_path / "foreign.txt").write_text("unowned", encoding="utf-8")

    with pytest.raises(InvalidLockContainerError) as exc_info:
        acquire_xflock(lock_path, timeout=0.0)
    assert exc_info.value.reason == "not_a_lock"

    legacy_path = tmp_path / "legacy.lock"
    legacy_path.mkdir()
    (legacy_path / "owner-20261228T000000Z-000001-abcdef0123456789abcd.json").write_text(
        "{}", encoding="utf-8"
    )
    with pytest.raises(InvalidLockContainerError) as legacy_exc:
        acquire_xflock(legacy_path, timeout=0.0)
    assert legacy_exc.value.reason == "legacy_f01_lock"


def test_xflock_dotfile_lock_is_self_contained_f02_container(tmp_path: Path) -> None:
    lock_path = tmp_path / ".settings.lock"
    with xflock(lock_path, timeout=1.0):
        assert inspect_xflock(lock_path).status == "locked"
    assert inspect_xflock(lock_path).status == "unlocked"
    assert sorted(p.name for p in tmp_path.iterdir()) == [".settings.lock"]
    assert sorted(p.name for p in lock_path.iterdir()) == [".xflock-f02"]
    assert clean_xflock(lock_path) is True
    assert not lock_path.exists()


def test_xflock_cli_inspect_release_and_clean(tmp_path: Path) -> None:
    lock_path = tmp_path / "cli.lock"
    lease = acquire_xflock(lock_path, timeout=1.0)
    cli = [sys.executable, "-P", "-m", "xflock"]
    inspected = subprocess.run(
        [*cli, "inspect", "--json", "--", str(lock_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert json.loads(inspected.stdout)["token"] == lease.token

    released = subprocess.run(
        [*cli, "release", "--json", "--token", lease.token, "--", str(lock_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert json.loads(released.stdout)["released"] is True
    assert inspect_xflock(lock_path).status == "unlocked"

    cleaned = subprocess.run(
        [*cli, "clean", "--json", "--", str(lock_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert json.loads(cleaned.stdout)["cleaned"] is True
    assert not lock_path.exists()


def test_release_xflock_is_token_bound_and_detects_lock_loss(tmp_path: Path) -> None:
    lock_path = tmp_path / "token.lock"
    lease = acquire_xflock(lock_path, timeout=1.0)
    other_char = "b" if not lease.token.endswith("b") else "a"
    wrong_token = lease.token[:-1] + other_char
    assert release_xflock(lock_path, token=wrong_token) is False
    assert inspect_xflock(lock_path).status == "locked"
    assert release_xflock(lock_path, token=lease.token) is True
    assert inspect_xflock(lock_path).status == "unlocked"
    assert lease.release() is False

    with pytest.raises(LockLostError):
        with xflock(lock_path, timeout=1.0) as active:
            assert release_xflock(lock_path, token=active.token) is True


def test_xflock_v03_ergonomics_cancel_private_and_release_command(tmp_path: Path) -> None:
    lock_path = tmp_path / "private.lock"
    with acquire_xflock(lock_path, timeout=1.0, private=True) as lease:
        lease.assert_owned()
        assert lease.release_command() == format_release_command(lock_path, token=lease.token)
        if os.name == "posix":
            assert stat.S_IMODE(lock_path.stat().st_mode) == 0o700
            assert stat.S_IMODE((lock_path / ".xflock-f02").stat().st_mode) == 0o600
        cancel = threading.Event()
        cancel.set()
        with pytest.raises(LockCancelledError):
            acquire_xflock(lock_path, timeout=5.0, cancel_event=cancel)
    assert inspect_xflock(lock_path).status == "unlocked"


def test_jsonl_event_loggers_are_thread_safe(tmp_path: Path) -> None:
    n_threads = 6
    per_thread = 10

    pool_log = tmp_path / "events.jsonl"
    with EventLogger(pool_log) as logger:
        threads = [
            threading.Thread(
                target=lambda tid=t: [
                    logger.pool_shutdown(f"p-{tid}-{i}", i, 0, 0) for i in range(per_thread)
                ]
            )
            for t in range(n_threads)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)
    pool_lines = pool_log.read_text(encoding="utf-8").splitlines()
    assert len(pool_lines) == n_threads * per_thread
    assert all(json.loads(line)["event"] == "pool_shutdown" for line in pool_lines)

    proc_log = tmp_path / "process-events.jsonl"
    with ProcessEventLogger(proc_log) as plogger:
        threads = [
            threading.Thread(
                target=lambda tid=t: [
                    plogger.process_start(f"proc-{tid}", f"r-{i}", "local", 1)
                    for i in range(per_thread)
                ]
            )
            for t in range(n_threads)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)
    proc_lines = proc_log.read_text(encoding="utf-8").splitlines()
    assert len(proc_lines) == n_threads * per_thread
    assert all(json.loads(line)["event"] == "process_start" for line in proc_lines)

    res_log = tmp_path / "resource-events.jsonl"
    with ResourceEventLogger(res_log) as rlogger:
        threads = [
            threading.Thread(
                target=lambda tid=t: [
                    rlogger.write(
                        UsageEvent(
                            ts=datetime.now(UTC),
                            hierarchy=HierarchyRef(run_id=f"r-{tid}", step_node_id=f"s-{i}"),
                            source=SourceRef(
                                kind="code_handler", path=".logs/resource-events.jsonl"
                            ),
                        )
                    )
                    for i in range(per_thread)
                ]
            )
            for t in range(n_threads)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)
    assert len(read_events(res_log)) == n_threads * per_thread


def test_no_private_xflock_imports() -> None:
    violations: list[str] = []
    for root in (REPO_ROOT / "src", REPO_ROOT / "tests"):
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("xflock._"):
                            violations.append(f"{path.relative_to(REPO_ROOT)}: {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.startswith("xflock._"):
                        violations.append(f"{path.relative_to(REPO_ROOT)}: {node.module}")
                    elif node.module == "xflock":
                        for alias in node.names:
                            if alias.name.startswith("_"):
                                violations.append(
                                    f"{path.relative_to(REPO_ROOT)}: xflock.{alias.name}"
                                )
    assert not violations, "Private xflock imports are forbidden:\n" + "\n".join(violations)
