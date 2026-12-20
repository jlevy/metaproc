"""Tests for the shared hardened mkdir-lock helper and scoped process liveness."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import psutil
import pytest

from metaproc.io import _lock_fs
from metaproc.io import mkdir_lock as ml
from metaproc.io.mkdir_lock import (
    DEFAULT_STALE_AFTER_S,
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
    boot_ids_match,
    is_local_pid_alive,
    local_boot_id,
    local_machine_id,
    local_pidns,
    local_timens,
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
                "machine_id": local_machine_id(),
                "pidns": local_pidns(),
                "timens": local_timens(),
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
            "machine_id": local_machine_id(),
            "pidns": local_pidns(),
            "timens": local_timens(),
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
            "machine_id": local_machine_id(),
            "pidns": local_pidns(),
            "timens": local_timens(),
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
            "machine_id": local_machine_id(),
            "pidns": local_pidns(),
            "timens": local_timens(),
            "pid": os.getpid(),
            "create_time": my_create_time - 30.0,
        },
    )
    lease = acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)
    assert lease.release() is True

    # 4. Mismatched host, machine id, pidns, or timens, or a boot mismatch that does not
    # prove an earlier boot of this machine -> unknown (fail closed with stale_after=None).
    for label, overrides in [
        ("remote-host", {"host": "other-host.example"}),
        ("other-machine", {"machine_id": "f" * 32}),
        ("other-boot-unproven", {"boot_id": "different-boot-uuid", "machine_id": None}),
        ("other-pidns", {"pidns": "pid:[9999999999]"}),
        ("other-timens", {"timens": "time:[9999999999]"}),
    ]:
        lock_path.mkdir()
        record: dict[str, object] = {
            "version": 1,
            "token": f"scope-{label}",
            "host": platform.node(),
            "boot_id": local_boot_id(),
            "machine_id": local_machine_id(),
            "pidns": local_pidns(),
            "timens": local_timens(),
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
            "machine_id": local_machine_id(),
            "pidns": local_pidns(),
            "timens": local_timens(),
            "pid": 2147483647,
            "create_time": 1.0,
        },
    )
    old = time.time() - 3600
    os.utime(lock_path, (old, old))

    # Also plant expired tombstones (.stale-*, .released-*, .owner-*) and a symlink decoy.
    expired_tombstone = tmp_path / ".resource.lock.stale-expiredtok"
    expired_tombstone.mkdir()
    (expired_tombstone / ".quarantined").write_text("old\n", encoding="utf-8")
    expired_released = tmp_path / ".resource.lock.released-oldrel"
    expired_released.mkdir()
    expired_owner = tmp_path / ".resource.lock.owner-crashed"
    expired_owner.mkdir()
    (expired_owner / OWNER_RECORD_NAME).write_text("{}", encoding="utf-8")
    expired_mtime = time.time() - (QUARANTINE_RETENTION_S + 60)
    for sidecar in (expired_tombstone, expired_released, expired_owner):
        os.utime(sidecar, (expired_mtime, expired_mtime))

    # A 400s-old tombstone must survive when caller timeout=600s (retention >= timeout + 300s).
    mid_tombstone = tmp_path / ".resource.lock.stale-midtok"
    mid_tombstone.mkdir()
    (mid_tombstone / ".quarantined").write_text("mid\n", encoding="utf-8")
    mid_mtime = time.time() - (QUARANTINE_RETENTION_S + 100)
    os.utime(mid_tombstone, (mid_mtime, mid_mtime))

    external_target = tmp_path / "external_target"
    external_target.mkdir()
    (external_target / "keep.txt").write_text("safe", encoding="utf-8")
    symlink_tombstone = tmp_path / ".resource.lock.stale-symlinked"
    symlink_tombstone.symlink_to(external_target, target_is_directory=True)

    lease = acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)
    try:
        fresh_tombstone = tmp_path / ".resource.lock.stale-deadtok1"
        assert fresh_tombstone.is_dir()
        assert (fresh_tombstone / _lock_fs.QUARANTINED_SENTINEL).is_file()
        assert (
            fresh_tombstone / _lock_fs.QUARANTINE_PAYLOAD_DIR / OWNER_DIR_NAME / OWNER_RECORD_NAME
        ).is_file()
        assert not expired_tombstone.exists()
        assert not expired_released.exists()
        assert not expired_owner.exists()
        assert not mid_tombstone.exists()
        assert symlink_tombstone.is_symlink()
        assert (external_target / "keep.txt").read_text(encoding="utf-8") == "safe"
    finally:
        lease.release()

    # Verify retention_s scales with timeout: 400s-old tombstone is kept when timeout=600s,
    # and a 950s-old tombstone (> 600 + 300) is pruned.
    long_kept = tmp_path / ".resource.lock.stale-kept-long"
    long_kept.mkdir()
    (long_kept / ".quarantined").write_text("kept\n", encoding="utf-8")
    os.utime(long_kept, (time.time() - 400, time.time() - 400))
    long_expired = tmp_path / ".resource.lock.stale-expired-long"
    long_expired.mkdir()
    (long_expired / ".quarantined").write_text("old\n", encoding="utf-8")
    os.utime(long_expired, (time.time() - 950, time.time() - 950))

    with mkdir_lock(lock_path, timeout=600.0, stale_after=None):
        assert long_kept.is_dir()
        assert not long_expired.exists()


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
    server_now = os.lstat(lock_path).st_mtime

    # 1. Fresh shifted server timestamp (server_now - lock_mtime == 10s <= 60s): must NOT evict
    #    even when local wall clock is skewed +3600s ahead.
    real_prepare = ml._prepare_owner_dir

    def prepare_shifted(path: Path, tok: str, *, offset: float) -> tuple[Path, float, float]:
        prepared, _probe_mtime, probe_mono = real_prepare(path, tok)
        return prepared, server_now + offset, probe_mono

    real_time = time.time
    monkeypatch.setattr("time.time", lambda: real_time() + 3600.0)
    monkeypatch.setattr(
        ml, "_prepare_owner_dir", lambda path, tok: prepare_shifted(path, tok, offset=10.0)
    )
    with pytest.raises(MkdirLockTimeoutError):
        acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=60.0)

    # 2. Expired shifted server timestamp (server_now - lock_mtime == 120s > 60s): MUST evict
    #    even when local wall clock is skewed -3600s behind.
    monkeypatch.setattr("time.time", lambda: real_time() - 3600.0)
    monkeypatch.setattr(
        ml, "_prepare_owner_dir", lambda path, tok: prepare_shifted(path, tok, offset=120.0)
    )
    lease = acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=60.0)
    assert lease.release() is True


def test_windows_transient_permission_error_retries_bounded_by_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "resource.lock"
    real_mkdir = os.mkdir
    real_rename = os.rename
    mkdir_attempts = 0

    def flaky_mkdir(
        path: os.PathLike[str] | str, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> None:
        nonlocal mkdir_attempts
        if Path(path) == lock_path and mkdir_attempts < 2:
            mkdir_attempts += 1
            raise PermissionError("simulated WinError 5")
        real_mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("os.mkdir", flaky_mkdir)

    lease = acquire_mkdir_lock(lock_path, timeout=0.5, poll_interval=0.01)
    assert mkdir_attempts == 2

    # Transient PermissionError during release retries boundedly and still unlocks.
    release_attempts = 0

    def flaky_release_rename(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal release_attempts
        if Path(src) == lock_path and release_attempts < 2:
            release_attempts += 1
            raise PermissionError("simulated WinError 32 handle contention")
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr("os.rename", flaky_release_rename)
    assert lease.release() is True
    assert release_attempts == 2
    assert not lock_path.exists()
    monkeypatch.setattr("os.rename", real_rename)

    # Transient PermissionError during .owner install retries boundedly and succeeds.
    install_attempts = 0

    def flaky_install_rename(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal install_attempts
        if str(dst).endswith(OWNER_DIR_NAME) and install_attempts < 2:
            install_attempts += 1
            raise PermissionError("simulated WinError 5 during owner install")
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr("os.mkdir", real_mkdir)
    monkeypatch.setattr("os.rename", flaky_install_rename)
    lease2 = acquire_mkdir_lock(lock_path, timeout=0.5, poll_interval=0.01)
    assert install_attempts == 2
    monkeypatch.setattr("os.rename", real_rename)
    assert lease2.release() is True

    # Persistent PermissionError on mkdir times out with MkdirLockTimeoutError.
    def always_denied(
        path: os.PathLike[str] | str, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> None:
        if Path(path) == lock_path:
            raise PermissionError("persistent WinError 5")
        real_mkdir(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr("os.mkdir", always_denied)
    with pytest.raises(MkdirLockTimeoutError, match="transient permission error"):
        acquire_mkdir_lock(lock_path, timeout=0.04, poll_interval=0.01)


def test_default_stale_after_is_fail_closed_none() -> None:
    assert DEFAULT_STALE_AFTER_S is None


def test_timed_release_retains_tombstone_blocking_delayed_waiter_aba(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Normal release under timed stale_after retains .stale-<token>/dir to block delayed waiters."""
    lock_path = tmp_path / "resource.lock"
    h1 = acquire_mkdir_lock(lock_path, timeout=0.5, stale_after=0.05)
    assert h1.retain_release_tombstone is True
    assert h1.token is not None

    # Rewrite H1's owner record as a remote host with backdated mtime so W1 deems it stale.
    _write_owner_record(
        lock_path,
        {
            "version": 1,
            "token": h1.token,
            "host": "remote-worker.example",
            "boot_id": "remote-boot",
            "pidns": None,
            "pid": 1234,
            "create_time": 100.0,
        },
    )
    old = time.time() - 600
    os.utime(lock_path, (old, old))

    w1_paused = threading.Event()
    h2_active = threading.Event()
    w1_results: list[MkdirLockLease] = []
    real_quarantine = ml._quarantine_stale_lock
    paused_once = False

    def hooked_quarantine(path: Path, inspection: ml._LockInspection) -> bool:
        nonlocal paused_once
        if not paused_once and inspection.safe_owner_token == h1.token:
            paused_once = True
            w1_paused.set()
            assert h2_active.wait(timeout=5.0)
        return real_quarantine(path, inspection)

    monkeypatch.setattr(ml, "_quarantine_stale_lock", hooked_quarantine)

    def run_w1() -> None:
        with pytest.raises(MkdirLockTimeoutError):
            lease = acquire_mkdir_lock(
                lock_path, timeout=0.15, poll_interval=0.01, stale_after=0.05
            )
            w1_results.append(lease)

    t_w1 = threading.Thread(target=run_w1)
    t_w1.start()
    assert w1_paused.wait(timeout=5.0)

    # H1 releases normally -> retains .resource.lock.stale-<h1.token>/dir.
    assert h1.release() is True
    tombstone = tmp_path / f".resource.lock.stale-{h1.token}"
    assert tombstone.is_dir()
    assert (
        tombstone / _lock_fs.QUARANTINE_PAYLOAD_DIR / OWNER_DIR_NAME / OWNER_RECORD_NAME
    ).is_file()

    # H2 acquires and enters its critical section.
    h2 = acquire_mkdir_lock(lock_path, timeout=0.5, stale_after=0.05)
    h2_active.set()
    t_w1.join(timeout=5.0)

    try:
        assert w1_results == []
        assert lock_path.is_dir()
        rec = json.loads(
            (lock_path / OWNER_DIR_NAME / OWNER_RECORD_NAME).read_text(encoding="utf-8")
        )
        assert rec["token"] == h2.token
        # A third contender cannot enter while H2 holds the lock.
        with pytest.raises(MkdirLockTimeoutError):
            acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=0.05)
    finally:
        assert h2.release() is True


