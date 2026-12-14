"""Tests for the standalone 1-syscall rename directory mutex and stdlib liveness."""

from __future__ import annotations

import ast
import json
import os
import platform
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from metaproc.io import mkdir_lock as ml
from metaproc.io.mkdir_lock import (
    OWNER_FILE_NAME,
    QUARANTINE_RETENTION_S,
    DirLock,
    LockTimeoutError,
    MkdirLockLease,
    MkdirLockTimeoutError,
    acquire_dir_lock,
    acquire_mkdir_lock,
    dir_lock,
    mkdir_lock,
    release_dir_lock,
    release_mkdir_lock,
)


def _write_owner_record(lock_path: Path, payload: dict[str, object]) -> None:
    lock_path.mkdir(parents=True, exist_ok=True)
    (lock_path / OWNER_FILE_NAME).write_text(json.dumps(payload), encoding="utf-8")


def _dead_owner_record(token: str) -> dict[str, object]:
    return {
        "version": 2,
        "token": token,
        "host": platform.node(),
        "boot_id": ml._local_boot_id(),
        "pidns": ml._local_pidns(),
        "pid": 2147483647,
        "create_time": 1.0,
    }


def test_mkdir_lock_is_pure_stdlib_and_consumer_agnostic() -> None:
    """mkdir_lock.py imports only Python stdlib and mentions no project-specific names."""
    source_path = Path(ml.__file__)
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(source_path))

    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative imports break standalone reuse"
            assert node.module is not None
            imported_roots.add(node.module.split(".", 1)[0])

    non_stdlib = imported_roots - sys.stdlib_module_names
    assert not non_stdlib, f"non-stdlib imports found in mkdir_lock.py: {sorted(non_stdlib)}"

    lower = source.lower()
    for forbidden in (
        "metaproc",
        "strif",
        "tbd",
        "psutil",
        "orchestrator_lease",
        "slot_coordinator",
        "run_process",
    ):
        assert forbidden not in lower, f"extraneous reference {forbidden!r} in mkdir_lock.py"

    assert MkdirLockTimeoutError is LockTimeoutError
    assert MkdirLockLease is DirLock
    assert acquire_mkdir_lock is acquire_dir_lock
    assert release_mkdir_lock is release_dir_lock
    assert mkdir_lock is dir_lock


def test_context_manager_releases_lock_and_leaves_parent_clean(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"

    with dir_lock(lock_path):
        assert lock_path.is_dir()
        assert (lock_path / OWNER_FILE_NAME).is_file()
        rec = json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))
        assert rec["version"] == 2
        assert rec["pid"] == os.getpid()
        assert rec["boot_id"] == ml._local_boot_id()
        assert isinstance(rec["create_time"], float)

    assert not lock_path.exists()
    assert list(tmp_path.iterdir()) == []


