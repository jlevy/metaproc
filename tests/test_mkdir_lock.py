"""Tests for the shared hardened mkdir-lock helper and scoped process liveness."""

from __future__ import annotations

import json
import os
import platform
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import psutil
import pytest

from metaproc.io.mkdir_lock import (
    EMPTY_LOCK_GRACE_S,
    OWNER_DIR_NAME,
    OWNER_RECORD_NAME,
    QUARANTINE_RETENTION_S,
    MkdirLockLease,
    MkdirLockTimeoutError,
    acquire_mkdir_lock,
    mkdir_lock,
    release_mkdir_lock,
)
from metaproc.io.process_liveness import (
    is_local_pid_alive,
    local_boot_id,
    local_pidns,
    probe_process_liveness,
)


def _write_owner_record(lock_path: Path, payload: dict[str, object]) -> None:
    owner_dir = lock_path / OWNER_DIR_NAME
    owner_dir.mkdir(parents=True, exist_ok=True)
    (owner_dir / OWNER_RECORD_NAME).write_text(json.dumps(payload), encoding="utf-8")


def test_context_manager_releases_lock_and_leaves_parent_clean(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"

    with mkdir_lock(lock_path):
        assert lock_path.is_dir()
        assert (lock_path / OWNER_DIR_NAME / OWNER_RECORD_NAME).is_file()

    assert not lock_path.exists()
    assert list(tmp_path.iterdir()) == []


def test_split_lease_release_unlocks_path(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"

    lease = acquire_mkdir_lock(lock_path)
    assert lock_path.is_dir()
    assert lease.token is not None
    assert lease.release() is True
    assert lease.release() is False
    assert not lock_path.exists()
    assert list(tmp_path.iterdir()) == []


def test_split_lease_times_out_when_lock_is_held(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"

    with mkdir_lock(lock_path), pytest.raises(MkdirLockTimeoutError) as exc_info:
        acquire_mkdir_lock(lock_path, timeout=0.05, poll_interval=0.01)

    msg = str(exc_info.value)
    assert "0.05s" in msg
    assert f"pid={os.getpid()}" in msg
    assert f"host={platform.node()}" in msg
    assert "token=" in msg
    assert "age=" in msg
    assert "inspect the lock directory" in msg


def test_stale_after_none_never_reclaims_legacy_empty_dir_by_age(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"
    lock_path.mkdir()
    old = time.time() - 3600
    os.utime(lock_path, (old, old))

    with pytest.raises(MkdirLockTimeoutError):
        acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)

    assert lock_path.is_dir()


def test_custom_stale_predicate_controls_reclaim_and_passes_through_context_manager(
    tmp_path: Path,
) -> None:
    lock_path = tmp_path / "resource.lock"
    lock_path.mkdir()

    lease = acquire_mkdir_lock(lock_path, timeout=0.0, is_stale=lambda path: path.exists())
    assert lock_path.is_dir()
    lease.release()

    lock_path.mkdir()
    with mkdir_lock(lock_path, timeout=0.0, is_stale=lambda path: path.exists()):
        assert lock_path.is_dir()
    assert not lock_path.exists()


@pytest.mark.parametrize("with_owner_record", [False, True], ids=["legacy-empty", "tokened-owner"])
def test_two_waiters_stale_reclaim_never_admits_two_holders(
    tmp_path: Path, with_owner_record: bool
) -> None:
    """Deterministic two-contender stale-reclaim ABA race."""
    lock_path = tmp_path / "resource.lock"
    lock_path.mkdir()
    if with_owner_record:
        _write_owner_record(
            lock_path,
            {
                "version": 1,
                "token": "dead-token-0001",
                "host": platform.node(),
                "boot_id": local_boot_id(),
                "pidns": local_pidns(),
                "pid": 2147483647,
                "create_time": 1.0,
            },
        )
    old = time.time() - 3600
    os.utime(lock_path, (old, old))

    w2_evaluated_stale = threading.Event()
    w1_acquired = threading.Event()
    w2_finished = threading.Event()
    acquired: list[MkdirLockLease] = []
    errors: list[Exception] = []
    results_lock = threading.Lock()
    w2_checked_once = False

    def w1_stale(_path: Path) -> bool:
        assert w2_evaluated_stale.wait(timeout=5.0)
        return True

    def w2_stale(_path: Path) -> bool:
        nonlocal w2_checked_once
        if not w2_checked_once:
            w2_checked_once = True
            w2_evaluated_stale.set()
            assert w1_acquired.wait(timeout=5.0)
            return True
        return False

    def waiter1() -> None:
        lease = acquire_mkdir_lock(
            lock_path,
            timeout=0.5,
            poll_interval=0.01,
            is_stale=w1_stale,
        )
        with results_lock:
            acquired.append(lease)
        w1_acquired.set()
        w2_finished.wait(timeout=5.0)

    def waiter2() -> None:
        try:
            lease = acquire_mkdir_lock(
                lock_path,
                timeout=0.15,
                poll_interval=0.01,
                is_stale=w2_stale,
            )
            with results_lock:
                acquired.append(lease)
        except MkdirLockTimeoutError as exc:
            with results_lock:
                errors.append(exc)
        finally:
            w2_finished.set()

    t1 = threading.Thread(target=waiter1)
    t2 = threading.Thread(target=waiter2)
    t2.start()
    t1.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    try:
        assert len(acquired) == 1, f"expected 1 holder, got {len(acquired)}"
        assert len(errors) == 1
        assert lock_path.is_dir()
    finally:
        for lease in acquired:
            lease.release()


def test_evicted_holder_late_release_cannot_delete_successor_lock(tmp_path: Path) -> None:
    """Evicted holder releasing after replacement must not delete the successor's lock."""
    lock_path = tmp_path / "resource.lock"

    holder1 = acquire_mkdir_lock(lock_path, timeout=0.1)
    holder2 = acquire_mkdir_lock(lock_path, timeout=0.1, is_stale=lambda _p: True)

    try:
        assert holder1.release() is False
        assert lock_path.is_dir(), "evicted holder deleted successor's lock directory"

        with pytest.raises(MkdirLockTimeoutError):
            acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)
    finally:
        assert holder2.release() is True


def test_symlink_lock_path_is_refused_without_touching_target_or_spinning(tmp_path: Path) -> None:
    """A symlink at lock_path must never be followed, cleared, or busy-spun."""
    target = tmp_path / "target_dir"
    target.mkdir()
    sentinel = target / "keep.txt"
    sentinel.write_text("precious", encoding="utf-8")

    lock_path = tmp_path / "resource.lock"
    lock_path.symlink_to(target, target_is_directory=True)

    calls = 0

    def always_stale(_path: Path) -> bool:
        nonlocal calls
        calls += 1
        return True

    with pytest.raises(MkdirLockTimeoutError, match="symlink"):
        acquire_mkdir_lock(
            lock_path,
            timeout=0.06,
            poll_interval=0.02,
            is_stale=always_stale,
        )

    assert calls == 0  # Refused before invoking stale predicate or busy-spinning.
    assert lock_path.is_symlink()
    assert sentinel.read_text(encoding="utf-8") == "precious"

    with pytest.raises(NotADirectoryError, match="symlink"):
        release_mkdir_lock(lock_path)
    assert sentinel.read_text(encoding="utf-8") == "precious"


def test_non_dir_and_unexpected_subdir_are_refused_without_spinning(tmp_path: Path) -> None:
    regular = tmp_path / "file.lock"
    regular.write_text("not a dir", encoding="utf-8")

    with pytest.raises(MkdirLockTimeoutError, match="not a directory"):
        acquire_mkdir_lock(regular, timeout=0.04, poll_interval=0.01, is_stale=lambda _p: True)
    assert regular.read_text(encoding="utf-8") == "not a dir"
    with pytest.raises(NotADirectoryError):
        release_mkdir_lock(regular)

    nested_lock = tmp_path / "nested.lock"
    (nested_lock / "foreign_subdir").mkdir(parents=True)
    keep = nested_lock / "foreign_subdir" / "data.txt"
    keep.write_text("intact", encoding="utf-8")

    with pytest.raises(MkdirLockTimeoutError, match="unexpected subdirectory"):
        acquire_mkdir_lock(nested_lock, timeout=0.04, poll_interval=0.01, is_stale=lambda _p: True)
    assert keep.read_text(encoding="utf-8") == "intact"


def test_caller_written_owner_file_coexists_with_internal_owner_dir(tmp_path: Path) -> None:
    """Caller-written regular <lock>/owner file never collides with internal <lock>/.owner/."""
    lock_path = tmp_path / "finalization.lock"

    lease = acquire_mkdir_lock(lock_path, stale_after=None)
    caller_marker = lock_path / "owner"
    caller_marker.write_text(f"{os.getpid()} {platform.node()}\n", encoding="utf-8")
    assert (lock_path / OWNER_DIR_NAME / OWNER_RECORD_NAME).is_file()
    assert caller_marker.is_file()

    assert lease.release() is True
    assert not lock_path.exists()
    assert list(tmp_path.iterdir()) == []


def test_scoped_liveness_dead_live_recycled_and_cross_scope(tmp_path: Path) -> None:
    lock_path = tmp_path / "scoped.lock"
    my_create_time = psutil.Process(os.getpid()).create_time()

    # 1. Dead same-host/same-boot/same-pidns PID -> reclaimed immediately even with stale_after=None.
    lock_path.mkdir()
    _write_owner_record(
        lock_path,
        {
            "version": 1,
            "token": "dead-local-1",
            "host": platform.node(),
            "boot_id": local_boot_id(),
            "pidns": local_pidns(),
            "pid": 2147483647,
            "create_time": 1.0,
        },
    )
    lease = acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)
    assert lease.release() is True

    # 2. Live same-host/same-boot/same-pidns PID -> NEVER evicted by age even if backdated.
    lock_path.mkdir()
    _write_owner_record(
        lock_path,
        {
            "version": 1,
            "token": "live-local-1",
            "host": platform.node(),
            "boot_id": local_boot_id(),
            "pidns": local_pidns(),
            "pid": os.getpid(),
            "create_time": my_create_time,
        },
    )
    old = time.time() - 7200
    os.utime(lock_path, (old, old))
    with pytest.raises(MkdirLockTimeoutError):
        acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=0.0)
    assert release_mkdir_lock(lock_path) is True

    # 3. Recycled PID (live PID with mismatched create_time) -> dead -> reclaimed immediately.
    lock_path.mkdir()
    _write_owner_record(
        lock_path,
        {
            "version": 1,
            "token": "recycled-pid-1",
            "host": platform.node(),
            "boot_id": local_boot_id(),
            "pidns": local_pidns(),
            "pid": os.getpid(),
            "create_time": my_create_time - 30.0,
        },
    )
    lease = acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)
    assert lease.release() is True

    # 4. Mismatched host, boot_id, or pidns -> unknown (fail closed with stale_after=None).
    for label, overrides in [
        ("remote-host", {"host": "other-host.example"}),
        ("other-boot", {"boot_id": "different-boot-uuid"}),
        ("other-pidns", {"pidns": "pid:[9999999999]"}),
    ]:
        lock_path.mkdir()
        record: dict[str, object] = {
            "version": 1,
            "token": f"scope-{label}",
            "host": platform.node(),
            "boot_id": local_boot_id(),
            "pidns": local_pidns(),
            "pid": 2147483647,  # Would look dead if probed locally!
            "create_time": 1.0,
        }
        record.update(overrides)
        _write_owner_record(lock_path, record)
        with pytest.raises(MkdirLockTimeoutError):
            acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)
        assert release_mkdir_lock(lock_path) is True