def test_local_stale_fd_inspection_race_never_evicts_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Waiter holding an old dir_fd across H1 release + H2 acquire never synthesizes owner=None."""
    lock_path = tmp_path / "resource.lock"
    h1 = acquire_mkdir_lock(lock_path, timeout=0.5, stale_after=None)
    old = time.time() - 600
    os.utime(lock_path, (old, old))

    w1_in_scan = threading.Event()
    h2_active = threading.Event()
    real_read_owner = ml._read_owner_dir_fd
    paused = False

    def hooked_read_owner(parent_fd: int) -> tuple[bool, dict[str, object] | None, bool, str]:
        nonlocal paused
        if not paused:
            paused = True
            w1_in_scan.set()
            assert h2_active.wait(timeout=5.0)
        return real_read_owner(parent_fd)

    monkeypatch.setattr(ml, "_read_owner_dir_fd", hooked_read_owner)

    inspections: list[ml._LockInspection] = []

    def run_inspect() -> None:
        inspections.append(ml._inspect_lock_path(lock_path))

    t = threading.Thread(target=run_inspect)
    t.start()
    assert w1_in_scan.wait(timeout=5.0)

    assert h1.release() is True
    h2 = acquire_mkdir_lock(lock_path, timeout=0.5, stale_after=0.05)
    h2_active.set()
    t.join(timeout=5.0)

    try:
        assert len(inspections) == 1
        assert inspections[0].kind == "absent"
        assert lock_path.is_dir()
        rec = json.loads(
            (lock_path / OWNER_DIR_NAME / OWNER_RECORD_NAME).read_text(encoding="utf-8")
        )
        assert rec["token"] == h2.token
    finally:
        assert h2.release() is True


def test_two_waiters_empty_dir_quarantine_never_overwrites_successor(tmp_path: Path) -> None:
    """Single-reclaimer mkdir election prevents a second empty-dir waiter from evicting H2."""
    lock_path = tmp_path / "resource.lock"
    lock_path.mkdir()
    old = time.time() - 600
    os.utime(lock_path, (old, old))

    # Both waiters snapshot the exact same expired empty lock directory I0.
    snap1 = ml._inspect_lock_path(lock_path)
    snap2 = ml._inspect_lock_path(lock_path)
    assert snap1.kind == "valid" and snap1.owner is None
    assert snap2 == snap1

    # W1 wins election and quarantines I0 -> Q/dir; H2 acquires I2.
    assert ml._quarantine_stale_lock(lock_path, snap1) is True
    h2 = acquire_mkdir_lock(lock_path, timeout=0.5, stale_after=0.05)
    try:
        # W2 attempts to quarantine using its stale snapshot -> blocked by os.mkdir(Q) EEXIST.
        assert ml._quarantine_stale_lock(lock_path, snap2) is False
        assert lock_path.is_dir()
        rec = json.loads(
            (lock_path / OWNER_DIR_NAME / OWNER_RECORD_NAME).read_text(encoding="utf-8")
        )
        assert rec["token"] == h2.token
    finally:
        assert h2.release() is True


def test_stalled_creator_pinned_owner_install_cannot_hijack_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Creator stalled after mkdir+open installs into its own quarantined inode, never successor I2."""
    if not ml._PINNED_DIR_HANDLES:
        pytest.skip("requires POSIX dir_fd support")

    lock_path = tmp_path / "resource.lock"
    c1_opened_fd = threading.Event()
    c2_acquired = threading.Event()
    real_rename = os.rename
    c1_stalled = False

    def hooked_rename(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal c1_stalled
        if dst == OWNER_DIR_NAME and dst_dir_fd is not None and not c1_stalled:
            c1_stalled = True
            c1_opened_fd.set()
            assert c2_acquired.wait(timeout=5.0)
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr("os.rename", hooked_rename)

    c1_outcome: list[object] = []

    def run_c1() -> None:
        try:
            c1_outcome.append(acquire_mkdir_lock(lock_path, timeout=0.05, poll_interval=0.01))
        except MkdirLockTimeoutError as exc:
            c1_outcome.append(exc)

    t1 = threading.Thread(target=run_c1)
    t1.start()
    assert c1_opened_fd.wait(timeout=5.0)

    # C2 quarantines C1's empty I1 and acquires I2 with its own .owner/.
    c2 = acquire_mkdir_lock(lock_path, timeout=0.5, is_stale=lambda _p: True)
    c2_acquired.set()
    t1.join(timeout=5.0)

    try:
        assert len(c1_outcome) == 1
        assert isinstance(c1_outcome[0], MkdirLockTimeoutError)
        assert lock_path.is_dir()
        rec = json.loads(
            (lock_path / OWNER_DIR_NAME / OWNER_RECORD_NAME).read_text(encoding="utf-8")
        )
        assert rec["token"] == c2.token
        assert c2.ino == os.lstat(lock_path).st_ino
    finally:
        assert c2.release() is True


def test_strict_scope_fails_closed_on_missing_boot_id_or_pidns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing boot_id or Linux pidns fails closed instead of probing local PIDs."""
    lock_path = tmp_path / "strict.lock"
    lock_path.mkdir()
    _write_owner_record(
        lock_path,
        {
            "version": 1,
            "token": "missing-pidns",
            "host": platform.node(),
            "boot_id": local_boot_id(),
            "machine_id": local_machine_id(),
            "pidns": None,
            "pid": 2147483647,
            "create_time": 100.0,
        },
    )
    monkeypatch.setattr("metaproc.io.process_liveness.local_pidns", lambda: "pid:[4026531836]")
    with pytest.raises(MkdirLockTimeoutError):
        acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)
    assert release_mkdir_lock(lock_path) is True

    lock_path.mkdir()
    _write_owner_record(
        lock_path,
        {
            "version": 1,
            "token": "missing-boot",
            "host": platform.node(),
            "boot_id": None,
            "pidns": "pid:[4026531836]",
            "pid": 2147483647,
            "create_time": 100.0,
        },
    )
    with pytest.raises(MkdirLockTimeoutError):
        acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)
    assert release_mkdir_lock(lock_path) is True


def test_boot_time_fallback_tolerance() -> None:
    """boot:<int> fallback tolerates +-5s jitter while UUID boot IDs require exact equality."""
    assert boot_ids_match("boot:1700000000", "boot:1700000001") is True
    assert boot_ids_match("boot:1700000000", "boot:1700000005") is True
    assert boot_ids_match("boot:1700000000", "boot:1700000006") is False
    assert (
        boot_ids_match(
            "11111111-2222-3333-4444-555555555555", "11111111-2222-3333-4444-555555555555"
        )
        is True
    )
    assert (
        boot_ids_match(
            "11111111-2222-3333-4444-555555555555", "aaaaaaaa-2222-3333-4444-555555555555"
        )
        is False
    )
    assert boot_ids_match("boot:1700000000", "11111111-2222-3333-4444-555555555555") is False


def test_lease_release_raises_oserror_on_unreadable_or_corrupted_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Token/inode-bound lease.release() raises OSError on corrupted or unreadable held locks."""
    lock_path = tmp_path / "corrupt.lock"
    lease = acquire_mkdir_lock(lock_path, timeout=0.1)

    # 1. Unexpected subdirectory injected inside our held lock raises OSError.
    foreign = lock_path / "unexpected_subdir"
    foreign.mkdir()
    with pytest.raises(OSError, match="unexpected subdirectory"):
        lease.release()
    foreign.rmdir()

    # 2. Unreadable lock (EACCES during os.open -> ino=0, kind="unexpected") raises OSError.
    real_open = os.open

    def deny_lock_open(
        path: os.PathLike[str] | str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if Path(path) == lock_path:
            raise PermissionError("simulated EACCES")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr("os.open", deny_lock_open)
    with pytest.raises(OSError, match="simulated EACCES"):
        lease.release()
    monkeypatch.setattr("os.open", real_open)

    # Clean up cleanly once restored.
    assert lease.release() is True


def test_multiprocess_counter_oracle_no_lost_updates(tmp_path: Path) -> None:
    """Multi-process non-atomic read-yield-write counter under mkdir_lock loses zero updates."""
    lock_path = tmp_path / "counter.lock"
    counter_path = tmp_path / "counter.txt"
    counter_path.write_text("0", encoding="utf-8")

    workers = 4
    increments_per_worker = 15
    worker_script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from metaproc.io.mkdir_lock import mkdir_lock\n"
        "lock_p, cnt_p, n = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])\n"
        "for _ in range(n):\n"
        "    with mkdir_lock(lock_p, timeout=20.0, poll_interval=0.005):\n"
        "        val = int(cnt_p.read_text(encoding='utf-8'))\n"
        "        time.sleep(0.002)\n"
        "        cnt_p.write_text(str(val + 1), encoding='utf-8')\n"
    )

    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                worker_script,
                str(lock_path),
                str(counter_path),
                str(increments_per_worker),
            ],
        )
        for _ in range(workers)
    ]
    for proc in procs:
        assert proc.wait(timeout=30.0) == 0

    assert int(counter_path.read_text(encoding="utf-8")) == workers * increments_per_worker
    assert not lock_path.exists()