def test_split_lease_release_unlocks_path(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"

    lease = acquire_dir_lock(lock_path)
    assert isinstance(lease, DirLock)
    assert lock_path.is_dir()
    assert lease.token is not None
    assert lease.release() is True
    assert lease.release() is False
    assert not lock_path.exists()
    assert list(tmp_path.iterdir()) == []


def test_split_lease_times_out_with_rich_holder_diagnostics(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"

    with mkdir_lock(lock_path), pytest.raises(LockTimeoutError) as exc_info:
        acquire_mkdir_lock(lock_path, timeout=0.05, poll_interval=0.01)

    msg = str(exc_info.value)
    assert "0.05s" in msg
    assert f"pid={os.getpid()}" in msg
    assert f"host={platform.node()}" in msg
    assert "token=" in msg
    assert "age=" in msg
    assert "inspect the lock directory" in msg


def test_two_waiters_dead_reclaim_aba_never_admits_two_holders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two waiters racing on a dead lock's .stale-<token> cannot evict the winner's successor."""
    lock_path = tmp_path / "resource.lock"
    _write_owner_record(lock_path, _dead_owner_record("dead-token-0001"))

    w2_paused = threading.Event()
    w1_acquired = threading.Event()
    w2_finished = threading.Event()
    acquired: list[DirLock] = []
    errors: list[Exception] = []
    results_lock = threading.Lock()
    real_quarantine = ml._quarantine_dead_lock
    call_count = 0

    def gated_quarantine(
        path: Path, inspection: ml._LockInspection, *, deadline: float | None = None
    ) -> bool:
        nonlocal call_count
        with results_lock:
            call_count += 1
            num = call_count
        if num == 1:
            w2_paused.set()
            assert w1_acquired.wait(timeout=5.0)
        return real_quarantine(path, inspection, deadline=deadline)

    monkeypatch.setattr(ml, "_quarantine_dead_lock", gated_quarantine)

    def waiter2() -> None:
        try:
            lease = acquire_dir_lock(lock_path, timeout=0.15, poll_interval=0.01)
            with results_lock:
                acquired.append(lease)
        except LockTimeoutError as exc:
            with results_lock:
                errors.append(exc)
        finally:
            w2_finished.set()

    t2 = threading.Thread(target=waiter2)
    t2.start()
    assert w2_paused.wait(timeout=5.0)

    w1 = acquire_dir_lock(lock_path, timeout=0.5, poll_interval=0.01)
    with results_lock:
        acquired.append(w1)
    w1_acquired.set()
    t2.join(timeout=5.0)
    assert w2_finished.is_set()

    try:
        assert len(acquired) == 1, f"expected 1 holder, got {len(acquired)}"
        assert len(errors) == 1
        assert lock_path.is_dir()
        rec = json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))
        assert rec["token"] == w1.token
        tombstone = tmp_path / ".resource.lock.stale-dead-token-0001"
        assert (tombstone / OWNER_FILE_NAME).is_file()
    finally:
        for lease in acquired:
            lease.release()


def test_direct_rename_aba_tombstone_blocks_second_reclaimer(tmp_path: Path) -> None:
    """Even bypassing lstat, non-empty .stale-<token> blocks a stalled waiter's os.rename."""
    lock_path = tmp_path / "resource.lock"
    _write_owner_record(lock_path, _dead_owner_record("dead-aba-tok"))
    snap1 = ml._inspect_lock_path(lock_path)
    snap2 = ml._inspect_lock_path(lock_path)
    assert snap1.kind == "valid"

    assert ml._quarantine_dead_lock(lock_path, snap1) is True
    w1 = acquire_dir_lock(lock_path, timeout=0.1)
    try:
        assert ml._quarantine_dead_lock(lock_path, snap2) is False
        tombstone = tmp_path / ".resource.lock.stale-dead-aba-tok"
        with pytest.raises(OSError):
            os.rename(lock_path, tombstone)
        rec = json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))
        assert rec["token"] == w1.token
    finally:
        assert w1.release() is True


def test_evicted_holder_late_release_cannot_delete_successor_lock(tmp_path: Path) -> None:
    """Displaced holder releasing after replacement must not delete the successor's lock."""
    lock_path = tmp_path / "resource.lock"

    holder1 = acquire_dir_lock(lock_path, timeout=0.1)
    assert release_dir_lock(lock_path) is True
    holder2 = acquire_dir_lock(lock_path, timeout=0.1)

    try:
        assert holder1.release() is False
        assert lock_path.is_dir(), "displaced holder deleted successor's lock directory"

        with pytest.raises(LockTimeoutError):
            acquire_dir_lock(lock_path, timeout=0.0)
    finally:
        assert holder2.release() is True