def test_process_liveness_edge_cases() -> None:
    assert is_local_pid_alive(True) is False
    assert is_local_pid_alive(False) is False
    assert is_local_pid_alive(0) is False
    assert is_local_pid_alive(-10) is False
    assert is_local_pid_alive(os.getpid()) is True

    with patch("metaproc.io.process_liveness.psutil.Process", side_effect=psutil.AccessDenied):
        assert is_local_pid_alive(12345) is True

    with patch("metaproc.io.process_liveness.psutil.Process", side_effect=psutil.ZombieProcess(1)):
        assert is_local_pid_alive(12345) is False

    zombie_proc = MagicMock()
    zombie_proc.is_running.return_value = True
    zombie_proc.status.return_value = psutil.STATUS_ZOMBIE
    with patch("metaproc.io.process_liveness.psutil.Process", return_value=zombie_proc):
        assert is_local_pid_alive(12345) is False

    assert (
        probe_process_liveness(pid=os.getpid(), host="other-host", boot_id=local_boot_id()) is None
    )


def test_quarantine_retention_and_age_bounded_pruning(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"
    lock_path.mkdir()
    _write_owner_record(
        lock_path,
        {
            "version": 1,
            "token": "deadtok1",
            "host": platform.node(),
            "boot_id": local_boot_id(),
            "pidns": local_pidns(),
            "pid": 2147483647,
            "create_time": 1.0,
        },
    )
    old = time.time() - 3600
    os.utime(lock_path, (old, old))

    # Also plant an expired tombstone and a symlink disguised as a tombstone.
    expired_tombstone = tmp_path / ".resource.lock.stale-expiredtok"
    expired_tombstone.mkdir()
    (expired_tombstone / ".quarantined").write_text("old\n", encoding="utf-8")
    expired_mtime = time.time() - (QUARANTINE_RETENTION_S + 60)
    os.utime(expired_tombstone, (expired_mtime, expired_mtime))

    external_target = tmp_path / "external_target"
    external_target.mkdir()
    (external_target / "keep.txt").write_text("safe", encoding="utf-8")
    symlink_tombstone = tmp_path / ".resource.lock.stale-symlinked"
    symlink_tombstone.symlink_to(external_target, target_is_directory=True)

    lease = acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)
    try:
        fresh_tombstone = tmp_path / ".resource.lock.stale-deadtok1"
        assert fresh_tombstone.is_dir()
        assert (fresh_tombstone / OWNER_DIR_NAME / OWNER_RECORD_NAME).is_file()
        assert not expired_tombstone.exists()
        assert symlink_tombstone.is_symlink()
        assert (external_target / "keep.txt").read_text(encoding="utf-8") == "safe"
    finally:
        lease.release()