def test_pruned_owner_staging_dir_cleans_up_empty_lock_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing/pruned .owner-* never strands an empty lock_path and waiter recovers cleanly."""
    lock_path = tmp_path / "resource.lock"

    # 1. With timeout=0.0, if prepared_owner_dir vanished before install, empty lock_path is
    #    cleaned up via os.rmdir rather than stranded forever.
    real_prepare = ml._prepare_owner_dir

    def vanish_after_prepare(path: Path, tok: str) -> tuple[Path, float, float]:
        prepared, fs_t, mono_t = real_prepare(path, tok)
        ml._remove_detached_lock_dir(prepared)
        return prepared, fs_t, mono_t

    monkeypatch.setattr(ml, "_prepare_owner_dir", vanish_after_prepare)
    with pytest.raises(MkdirLockTimeoutError):
        acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)
    monkeypatch.setattr(ml, "_prepare_owner_dir", real_prepare)
    assert not lock_path.exists(), "empty lock_path was stranded after ENOENT on .owner install"

    # 2. With non-zero timeout, waiter cleans up empty lock_path, recreates prepared_owner_dir,
    #    and acquires successfully on the next iteration.
    vanished_once = False

    def vanish_once(path: Path, tok: str) -> tuple[Path, float, float]:
        nonlocal vanished_once
        prepared, fs_t, mono_t = real_prepare(path, tok)
        if not vanished_once:
            vanished_once = True
            ml._remove_detached_lock_dir(prepared)
        return prepared, fs_t, mono_t

    monkeypatch.setattr(ml, "_prepare_owner_dir", vanish_once)
    lease = acquire_mkdir_lock(lock_path, timeout=0.5, poll_interval=0.01, stale_after=None)
    monkeypatch.setattr(ml, "_prepare_owner_dir", real_prepare)
    try:
        assert vanished_once is True
        assert (lock_path / OWNER_DIR_NAME / OWNER_RECORD_NAME).is_file()
    finally:
        assert lease.release() is True

    # 3. Wait loop periodically refreshes prepared_owner_dir mtime so shorter-timeout
    #    contenders never prune an active waiter's staging directory.
    holder = acquire_mkdir_lock(lock_path, timeout=0.5, stale_after=None)
    staging_dirs: list[Path] = []

    def track_and_backdate_prepare(path: Path, tok: str) -> tuple[Path, float, float]:
        prepared, fs_t, mono_t = real_prepare(path, tok)
        old = time.time() - 1000
        os.utime(prepared, (old, old))
        staging_dirs.append(prepared)
        return prepared, fs_t, mono_t

    monkeypatch.setattr(ml, "_prepare_owner_dir", track_and_backdate_prepare)
    monkeypatch.setattr(ml, "_OWNER_REFRESH_INTERVAL_S", 0.01)

    def release_soon() -> None:
        time.sleep(0.05)
        holder.release()

    t = threading.Thread(target=release_soon)
    t.start()
    refreshed_lease = acquire_mkdir_lock(
        lock_path, timeout=0.5, poll_interval=0.01, stale_after=None
    )
    t.join(timeout=5.0)
    try:
        assert len(staging_dirs) == 1
        # The staging dir was refreshed before install (its mtime is now recent, not -1000s).
        owner_st = os.lstat(lock_path / OWNER_DIR_NAME)
        assert (time.time() - owner_st.st_mtime) < 60.0
    finally:
        assert refreshed_lease.release() is True


def test_orphaned_quarantine_wrapper_recovers_after_retention_during_contention(
    tmp_path: Path,
) -> None:
    """Expired orphaned Q wrapper is pruned during contention; fresh Q still blocks."""
    lock_path = tmp_path / "resource.lock"
    lock_path.mkdir()
    _write_owner_record(
        lock_path,
        {
            "version": 1,
            "token": "orphantok1",
            "host": platform.node(),
            "boot_id": local_boot_id(),
            "machine_id": local_machine_id(),
            "pidns": local_pidns(),
            "timens": local_timens(),
            "pid": 2147483647,
            "create_time": 1.0,
        },
    )
    # 1. Fresh orphaned Q wrapper (age < retention_s) must NOT be pruned (ABA safety).
    q_dir = tmp_path / ".resource.lock.stale-orphantok1"
    q_dir.mkdir()
    (q_dir / _lock_fs.QUARANTINED_SENTINEL).write_text("quarantined\n", encoding="utf-8")
    with pytest.raises(MkdirLockTimeoutError):
        acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)
    assert q_dir.is_dir()

    # 2. Once Q is older than retention_s, contention pruning removes Q and recovers the lock.
    old = time.time() - 10_000
    os.utime(q_dir, (old, old))
    lease = acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=None)
    try:
        assert (lock_path / OWNER_DIR_NAME / OWNER_RECORD_NAME).is_file()
        assert (
            q_dir / _lock_fs.QUARANTINE_PAYLOAD_DIR / OWNER_DIR_NAME / OWNER_RECORD_NAME
        ).is_file()
    finally:
        assert lease.release() is True


def test_unreadable_owner_record_fails_closed_as_unexpected(tmp_path: Path) -> None:
    """EACCES on .owner/record.json fails closed as unexpected instead of owner=None."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("chmod 000 does not deny root")

    lock_path = tmp_path / "unreadable.lock"
    lease = acquire_mkdir_lock(lock_path, timeout=0.1, stale_after=None)
    record_file = lock_path / OWNER_DIR_NAME / OWNER_RECORD_NAME
    record_file.chmod(0o000)
    old = time.time() - 600
    os.utime(lock_path, (old, old))
    try:
        insp = ml._inspect_lock_path(lock_path)
        assert insp.kind == "unexpected"
        with pytest.raises(MkdirLockTimeoutError):
            acquire_mkdir_lock(lock_path, timeout=0.0, stale_after=0.0)
        with pytest.raises(OSError, match="cannot open"):
            release_mkdir_lock(lock_path)
    finally:
        record_file.chmod(0o644)
        assert lease.release() is True


def test_release_into_retained_tombstone_refuses_symlink_wrapper(tmp_path: Path) -> None:
    """Timed release refuses a symlink planted at .<name>.stale-<token> without touching target."""
    lock_path = tmp_path / "resource.lock"
    lease = acquire_mkdir_lock(lock_path, timeout=0.5, stale_after=60.0)
    assert lease.token is not None

    victim = tmp_path / "victim_dir"
    victim.mkdir()
    tombstone_link = tmp_path / f".resource.lock.stale-{lease.token}"
    tombstone_link.symlink_to(victim, target_is_directory=True)
    try:
        with pytest.raises(OSError, match="symlink|non-directory"):
            lease.release()
        assert list(victim.iterdir()) == []
        assert lock_path.is_dir()
    finally:
        tombstone_link.unlink()
        assert lease.release() is True