def test_symlink_non_dir_and_foreign_dir_refused_fail_closed(tmp_path: Path) -> None:
    """Symlinks and regular files fail loud immediately; non-empty foreign dirs fail closed."""
    target = tmp_path / "target_dir"
    target.mkdir()
    sentinel = target / "keep.txt"
    sentinel.write_text("precious", encoding="utf-8")

    symlink_lock = tmp_path / "resource.lock"
    symlink_lock.symlink_to(target, target_is_directory=True)

    with pytest.raises(NotADirectoryError):
        acquire_dir_lock(symlink_lock, timeout=0.2, poll_interval=0.02)
    assert symlink_lock.is_symlink()
    assert sentinel.read_text(encoding="utf-8") == "precious"
    assert not any(p.name.startswith(".resource.lock.stage-") for p in tmp_path.iterdir())

    with pytest.raises(OSError, match="symlink"):
        release_dir_lock(symlink_lock)
    assert sentinel.read_text(encoding="utf-8") == "precious"

    regular = tmp_path / "file.lock"
    regular.write_text("not a dir", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        acquire_dir_lock(regular, timeout=0.2, poll_interval=0.01)
    assert regular.read_text(encoding="utf-8") == "not a dir"
    with pytest.raises(OSError, match="not a directory"):
        release_dir_lock(regular)

    nested_lock = tmp_path / "nested.lock"
    (nested_lock / "foreign_subdir").mkdir(parents=True)
    keep = nested_lock / "foreign_subdir" / "data.txt"
    keep.write_text("intact", encoding="utf-8")
    with pytest.raises(LockTimeoutError, match=OWNER_FILE_NAME):
        acquire_dir_lock(nested_lock, timeout=0.04, poll_interval=0.01)
    assert keep.read_text(encoding="utf-8") == "intact"
    with pytest.raises(OSError, match=OWNER_FILE_NAME):
        release_dir_lock(nested_lock)


def test_reclaim_dead_policy_and_live_host_stdlib_liveness(tmp_path: Path) -> None:
    """Verify real stdlib process liveness (self, exited child, zombie, recycled, EPERM, scope)."""
    lock_path = tmp_path / "scoped.lock"
    my_create_time = ml._process_create_time(os.getpid())
    assert my_create_time is not None
    assert ml._local_boot_id() is not None
    assert ml._probe_local_pid(os.getpid(), expected_create_time=my_create_time) is True

    # 1. Dead same-scope PID with reclaim_dead=False -> NEVER reclaimed.
    _write_owner_record(lock_path, _dead_owner_record("dead-no-reclaim"))
    with pytest.raises(LockTimeoutError):
        acquire_dir_lock(lock_path, timeout=0.0, reclaim_dead=False)
    assert lock_path.is_dir()

    # 2. Same dead local PID with reclaim_dead=True (default) -> reclaimed immediately.
    lease = acquire_dir_lock(lock_path, timeout=0.0)
    assert lease.release() is True

    # 3. Live subprocess -> NOT reclaimed; once exited (even while zombie/unreaped) -> reclaimed.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.05)"])
    child_ct = ml._process_create_time(child.pid)
    assert ml._probe_local_pid(child.pid, expected_create_time=child_ct) is True
    # Wait for child to exit WITHOUT reaping it yet (zombie state on POSIX).
    deadline = time.monotonic() + 5.0
    while ml._probe_local_pid(child.pid, expected_create_time=child_ct) is True:
        assert time.monotonic() < deadline, "child did not exit in time"
        time.sleep(0.01)
    assert ml._probe_local_pid(child.pid, expected_create_time=child_ct) is False
    _write_owner_record(
        lock_path,
        {
            "version": 2,
            "token": "exited-child-tok",
            "host": platform.node(),
            "boot_id": ml._local_boot_id(),
            "pidns": ml._local_pidns(),
            "pid": child.pid,
            "create_time": child_ct,
        },
    )
    try:
        lease = acquire_dir_lock(lock_path, timeout=0.0)
        assert lease.release() is True
    finally:
        child.wait(timeout=5.0)
    assert ml._probe_local_pid(child.pid, expected_create_time=child_ct) is False

    # 4. Live same-scope PID -> NEVER evicted by age even if backdated hours.
    _write_owner_record(
        lock_path,
        {
            "version": 2,
            "token": "live-local-1",
            "host": platform.node(),
            "boot_id": ml._local_boot_id(),
            "pidns": ml._local_pidns(),
            "pid": os.getpid(),
            "create_time": my_create_time,
        },
    )
    old = time.time() - 7200
    os.utime(lock_path, (old, old))
    with pytest.raises(LockTimeoutError):
        acquire_dir_lock(lock_path, timeout=0.0)
    assert release_dir_lock(lock_path) is True

    # 5. Recycled PID (live PID with mismatched create_time) -> proven dead -> reclaimed.
    _write_owner_record(
        lock_path,
        {
            "version": 2,
            "token": "recycled-pid-1",
            "host": platform.node(),
            "boot_id": ml._local_boot_id(),
            "pidns": ml._local_pidns(),
            "pid": os.getpid(),
            "create_time": my_create_time - 30.0,
        },
    )
    lease = acquire_dir_lock(lock_path, timeout=0.0)
    assert lease.release() is True

    # 6. Other-user live PID (PID 1 on POSIX, EPERM) -> fail-closed alive (True).
    if sys.platform in {"darwin", "linux"}:
        assert ml._probe_local_pid(1) is True

    # 7. Mismatched host, boot_id, or pidns -> unknown (fail closed).
    for label, overrides in [
        ("remote-host", {"host": "other-host.example"}),
        ("other-boot", {"boot_id": "different-boot-uuid"}),
        ("other-pidns", {"pidns": "pid:[9999999999]"}),
    ]:
        record = _dead_owner_record(f"scope-{label}")
        record.update(overrides)
        _write_owner_record(lock_path, record)
        with pytest.raises(LockTimeoutError):
            acquire_dir_lock(lock_path, timeout=0.0)
        assert release_dir_lock(lock_path) is True


def test_stdlib_liveness_edge_cases_and_linux_proc_stat_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validate boolean/non-positive PIDs, Linux /proc/pid/stat parsing, unsupported OS, boot_id."""
    assert ml._probe_local_pid(True) is False
    assert ml._probe_local_pid(False) is False
    assert ml._probe_local_pid(0) is False
    assert ml._probe_local_pid(-10) is False

    # Linux /proc/<pid>/stat parser handles spaces and nested parentheses inside (comm).
    tricky_stat = "1234 (my (weird) proc) S " + " ".join(["0"] * 18) + " 500 0 0"
    assert ml._parse_linux_proc_stat(tricky_stat, clk_tck=100, boot_time_s=1000) == (True, 1005.0)
    zombie_stat = "1234 (defunct (1)) Z " + " ".join(["0"] * 18) + " 500 0 0"
    assert ml._parse_linux_proc_stat(zombie_stat, clk_tck=100, boot_time_s=1000) == (False, None)

    # Unsupported OS fails closed (returns None, never False).
    monkeypatch.setattr(sys, "platform", "plan9")
    assert ml._probe_local_pid(os.getpid()) is None
    monkeypatch.undo()

    # Boot ID comparison: +-5s tolerance for boot:<int>, exact equality for UUIDs.
    assert ml._boot_ids_match("boot:1700000000", "boot:1700000001") is True
    assert ml._boot_ids_match("boot:1700000000", "boot:1700000005") is True
    assert ml._boot_ids_match("boot:1700000000", "boot:1700000006") is False
    assert (
        ml._boot_ids_match(
            "11111111-2222-3333-4444-555555555555", "11111111-2222-3333-4444-555555555555"
        )
        is True
    )
    assert (
        ml._boot_ids_match(
            "11111111-2222-3333-4444-555555555555", "aaaaaaaa-2222-3333-4444-555555555555"
        )
        is False
    )
    assert ml._boot_ids_match("boot:1700000000", "11111111-2222-3333-4444-555555555555") is False

    # Missing boot_id or Linux pidns fails closed instead of probing local PIDs.
    lock_path = tmp_path / "strict.lock"
    _write_owner_record(
        lock_path,
        {
            "version": 2,
            "token": "missing-pidns",
            "host": platform.node(),
            "boot_id": ml._local_boot_id(),
            "pidns": None,
            "pid": 2147483647,
            "create_time": 100.0,
        },
    )
    monkeypatch.setattr(ml, "_local_pidns", lambda: "pid:[4026531836]")
    with pytest.raises(LockTimeoutError):
        acquire_dir_lock(lock_path, timeout=0.0)
    assert release_dir_lock(lock_path) is True

    _write_owner_record(
        lock_path,
        {
            "version": 2,
            "token": "missing-boot",
            "host": platform.node(),
            "boot_id": None,
            "pidns": "pid:[4026531836]",
            "pid": 2147483647,
            "create_time": 100.0,
        },
    )
    with pytest.raises(LockTimeoutError):
        acquire_dir_lock(lock_path, timeout=0.0)
    assert release_dir_lock(lock_path) is True


def test_quarantine_retention_and_scaled_flat_sidecar_pruning(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"
    _write_owner_record(lock_path, _dead_owner_record("deadtok1"))
    old = time.time() - 3600
    os.utime(lock_path, (old, old))

    expired_stale = tmp_path / ".resource.lock.stale-expiredtok"
    _write_owner_record(expired_stale, _dead_owner_record("expiredtok"))
    expired_rel = tmp_path / ".resource.lock.rel-oldrel"
    _write_owner_record(expired_rel, _dead_owner_record("oldrel"))
    expired_stage = tmp_path / ".resource.lock.stage-crashed"
    _write_owner_record(expired_stage, _dead_owner_record("crashed"))
    expired_mtime = time.time() - (QUARANTINE_RETENTION_S + 60)
    for sidecar in (expired_stale, expired_rel, expired_stage):
        os.utime(sidecar, (expired_mtime, expired_mtime))

    external_target = tmp_path / "external_target"
    external_target.mkdir()
    (external_target / "keep.txt").write_text("safe", encoding="utf-8")
    symlink_tombstone = tmp_path / ".resource.lock.stale-symlinked"
    symlink_tombstone.symlink_to(external_target, target_is_directory=True)

    lease = acquire_dir_lock(lock_path, timeout=0.0)
    try:
        fresh_tombstone = tmp_path / ".resource.lock.stale-deadtok1"
        assert fresh_tombstone.is_dir()
        assert (fresh_tombstone / OWNER_FILE_NAME).is_file()
        assert not expired_stale.exists()
        assert not expired_rel.exists()
        assert not expired_stage.exists()
        assert symlink_tombstone.is_symlink()
        assert (external_target / "keep.txt").read_text(encoding="utf-8") == "safe"
    finally:
        lease.release()

    long_kept = tmp_path / ".resource.lock.stale-kept-long"
    _write_owner_record(long_kept, _dead_owner_record("kept-long"))
    os.utime(long_kept, (time.time() - 400, time.time() - 400))
    long_expired = tmp_path / ".resource.lock.stale-expired-long"
    _write_owner_record(long_expired, _dead_owner_record("expired-long"))
    os.utime(long_expired, (time.time() - 950, time.time() - 950))

    with dir_lock(lock_path, timeout=600.0):
        assert long_kept.is_dir()
        assert not long_expired.exists()


def test_lost_nfs_rename_reply_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If os.rename succeeds on the server then raises ENOENT on replay, waiter recognizes win."""
    lock_path = tmp_path / "nfs.lock"
    real_rename = os.rename
    dropped_once = False

    def drop_first_reply(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal dropped_once
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(dst) == lock_path and not dropped_once:
            dropped_once = True
            raise FileNotFoundError("simulated lost NFSv3 RENAME reply on retransmit")

    monkeypatch.setattr("os.rename", drop_first_reply)
    lease = acquire_dir_lock(lock_path, timeout=0.0)
    monkeypatch.setattr("os.rename", real_rename)
    try:
        assert dropped_once is True
        assert lock_path.is_dir()
        rec = json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))
        assert rec["token"] == lease.token
        assert lease.ino == os.lstat(lock_path).st_ino
    finally:
        assert lease.release() is True