def test_empty_lock_grace_protects_fresh_empty_lock_dir(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"
    lock_path.mkdir()

    # Even with stale_after=0.0, a freshly mkdir'd empty dir is protected by EMPTY_LOCK_GRACE_S.
    with pytest.raises(MkdirLockTimeoutError):
        acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=0.0)

    # Once backdated past EMPTY_LOCK_GRACE_S, it is reclaimed cleanly.
    old = time.time() - (EMPTY_LOCK_GRACE_S + 2.0)
    os.utime(lock_path, (old, old))
    lease = acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=0.0)
    assert lease.release() is True


def test_remote_lock_age_uses_fs_server_clock_not_skewed_local_wall_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "resource.lock"
    lock_path.mkdir()
    _write_owner_record(
        lock_path,
        {
            "version": 1,
            "token": "remote-live",
            "host": "remote-host.example",
            "boot_id": "remote-boot",
            "pidns": None,
            "pid": 1234,
            "create_time": 100.0,
        },
    )

    # Simulate local wall clock skewed +3600s ahead of the filesystem server.
    real_time = time.time
    monkeypatch.setattr("metaproc.io.mkdir_lock.time.time", lambda: real_time() + 3600.0)

    with pytest.raises(MkdirLockTimeoutError):
        acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=60.0)
    assert release_mkdir_lock(lock_path) is True


def test_windows_transient_permission_error_retries_bounded_by_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "resource.lock"
    real_mkdir = os.mkdir
    attempts = 0

    def flaky_mkdir(
        path: os.PathLike[str] | str, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> None:
        nonlocal attempts
        if Path(path) == lock_path and attempts < 2:
            attempts += 1
            raise PermissionError("simulated WinError 5")
        real_mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr("metaproc.io.mkdir_lock.sys.platform", "win32")
    monkeypatch.setattr("metaproc.io.mkdir_lock.os.mkdir", flaky_mkdir)

    lease = acquire_mkdir_lock(lock_path, timeout=0.5, poll_interval=0.01)
    assert attempts == 2
    assert lease.release() is True

    # Persistent PermissionError times out with MkdirLockTimeoutError.
    def always_denied(
        path: os.PathLike[str] | str, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> None:
        if Path(path) == lock_path:
            raise PermissionError("persistent WinError 5")
        real_mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr("metaproc.io.mkdir_lock.os.mkdir", always_denied)
    with pytest.raises(MkdirLockTimeoutError, match="transient permission error"):
        acquire_mkdir_lock(lock_path, timeout=0.04, poll_interval=0.01)