def test_pruned_stage_dir_refreshes_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Active waiter refreshes its stage_dir mtime and recovers cleanly if stage_dir vanishes."""
    lock_path = tmp_path / "resource.lock"
    real_prepare = ml._prepare_stage_dir

    vanished_once = False

    def vanish_once(path: Path, tok: str) -> tuple[Path, os.stat_result]:
        nonlocal vanished_once
        stage, st = real_prepare(path, tok)
        if not vanished_once:
            vanished_once = True
            ml._remove_flat_dir(stage)
        return stage, st

    monkeypatch.setattr(ml, "_prepare_stage_dir", vanish_once)
    lease = acquire_dir_lock(lock_path, timeout=0.5, poll_interval=0.01)
    monkeypatch.setattr(ml, "_prepare_stage_dir", real_prepare)
    try:
        assert vanished_once is True
        assert (lock_path / OWNER_FILE_NAME).is_file()
    finally:
        assert lease.release() is True

    holder = acquire_dir_lock(lock_path, timeout=0.5)
    stage_dirs: list[Path] = []
    refreshed_event = threading.Event()
    real_touch = ml._touch_dir_nofollow

    def track_and_backdate(path: Path, tok: str) -> tuple[Path, os.stat_result]:
        stage, st = real_prepare(path, tok)
        old = time.time() - 1000
        os.utime(stage, (old, old))
        stage_dirs.append(stage)
        return stage, st

    def hooked_touch(path: Path) -> bool:
        ok = real_touch(path)
        if path in stage_dirs:
            refreshed_event.set()
        return ok

    monkeypatch.setattr(ml, "_prepare_stage_dir", track_and_backdate)
    monkeypatch.setattr(ml, "_touch_dir_nofollow", hooked_touch)
    monkeypatch.setattr(ml, "_STAGE_REFRESH_INTERVAL_S", 0.01)

    def release_after_refresh() -> None:
        assert refreshed_event.wait(timeout=5.0)
        holder.release()

    t = threading.Thread(target=release_after_refresh)
    t.start()
    refreshed_lease = acquire_dir_lock(lock_path, timeout=5.0, poll_interval=0.01)
    t.join(timeout=5.0)
    try:
        assert refreshed_event.is_set()
        assert len(stage_dirs) == 1
        assert (time.time() - os.lstat(lock_path).st_mtime) < 60.0
    finally:
        assert refreshed_lease.release() is True


def test_windows_transient_permission_error_retries_acquire_release_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "resource.lock"
    real_rename = os.rename
    real_rmdir = os.rmdir
    acquire_attempts = 0
    release_attempts = 0
    rmdir_attempts = 0

    def flaky_rename(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal acquire_attempts, release_attempts
        if Path(dst) == lock_path and acquire_attempts < 2:
            acquire_attempts += 1
            raise PermissionError("simulated WinError 5 on acquire")
        if Path(src) == lock_path and release_attempts < 2:
            release_attempts += 1
            raise PermissionError("simulated WinError 32 on release")
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    def flaky_rmdir(path: os.PathLike[str] | str, *, dir_fd: int | None = None) -> None:
        nonlocal rmdir_attempts
        if ".rel-" in Path(path).name and rmdir_attempts < 2:
            rmdir_attempts += 1
            raise PermissionError("simulated WinError 32 on cleanup rmdir")
        real_rmdir(path, dir_fd=dir_fd)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("os.rename", flaky_rename)
    monkeypatch.setattr("os.rmdir", flaky_rmdir)

    lease = acquire_dir_lock(lock_path, timeout=0.5, poll_interval=0.01)
    assert acquire_attempts == 2
    assert lease.release() is True
    assert release_attempts == 2
    assert rmdir_attempts == 2
    assert not lock_path.exists()

    def always_denied(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        if Path(dst) == lock_path:
            raise PermissionError("persistent WinError 5")
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr("os.rename", always_denied)
    with pytest.raises(LockTimeoutError, match="transient permission error"):
        acquire_dir_lock(lock_path, timeout=0.04, poll_interval=0.01)


def test_local_stale_fd_inspection_race_never_synthesizes_unexpected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Waiter holding an old dir_fd across H1 release + H2 acquire returns absent (B2 guard)."""
    lock_path = tmp_path / "resource.lock"
    h1 = acquire_dir_lock(lock_path, timeout=0.5)

    w1_in_scan = threading.Event()
    h2_active = threading.Event()
    real_read_owner = ml._read_owner_file_fd
    paused = False

    def hooked_read_owner(dir_fd: int) -> tuple[str, dict[str, object] | None, str]:
        nonlocal paused
        if not paused:
            paused = True
            w1_in_scan.set()
            assert h2_active.wait(timeout=5.0)
        return real_read_owner(dir_fd)

    monkeypatch.setattr(ml, "_read_owner_file_fd", hooked_read_owner)
    inspections: list[ml._LockInspection] = []
    t = threading.Thread(target=lambda: inspections.append(ml._inspect_lock_path(lock_path)))
    t.start()
    assert w1_in_scan.wait(timeout=5.0)

    assert h1.release() is True
    h2 = acquire_dir_lock(lock_path, timeout=0.5)
    h2_active.set()
    t.join(timeout=5.0)

    try:
        assert len(inspections) == 1
        assert inspections[0].kind == "absent"
        rec = json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))
        assert rec["token"] == h2.token
    finally:
        assert h2.release() is True


def test_lease_release_raises_oserror_on_unreadable_lock_and_owner_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EACCES on lock_path (A6) or owner.json (C4) fails closed as unexpected and raises OSError."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("chmod 000 does not deny root")

    lock_path = tmp_path / "unreadable.lock"
    lease = acquire_dir_lock(lock_path, timeout=0.1)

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

    owner_file = lock_path / OWNER_FILE_NAME
    owner_file.chmod(0o000)
    try:
        insp = ml._inspect_lock_path(lock_path)
        assert insp.kind == "unexpected"
        with pytest.raises(LockTimeoutError, match="cannot open"):
            acquire_dir_lock(lock_path, timeout=0.0)
        with pytest.raises(OSError, match="cannot open"):
            lease.release()
    finally:
        owner_file.chmod(0o644)
        assert lease.release() is True


def test_orphaned_stale_tombstone_recovers_after_retention_during_contention(
    tmp_path: Path,
) -> None:
    """Expired non-empty .stale-<token> is pruned during contention; fresh one blocks."""
    lock_path = tmp_path / "resource.lock"
    _write_owner_record(lock_path, _dead_owner_record("orphantok1"))

    q_dir = tmp_path / ".resource.lock.stale-orphantok1"
    _write_owner_record(q_dir, _dead_owner_record("orphantok1"))
    with pytest.raises(LockTimeoutError):
        acquire_dir_lock(lock_path, timeout=0.0)
    assert q_dir.is_dir()

    old = time.time() - 10_000
    os.utime(q_dir, (old, old))
    lease = acquire_dir_lock(lock_path, timeout=0.0)
    try:
        assert (lock_path / OWNER_FILE_NAME).is_file()
        assert (q_dir / OWNER_FILE_NAME).is_file()
    finally:
        assert lease.release() is True


def test_threaded_and_multiprocess_mutual_exclusion_counter_oracle(tmp_path: Path) -> None:
    """Both multi-thread and multi-process read-yield-write counters lose zero updates."""
    thread_lock = tmp_path / "thread.lock"
    shared = [0]

    def bump_threads() -> None:
        for _ in range(15):
            with dir_lock(thread_lock, timeout=10.0, poll_interval=0.002):
                val = shared[0]
                time.sleep(0.001)
                shared[0] = val + 1

    threads = [threading.Thread(target=bump_threads) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
    assert shared[0] == 60
    assert not thread_lock.exists()

    lock_path = tmp_path / "counter.lock"
    counter_path = tmp_path / "counter.txt"
    counter_path.write_text("0", encoding="utf-8")

    workers = 4
    increments_per_worker = 15
    worker_script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from metaproc.io.mkdir_lock import dir_lock\n"
        "lock_p, cnt_p, n = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])\n"
        "for _ in range(n):\n"
        "    with dir_lock(lock_p, timeout=20.0, poll_interval=0.005):\n"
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
