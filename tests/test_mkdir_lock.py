"""Tests for the standalone 1-syscall rename directory mutex and stdlib liveness."""

from __future__ import annotations

import ast
import errno
import json
import os
import platform
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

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


def _dead_owner_record(token: str, *, lock_name: str | None = None) -> dict[str, object]:
    rec: dict[str, object] = {
        "version": 2,
        "token": token,
        "host": platform.node(),
        "boot_id": ml._local_boot_id(),
        "machine_id": ml._local_machine_id(),
        "pidns": ml._local_pidns(),
        "timens": ml._local_timens(),
        "pid": 2147483647,
        "create_time": 1.0,
    }
    if lock_name is not None:
        rec["lock_name"] = lock_name
    return rec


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

    # The machine-id HMAC message is the one cross-implementation constant: every writer
    # on a machine derives the same `machine_id` from it.
    lower = source.lower().replace('b"strif.mkdir_lock/v1.0 machine_id"', "")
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
            "machine_id": ml._local_machine_id(),
            "pidns": ml._local_pidns(),
            "timens": ml._local_timens(),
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
            "machine_id": ml._local_machine_id(),
            "pidns": ml._local_pidns(),
            "timens": ml._local_timens(),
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
            "machine_id": ml._local_machine_id(),
            "pidns": ml._local_pidns(),
            "timens": ml._local_timens(),
            "pid": os.getpid(),
            "create_time": my_create_time - 30.0,
        },
    )
    lease = acquire_dir_lock(lock_path, timeout=0.0)
    assert lease.release() is True

    # 6. Other-user live PID (PID 1 on POSIX, EPERM) -> fail-closed alive (True).
    if sys.platform in {"darwin", "linux"}:
        assert ml._probe_local_pid(1) is True

    # 7. Mismatched host, machine id, pidns, or timens, or a boot-id mismatch that does
    # not prove an earlier boot of this machine -> unknown (fail closed).
    for label, overrides in [
        ("remote-host", {"host": "other-host.example"}),
        ("other-machine", {"machine_id": "f" * 32}),
        ("other-pidns", {"pidns": "pid:[9999999999]"}),
        ("other-timens", {"timens": "time:[9999999999]"}),
        ("fallback-boot", {"boot_id": "boot:1700000000"}),
    ]:
        record = _dead_owner_record(f"scope-{label}")
        record.update(overrides)
        _write_owner_record(lock_path, record)
        with pytest.raises(LockTimeoutError):
            acquire_dir_lock(lock_path, timeout=0.0)
        assert release_dir_lock(lock_path) is True


def _canonical_boot_id(uuid: str) -> str:
    """A boot id as this platform's kernel writes it: upper case on macOS, else lower case."""
    return uuid.upper() if sys.platform == "darwin" else uuid


# Hex letters, so the letter-case variants below differ from the canonical form.
_EARLIER_BOOT_ID = _canonical_boot_id("aaaaaaaa-2222-4333-8444-55555555bbbb")
_CURRENT_BOOT_ID = _canonical_boot_id("22222222-3333-4444-8555-666666666666")


_MACHINE_ID = "0123456789abcdef0123456789abcdef"
_INITIAL_PIDNS = "pid:[4026531836]"
_CONTAINER_PIDNS = "pid:[4026532312]"


def test_lock_held_when_the_host_went_down_is_reclaimed_after_a_reboot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("platform.node", lambda: "build-host")
    monkeypatch.setattr(ml, "_local_boot_id", lambda: _CURRENT_BOOT_ID)
    monkeypatch.setattr(ml, "_local_machine_id", lambda: _MACHINE_ID)
    if sys.platform.startswith("linux"):
        # An earlier boot is proven only in the host's own PID namespace.
        monkeypatch.setattr(ml, "_local_pidns", lambda **_kw: _INITIAL_PIDNS)
    lock_path = tmp_path / "rebooted.lock"
    record = _dead_owner_record("held-at-reboot")
    record["boot_id"] = _EARLIER_BOOT_ID
    _write_owner_record(lock_path, record)

    lease = acquire_dir_lock(lock_path, timeout=0.0)
    assert lease.release() is True


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux PID namespaces")
def test_container_lock_from_an_earlier_boot_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strif review M1: a container's lock never proves an earlier boot.

    Containers started from one image share a machine id, and a container recreated
    after a reboot can show the same PID namespace inode, so a live container's lock
    looked like a leftover of an earlier boot. It is unknown: kept for the operator.
    """
    monkeypatch.setattr("platform.node", lambda: "build-host")
    monkeypatch.setattr(ml, "_local_boot_id", lambda: _CURRENT_BOOT_ID)
    monkeypatch.setattr(ml, "_local_machine_id", lambda: _MACHINE_ID)
    monkeypatch.setattr(ml, "_local_pidns", lambda **_kw: _CONTAINER_PIDNS)
    lock_path = tmp_path / "container.lock"
    record = _dead_owner_record("container-at-reboot")
    assert record["pidns"] == _CONTAINER_PIDNS
    record["boot_id"] = _EARLIER_BOOT_ID
    _write_owner_record(lock_path, record)

    assert ml._probe_owner_liveness(record) is None
    with pytest.raises(LockTimeoutError):
        acquire_dir_lock(lock_path, timeout=0.0)
    assert release_dir_lock(lock_path) is True


@pytest.mark.parametrize(
    ("host", "overrides"),
    [
        pytest.param("localhost", {}, id="generic-host-name"),
        # Strif review N5: the kernel's default node name, and an empty one.
        pytest.param("(none)", {}, id="kernel-default-host-name"),
        pytest.param("", {}, id="empty-host-name"),
        # Strif review N1: the earlier boot written in another form may be this boot.
        pytest.param(
            "build-host", {"boot_id": _EARLIER_BOOT_ID.swapcase()}, id="other-letter-case"
        ),
        pytest.param("build-host", {"boot_id": _EARLIER_BOOT_ID.replace("-", "")}, id="no-hyphens"),
        pytest.param("build-host", {"boot_id": f"{{{_EARLIER_BOOT_ID}}}"}, id="braces"),
        pytest.param("build-host", {"pidns": "pid:[9999999999]"}, id="other-pid-namespace"),
        pytest.param("build-host", {"boot_id": "boot:1700000000"}, id="clock-derived-boot-id"),
        pytest.param("build-host", {"machine_id": "f" * 32}, id="other-machine-id"),
        pytest.param("build-host", {"machine_id": None}, id="no-machine-id-recorded"),
    ],
)
def test_boot_mismatch_that_does_not_prove_a_reboot_keeps_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str, overrides: dict[str, object]
) -> None:
    monkeypatch.setattr("platform.node", lambda: host)
    monkeypatch.setattr(ml, "_local_boot_id", lambda: _CURRENT_BOOT_ID)
    monkeypatch.setattr(ml, "_local_machine_id", lambda: _MACHINE_ID)
    if sys.platform.startswith("linux"):
        # Only the parametrized field keeps this record from proving an earlier boot.
        monkeypatch.setattr(ml, "_local_pidns", lambda **_kw: _INITIAL_PIDNS)
    lock_path = tmp_path / "unknown-scope.lock"
    record = _dead_owner_record("unknown-scope")
    record["boot_id"] = _EARLIER_BOOT_ID
    record.update(overrides)
    _write_owner_record(lock_path, record)
    # A record that proves nothing is unknown; it is never probed by PID.
    assert ml._probe_owner_liveness(record) is None

    with pytest.raises(LockTimeoutError):
        acquire_dir_lock(lock_path, timeout=0.0)
    assert release_dir_lock(lock_path) is True


@pytest.mark.parametrize(
    ("state", "threads", "expected"),
    [
        ("S", "1", (True, 4242)),
        ("Z", "1", (False, None)),
        ("X", "1", (False, None)),
        # Review A2 (#141): a zombie thread-group leader whose other threads run is alive.
        ("Z", "2", (True, 4242)),
        ("Z", "nan", None),
    ],
)
def test_linux_stat_judges_a_zombie_leader_by_its_thread_count(
    state: str, threads: str, expected: tuple[bool, int | None] | None
) -> None:
    """Strif rule 6.3: state ``Z`` with ``num_threads`` above 1 is a live process."""
    fields = [state, *(["0"] * 16), threads, "0", "4242", *(["0"] * 10)]
    parsed = ml._parse_linux_proc_stat(
        "77 (zombie) " + " ".join(fields), clk_tck=100, boot_time_s=None
    )
    assert (parsed if parsed is None else (parsed[0], parsed[2])) == expected


def test_machine_without_a_machine_id_never_proves_an_earlier_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review E2: a host name alone does not identify a machine, as in strif's rule."""
    monkeypatch.setattr("platform.node", lambda: "build-host")
    monkeypatch.setattr(ml, "_local_boot_id", lambda: _CURRENT_BOOT_ID)
    monkeypatch.setattr(ml, "_local_machine_id", lambda: None)
    lock_path = tmp_path / "no-machine-id.lock"
    record = _dead_owner_record("no-machine-id")
    record["boot_id"] = _EARLIER_BOOT_ID
    assert record["machine_id"] is None
    _write_owner_record(lock_path, record)

    with pytest.raises(LockTimeoutError):
        acquire_dir_lock(lock_path, timeout=0.0)
    assert release_dir_lock(lock_path) is True


def test_live_holder_seen_from_another_time_namespace_is_not_reclaimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review D1 and E3: start ticks are compared only within one time namespace.

    A reader whose boottime offset is larger sees a live holder's start ticks shifted
    later, which would look like a reused PID.
    """
    lock_path = tmp_path / "timens.lock"
    record = _dead_owner_record("live-in-other-timens")
    live_ticks = ml._process_identity_times(os.getpid())[1]
    if live_ticks is None:
        pytest.skip("no start ticks on this platform")
    # A strictly earlier start, as a reader with a smaller boot-time offset sees it. Kept
    # non-negative: a CI runner may start the tests minutes after it boots.
    record.update(pid=os.getpid(), start_ticks=live_ticks // 2, timens="time:[1]")
    _write_owner_record(lock_path, record)
    assert ml._probe_owner_liveness(record) is None
    with pytest.raises(LockTimeoutError):
        acquire_dir_lock(lock_path, timeout=0.0)
    # The same record read in its own time namespace would be a reused PID.
    record["timens"] = ml._local_timens()
    assert ml._probe_owner_liveness(record) is False
    assert release_dir_lock(lock_path) is True


def test_foreign_procfs_records_no_identity_and_judges_every_owner_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review E4: with a ``/proc`` from another PID namespace nothing is probed."""
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux procfs only")
    record = _dead_owner_record("foreign-procfs")
    monkeypatch.setattr(ml, "_procfs_is_own_pidns", lambda: False)
    ident = ml._owner_identity()
    assert (ident["pidns"], ident["create_time"], ident["start_ticks"]) == (None, None, None)
    assert ml._local_pidns() is None
    assert ml._probe_owner_liveness(record) is None
    lock_path = tmp_path / "foreign.lock"
    _write_owner_record(lock_path, record)
    with pytest.raises(LockTimeoutError):
        acquire_dir_lock(lock_path, timeout=0.0)
    assert release_dir_lock(lock_path) is True


def test_owner_and_guard_records_carry_the_shared_machine_id_and_timens(tmp_path: Path) -> None:
    """Review E2/E7: locks record the machine id that leases and slots record."""
    from metaproc.io import process_liveness as pl  # noqa: PLC0415 -- cross-module check

    assert ml._hash_machine_id(b"0123456789abcdef0123456789abcdef") == (
        "5a9a182042c56695cf713a69f79b8cd2"
    )
    assert ml._hash_machine_id(b"B5C3A1E2-7F4D-4E21-9A6B-3C8D2E1F0A9B") == (
        "fd8f00f2013789e0b3f44fe997729a41"
    )
    assert ml._local_machine_id() == pl.local_machine_id()
    assert ml._local_timens() == pl.local_timens()

    lock_path = tmp_path / "fields.lock"
    with dir_lock(lock_path):
        rec = json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))
        assert rec["machine_id"] == pl.local_machine_id()
        assert rec["timens"] == pl.local_timens()
        guard_path = ml._publish_reclaim_guard(lock_path, rec["token"])
        try:
            guard = json.loads(guard_path.read_text(encoding="utf-8"))
            assert guard["machine_id"] == rec["machine_id"]
            assert guard["timens"] == rec["timens"]
            assert ml._probe_owner_liveness(guard) is True
        finally:
            guard_path.unlink()


def test_stdlib_liveness_edge_cases_and_linux_proc_stat_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validate malformed/out-of-range PIDs, Linux /proc/pid/stat parsing, unsupported OS, boot_id."""
    for bad_pid in (True, False, 0, -10, "1234", 1234.0, {}, (1 << 32) + os.getpid()):
        assert ml._probe_local_pid(bad_pid) is None
        bad_owner = _dead_owner_record("bad-pid")
        bad_owner["pid"] = bad_pid
        assert ml._probe_owner_liveness(bad_owner) is None

    # Linux /proc/<pid>/stat parser handles spaces and nested parentheses inside (comm).
    tricky_stat = "1234 (my (weird) proc) S " + " ".join(["0"] * 18) + " 500 0 0"
    assert ml._parse_linux_proc_stat(tricky_stat, clk_tck=100, boot_time_s=1000) == (
        True,
        1005.0,
        500,
    )
    zombie_stat = "1234 (defunct (1)) Z " + " ".join(["0"] * 18) + " 500 0 0"
    assert ml._parse_linux_proc_stat(zombie_stat, clk_tck=100, boot_time_s=1000) == (
        False,
        None,
        None,
    )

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
            "machine_id": ml._local_machine_id(),
            "pidns": None,
            "pid": 2147483647,
            "create_time": 100.0,
        },
    )
    monkeypatch.setattr(ml, "_local_pidns", lambda **_kw: "pid:[4026531836]")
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
    dead_tok = "d0" * 12
    _write_owner_record(lock_path, _dead_owner_record(dead_tok, lock_name="resource.lock"))
    old = time.time() - 3600
    os.utime(lock_path, (old, old))

    expired_stale_hex = "e0" * 12
    expired_stale = tmp_path / f".resource.lock.stale-{expired_stale_hex}"
    _write_owner_record(
        expired_stale, _dead_owner_record(expired_stale_hex, lock_name="resource.lock")
    )
    clean_hex = "a" * 24
    expired_cleanup = tmp_path / f".resource.lock.clean-{clean_hex}"
    cleanup_rec = _dead_owner_record("c0" * 12, lock_name="resource.lock")
    _write_owner_record(expired_cleanup, cleanup_rec)
    stage_hex = "b" * 24
    expired_stage = tmp_path / f".resource.lock.stage-{stage_hex}"
    stage_rec = _dead_owner_record(stage_hex, lock_name="resource.lock")
    _write_owner_record(expired_stage, stage_rec)
    expired_mtime = time.time() - (QUARANTINE_RETENTION_S + 60)
    for sidecar in (expired_stale, expired_cleanup, expired_stage):
        os.utime(sidecar, (expired_mtime, expired_mtime))

    external_target = tmp_path / "external_target"
    external_target.mkdir()
    (external_target / "keep.txt").write_text("safe", encoding="utf-8")
    symlink_tombstone = tmp_path / f".resource.lock.stale-{'f' * 24}"
    symlink_tombstone.symlink_to(external_target, target_is_directory=True)

    lease = acquire_dir_lock(lock_path, timeout=0.0)
    try:
        fresh_tombstone = tmp_path / f".resource.lock.stale-{dead_tok}"
        assert fresh_tombstone.is_dir()
        assert (fresh_tombstone / OWNER_FILE_NAME).is_file()
        assert not expired_stale.exists()
        assert not expired_cleanup.exists()
        assert not expired_stage.exists()
        assert symlink_tombstone.is_symlink()
        assert (external_target / "keep.txt").read_text(encoding="utf-8") == "safe"
    finally:
        lease.release()

    kept_hex = "11" * 12
    long_kept = tmp_path / f".resource.lock.stale-{kept_hex}"
    _write_owner_record(long_kept, _dead_owner_record(kept_hex, lock_name="resource.lock"))
    os.utime(long_kept, (time.time() - 400, time.time() - 400))
    exp_long_hex = "22" * 12
    long_expired = tmp_path / f".resource.lock.stale-{exp_long_hex}"
    _write_owner_record(long_expired, _dead_owner_record(exp_long_hex, lock_name="resource.lock"))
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
        if ".clean-" in Path(path).name and rmdir_attempts < 2:
            rmdir_attempts += 1
            raise PermissionError("simulated WinError 32 on cleanup rmdir")
        real_rmdir(path, dir_fd=dir_fd)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ml, "_process_identity_times", lambda _pid, **_kw: (1000.0, None))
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
    """Expired non-empty .stale-<24hex> is pruned during contention; fresh one blocks."""
    lock_path = tmp_path / "resource.lock"
    orphan_tok = "a0" * 12
    _write_owner_record(lock_path, _dead_owner_record(orphan_tok, lock_name="resource.lock"))

    q_dir = tmp_path / f".resource.lock.stale-{orphan_tok}"
    _write_owner_record(q_dir, _dead_owner_record(orphan_tok, lock_name="resource.lock"))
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


def test_windows_ctypes_ffi_signatures_64bit_handles_and_last_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows kernel32 FFI uses isolated WinDLL(use_last_error=True), 64-bit HANDLE, and CloseHandle."""
    import ctypes  # noqa: PLC0415 -- focused FFI contract test

    win_handle = 0x0000_0001_0000_0042  # > 2**32: would truncate under default c_int restype
    last_error_box = [0]
    set_last_error_calls: list[int] = []
    closed_handles: list[int] = []
    windll_init_args: list[tuple[str, bool]] = []
    exit_code_box = [259]  # STILL_ACTIVE
    open_mode = ["ok"]

    class _FakeFn:
        def __init__(self, impl: Callable[..., Any]) -> None:
            self.argtypes: Any = None
            self.restype: Any = None
            self._impl = impl

        def __call__(self, *args: Any) -> Any:
            return self._impl(*args)

    class _FakeKernel32:
        def __init__(self) -> None:
            self.GetTickCount64 = _FakeFn(lambda: 123_456_000)
            self.OpenProcess = _FakeFn(self._open_process)
            self.GetExitCodeProcess = _FakeFn(self._get_exit_code)
            self.GetProcessTimes = _FakeFn(self._get_process_times)
            self.CloseHandle = _FakeFn(self._close_handle)

        def _open_process(self, _access: int, _inherit: int, _pid: int) -> int:
            if open_mode[0] == "access_denied":
                last_error_box[0] = 5
                return 0
            if open_mode[0] == "invalid_param":
                last_error_box[0] = 87
                return 0
            return win_handle

        def _get_exit_code(self, handle: int, code_ptr: Any) -> int:
            assert handle == win_handle
            if open_mode[0] == "exit_code_raises":
                raise RuntimeError("boom inside GetExitCodeProcess")
            ctypes.cast(code_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value = exit_code_box[0]
            return 1

        def _get_process_times(
            self,
            handle: int,
            c_ptr: Any,
            _e: Any,
            _k: Any,
            _u: Any,
        ) -> int:
            assert handle == win_handle
            # 1700000000.5s since Unix epoch in 100ns FILETIME ticks since 1601-01-01
            ft_val = int((1700000000.5 + 11644473600.0) * 10_000_000)
            ctypes.cast(c_ptr, ctypes.POINTER(ctypes.c_uint64)).contents.value = ft_val
            return 1

        def _close_handle(self, handle: int) -> int:
            closed_handles.append(handle)
            return 1

    fake_k32 = _FakeKernel32()

    def _fake_windll(name: str, *, use_last_error: bool = False) -> _FakeKernel32:
        windll_init_args.append((name, use_last_error))
        return fake_k32

    def _fake_set_last_error(code: int) -> None:
        set_last_error_calls.append(code)
        last_error_box[0] = code

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", _fake_windll, raising=False)
    monkeypatch.setattr(ctypes, "set_last_error", _fake_set_last_error, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: last_error_box[0], raising=False)
    ml._win_kernel32.cache_clear()
    ml._local_boot_id.cache_clear()
    try:
        # 1. Boot ID uses isolated WinDLL with explicit restype/argtypes.
        boot = ml._local_boot_id()
        assert boot is not None and boot.startswith("boot:")
        assert windll_init_args == [("kernel32", True)]
        assert fake_k32.OpenProcess.restype is ctypes.c_void_p
        assert fake_k32.CloseHandle.argtypes == [ctypes.c_void_p]
        assert fake_k32.GetTickCount64.restype is ctypes.c_uint64

        # 2. Active 64-bit handle -> (True, create_time, None) and CloseHandle called.
        info = ml._platform_pid_info(4242)
        assert info is not None
        assert info[0] is True
        assert info[1] is not None and abs(info[1] - 1700000000.5) < 1e-3
        assert info[2] is None
        assert closed_handles == [win_handle]
        assert set_last_error_calls[-1] == 0

        # 3. Non-STILL_ACTIVE exit code -> dead (False, None, None).
        exit_code_box[0] = 0
        assert ml._platform_pid_info(4242) == (False, None, None)
        assert closed_handles[-1] == win_handle

        # 4. ERROR_ACCESS_DENIED (5) -> fail-closed alive (True, None, None).
        open_mode[0] = "access_denied"
        assert ml._platform_pid_info(4242) == (True, None, None)

        # 5. ERROR_INVALID_PARAMETER (87) -> dead (False, None, None).
        open_mode[0] = "invalid_param"
        assert ml._platform_pid_info(4242) == (False, None, None)

        # 6. CloseHandle runs in finally even on exception.
        open_mode[0] = "exit_code_raises"
        before = len(closed_handles)
        with pytest.raises(RuntimeError, match="boom"):
            ml._platform_pid_info(4242)
        assert len(closed_handles) == before + 1
        assert closed_handles[-1] == win_handle
    finally:
        ml._win_kernel32.cache_clear()
        ml._local_boot_id.cache_clear()


def test_linux_hidepid2_and_ntp_btime_step_immune(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux /proc hidepid=2 falls through to os.kill(pid, 0) and start_ticks resists NTP steps."""
    real_read_text = Path.read_text
    btime_box = [1000]
    proc_stat_box: list[str | BaseException] = [FileNotFoundError("hidden by hidepid=2")]

    def fake_read_text(
        self: Path,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> str:
        s = str(self)
        if s == "/proc/stat":
            return f"cpu  0 0 0 0\nbtime {btime_box[0]}\n"
        if s == "/proc/4242/stat":
            val = proc_stat_box[0]
            if isinstance(val, BaseException):
                raise val
            return val
        return real_read_text(self, encoding=encoding, errors=errors, newline=newline)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "read_text", fake_read_text)
    monkeypatch.setattr(os, "sysconf", lambda _name: 100)

    # 1. hidepid=2: ENOENT on /proc/<pid>/stat + EPERM on os.kill -> True (fail-closed alive).
    def kill_eperm(_pid: int, _sig: int) -> None:
        raise PermissionError("EPERM")

    monkeypatch.setattr(os, "kill", kill_eperm)
    assert ml._probe_local_pid(4242) is True

    # 2. ENOENT + os.kill succeeds -> True.
    monkeypatch.setattr(os, "kill", lambda _p, _s: None)
    assert ml._probe_local_pid(4242) is True

    # 3. ENOENT + ESRCH -> False (proven dead).
    def kill_esrch(_pid: int, _sig: int) -> None:
        raise ProcessLookupError("ESRCH")

    monkeypatch.setattr(os, "kill", kill_esrch)
    assert ml._probe_local_pid(4242) is False

    # 4. _linux_boot_time_s is NOT cached across calls.
    assert ml._linux_boot_time_s() == 1000
    btime_box[0] = 1005
    assert ml._linux_boot_time_s() == 1005

    # 5. NTP +5s btime shift does not evict live holder with matching start_ticks.
    proc_stat_box[0] = "4242 (daemon) S " + " ".join(["0"] * 18) + " 500 0 0"
    assert ml._probe_local_pid(4242, expected_create_time=1005.0, expected_start_ticks=500) is True
    # Truly recycled PID (recorded start earlier than the live one) IS detected as dead.
    assert ml._probe_local_pid(4242, expected_create_time=1000.0, expected_start_ticks=400) is False
    # A recorded start later than the live process's cannot belong to it: unknown, not dead.
    assert ml._probe_local_pid(4242, expected_create_time=1010.0, expected_start_ticks=999) is None


def test_release_and_quarantine_monotonicity_under_windows_retry_tombstone_and_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows retry re-inspects, unified .stale-<token> blocks late release, concurrent release serializes."""
    lock_path = tmp_path / "mono.lock"
    real_rename = os.rename

    # 1. Windows PermissionError retry on release_dir_lock re-inspects and does NOT evict H2.
    h1 = acquire_dir_lock(lock_path, timeout=0.5)
    h2_box: list[DirLock] = []
    injected = False

    def win_retry_race_release(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal injected
        if Path(src) == lock_path and not injected:
            injected = True
            # Another actor removes H1 and H2 acquires lock_path before H1 retries.
            tmp_det = tmp_path / ".mono.lock.ext-swap"
            real_rename(lock_path, tmp_det)
            ml._remove_flat_dir(tmp_det)
            h2_box.append(acquire_dir_lock(lock_path, timeout=0.5))
            raise PermissionError("simulated WinError 32")
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("os.rename", win_retry_race_release)
    assert h1.release() is False
    monkeypatch.setattr("os.rename", real_rename)
    monkeypatch.undo()
    assert len(h2_box) == 1
    assert lock_path.is_dir()
    assert (
        json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))["token"]
        == h2_box[0].token
    )
    assert h2_box[0].release() is True

    # 2. Windows PermissionError retry on _quarantine_dead_lock re-inspects and does NOT evict H2.
    _write_owner_record(lock_path, _dead_owner_record("dead-win-retry"))
    dead_snap = ml._inspect_lock_path(lock_path)
    h2_q: list[DirLock] = []
    q_injected = False

    def win_retry_race_quarantine(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal q_injected
        if Path(src) == lock_path and not q_injected:
            q_injected = True
            tmp_det = tmp_path / ".mono.lock.ext-qswap"
            real_rename(lock_path, tmp_det)
            ml._remove_flat_dir(tmp_det)
            h2_q.append(acquire_dir_lock(lock_path, timeout=0.5))
            raise PermissionError("simulated WinError 32 on quarantine")
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("os.rename", win_retry_race_quarantine)
    assert ml._quarantine_dead_lock(lock_path, dead_snap) is False
    monkeypatch.setattr("os.rename", real_rename)
    monkeypatch.undo()
    assert len(h2_q) == 1
    assert (
        json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))["token"]
        == h2_q[0].token
    )
    assert h2_q[0].release() is True

    # 3. Unified .stale-<token>: late release paused right after inspection is blocked by tombstone.
    h1_late = acquire_dir_lock(lock_path, timeout=0.5)
    real_inspect = ml._inspect_lock_path
    h2_late: list[DirLock] = []
    stalled_once = False

    def quarantine_after_inspect(path: Path, *, raise_on_error: bool = False) -> ml._LockInspection:
        nonlocal stalled_once
        insp = real_inspect(path, raise_on_error=raise_on_error)
        if path == lock_path and not stalled_once:
            stalled_once = True
            assert ml._quarantine_dead_lock(lock_path, insp) is True
            h2_late.append(acquire_dir_lock(lock_path, timeout=0.5))
        return insp

    monkeypatch.setattr(ml, "_inspect_lock_path", quarantine_after_inspect)
    assert h1_late.release() is False
    monkeypatch.setattr(ml, "_inspect_lock_path", real_inspect)
    assert len(h2_late) == 1
    assert lock_path.is_dir()
    assert (tmp_path / f".mono.lock.stale-{h1_late.token}").is_dir()
    assert (
        json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))["token"]
        == h2_late[0].token
    )
    assert h2_late[0].release() is True

    # 4. Concurrent in-process release() on the same DirLock never deletes successor H2.
    h1_conc = acquire_dir_lock(lock_path, timeout=0.5)
    t1_in_rename = threading.Event()
    t2_started = threading.Event()
    h2_conc: list[DirLock] = []
    results: list[bool] = []
    first_rename_done = False

    def paced_rename(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal first_rename_done
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(src) == lock_path and not first_rename_done:
            first_rename_done = True
            t1_in_rename.set()
            assert t2_started.wait(timeout=5.0)
            h2_conc.append(acquire_dir_lock(lock_path, timeout=0.5))

    monkeypatch.setattr("os.rename", paced_rename)
    t1 = threading.Thread(target=lambda: results.append(h1_conc.release()))
    t2 = threading.Thread(target=lambda: (t2_started.set(), results.append(h1_conc.release())))
    t1.start()
    assert t1_in_rename.wait(timeout=5.0)
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    monkeypatch.setattr("os.rename", real_rename)
    assert sorted(results) == [False, True]
    assert len(h2_conc) == 1
    assert lock_path.is_dir()
    assert (
        json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))["token"]
        == h2_conc[0].token
    )
    assert h2_conc[0].release() is True


def test_post_commit_base_exception_lazy_fs_probe_and_fresh_commit_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uncontended acquire skips .fs-clock probe, refreshes mtime, and releases on BaseException."""
    lock_path = tmp_path / "post.lock"
    probe_calls = 0
    real_probe = ml._probe_fs_now

    def spy_probe(parent: Path) -> float:
        nonlocal probe_calls
        probe_calls += 1
        return real_probe(parent)

    monkeypatch.setattr(ml, "_probe_fs_now", spy_probe)
    lease = acquire_dir_lock(lock_path, timeout=0.5)
    try:
        assert probe_calls == 0
    finally:
        assert lease.release() is True

    # Stale pre-wait stage_dir mtime is refreshed on commit.
    real_prepare = ml._prepare_stage_dir

    def backdated_prepare(path: Path, tok: str) -> tuple[Path, os.stat_result]:
        stage, st = real_prepare(path, tok)
        old = time.time() - 120.0
        os.utime(stage, (old, old))
        return stage, st

    monkeypatch.setattr(ml, "_prepare_stage_dir", backdated_prepare)
    fresh_lease = acquire_dir_lock(lock_path, timeout=0.5)
    try:
        assert (time.time() - os.lstat(lock_path).st_mtime) < 5.0
    finally:
        assert fresh_lease.release() is True
    monkeypatch.setattr(ml, "_prepare_stage_dir", real_prepare)

    # BaseException during post-commit pruning releases the committed lock (no leak).
    def interrupt_prune(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt("simulated interrupt during post-commit prune")

    monkeypatch.setattr(ml, "_prune_expired_sidecars", interrupt_prune)
    with pytest.raises(KeyboardInterrupt):
        acquire_dir_lock(lock_path, timeout=0.5)
    assert not lock_path.exists()
    assert list(tmp_path.iterdir()) == []


def test_displaced_release_unexpected_dir_validation_touch_symlink_and_stale_fd_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify B8 displaced release, B9 touch symlink, A8/B13 stale-fd error order, A9/B10 validation."""
    # Explicit __all__ exports primary API and aliases.
    for name in (
        "DirLock",
        "LockTimeoutError",
        "acquire_dir_lock",
        "release_dir_lock",
        "dir_lock",
        "MkdirLockLease",
        "MkdirLockTimeoutError",
        "acquire_mkdir_lock",
        "release_mkdir_lock",
        "mkdir_lock",
    ):
        assert name in ml.__all__
        assert hasattr(ml, name)

    # Invalid lock_path names and non-finite / negative timeouts raise ValueError.
    for bad_path in (Path("/"), Path("."), Path("..")):
        with pytest.raises(ValueError, match="invalid lock path name"):
            acquire_dir_lock(bad_path, timeout=0.0)
    for bad_val in (float("nan"), float("inf"), float("-inf"), -0.1):
        with pytest.raises(ValueError, match="timeout"):
            acquire_dir_lock(tmp_path / "v.lock", timeout=bad_val)
        with pytest.raises(ValueError, match="poll_interval"):
            acquire_dir_lock(tmp_path / "v.lock", timeout=0.0, poll_interval=bad_val)

    # B9: _touch_dir_nofollow returns False on symlink (ELOOP), never True via path.exists().
    real_dir = tmp_path / "real_target"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_stage"
    sym_dir.symlink_to(real_dir, target_is_directory=True)
    assert ml._touch_dir_nofollow(sym_dir) is False

    # B8: Displaced DirLock.release() on a different-inode dir lacking owner.json returns False.
    # Allocate the replacement directory while h1 still holds its inode so ext4/tmpfs cannot reuse it.
    lock_path = tmp_path / "displaced.lock"
    h1 = acquire_dir_lock(lock_path, timeout=0.5)
    replacement = tmp_path / "replacement_dir"
    replacement.mkdir()
    assert os.lstat(replacement).st_ino != h1.ino
    assert h1.release() is True
    replacement.rename(lock_path)
    assert h1.release() is False
    with pytest.raises(OSError, match=OWNER_FILE_NAME):
        release_dir_lock(lock_path)
    lock_path.rmdir()

    # A8/B13: status=="error" on an already-detached dir_fd returns "absent", not "unexpected".
    h2 = acquire_dir_lock(lock_path, timeout=0.5)
    real_read = ml._read_owner_file_fd

    def detach_and_error(_dir_fd: int) -> tuple[str, dict[str, object] | None, str]:
        monkeypatch.setattr(ml, "_read_owner_file_fd", real_read)
        assert h2.release() is True
        return "error", None, "simulated EIO on detached fd"

    monkeypatch.setattr(ml, "_read_owner_file_fd", detach_and_error)
    assert ml._inspect_lock_path(lock_path).kind == "absent"


def test_quarantine_refreshes_mtime_before_rename_so_pruner_cannot_delete_tombstone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dead lock mtime is refreshed BEFORE os.rename so .stale-<token> is never born expired."""
    lock_path = tmp_path / "aged.lock"
    _write_owner_record(lock_path, _dead_owner_record("aged-dead-tok"))
    old = time.time() - 10_000
    os.utime(lock_path, (old, old))

    tombstone = tmp_path / ".aged.lock.stale-aged-dead-tok"
    real_rename = os.rename
    pruned_mid_quarantine = False

    def prune_immediately_after_rename(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal pruned_mid_quarantine
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(dst) == tombstone:
            # Right after rename — before any post-rename touch — tombstone must already be fresh.
            assert (time.time() - os.lstat(tombstone).st_mtime) < 5.0
            ml._prune_expired_sidecars(lock_path, QUARANTINE_RETENTION_S, now_s=time.time())
            assert tombstone.is_dir(), "concurrent pruner deleted freshly quarantined tombstone"
            pruned_mid_quarantine = True

    monkeypatch.setattr("os.rename", prune_immediately_after_rename)
    lease = acquire_dir_lock(lock_path, timeout=0.5)
    monkeypatch.setattr("os.rename", real_rename)
    try:
        assert pruned_mid_quarantine is True
        assert tombstone.is_dir()
    finally:
        assert lease.release() is True


def test_windows_nondir_file_exists_permission_error_and_ntfs_junctions_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows FileExistsError/PermissionError on non-dirs and NTFS junctions fail fast as NotADirectoryError."""
    regular = tmp_path / "file.lock"
    regular.write_text("not a dir", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ml, "_PINNED_DIR_HANDLES", False)

    def rename_file_exists(
        _src: os.PathLike[str] | str,
        _dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        raise FileExistsError("simulated WinError 183 on regular file")

    monkeypatch.setattr("os.rename", rename_file_exists)
    t0 = time.monotonic()
    with pytest.raises(NotADirectoryError, match="not a directory"):
        acquire_dir_lock(regular, timeout=5.0, poll_interval=0.05)
    assert (time.monotonic() - t0) < 1.0
    assert not any(p.name.startswith(".file.lock.stage-") for p in tmp_path.iterdir())

    def rename_perm_error(
        _src: os.PathLike[str] | str,
        _dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        raise PermissionError("simulated WinError 5 on regular file")

    monkeypatch.setattr("os.rename", rename_perm_error)
    t0 = time.monotonic()
    with pytest.raises(NotADirectoryError, match="not a directory"):
        acquire_dir_lock(regular, timeout=5.0, poll_interval=0.05)
    assert (time.monotonic() - t0) < 1.0

    # Mocked Windows NTFS directory junction (S_ISDIR=True, S_ISLNK=False, st_reparse_tag/attributes set).
    junction_dir = tmp_path / "junction.lock"
    junction_dir.mkdir()
    keep_file = junction_dir / OWNER_FILE_NAME
    keep_file.write_text('{"token":"keep"}', encoding="utf-8")

    class _JunctionStat:
        def __init__(self, base: os.stat_result) -> None:
            self.st_mode = base.st_mode
            self.st_dev = base.st_dev
            self.st_ino = base.st_ino
            self.st_size = base.st_size
            self.st_mtime = base.st_mtime
            self.st_reparse_tag = 0xA0000003
            self.st_file_attributes = 0x410

    real_lstat = os.lstat

    def lstat_with_junction(path: os.PathLike[str] | str, *, dir_fd: int | None = None) -> Any:
        st = real_lstat(path, dir_fd=dir_fd)
        if dir_fd is None and Path(path) == junction_dir:
            return _JunctionStat(st)
        return st

    junc_st: Any = _JunctionStat(real_lstat(junction_dir))
    assert ml._is_symlink_or_reparse_point(junc_st) is True
    monkeypatch.setattr("os.lstat", lstat_with_junction)
    monkeypatch.setattr("os.rename", rename_file_exists)

    insp = ml._inspect_lock_path(junction_dir)
    assert insp.kind == "unexpected"
    assert insp.not_a_dir is True
    assert ml._touch_dir_nofollow(junction_dir) is False
    with pytest.raises(NotADirectoryError, match="reparse point"):
        acquire_dir_lock(junction_dir, timeout=5.0, poll_interval=0.05)
    with pytest.raises(NotADirectoryError):
        ml._remove_flat_dir(junction_dir)
    assert keep_file.is_file()

    # Pruning skips expired sidecars whose stat reports FILE_ATTRIBUTE_REPARSE_POINT.
    junc_sidecar = tmp_path / ".junc.lock.stale-oldjunc"
    _write_owner_record(junc_sidecar, _dead_owner_record("oldjunc"))
    old = time.time() - 10_000
    os.utime(junc_sidecar, (old, old))

    class _FakeDirEntry:
        def __init__(self, real_entry: os.DirEntry[str]) -> None:
            self._real = real_entry
            self.name = real_entry.name
            self.path = real_entry.path

        def is_symlink(self) -> bool:
            return False

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            return self._real.is_dir(follow_symlinks=follow_symlinks)

        def stat(self, *, follow_symlinks: bool = True) -> Any:
            st = self._real.stat(follow_symlinks=follow_symlinks)
            return _JunctionStat(st) if self.name == junc_sidecar.name else st

    real_scandir = os.scandir

    class _ScandirCtx:
        def __init__(self, path: os.PathLike[str] | str) -> None:
            self._ctx = real_scandir(path)

        def __enter__(self) -> list[_FakeDirEntry]:
            return [_FakeDirEntry(e) for e in self._ctx.__enter__()]

        def __exit__(self, *_args: object) -> None:
            self._ctx.close()

    monkeypatch.setattr("os.scandir", lambda p: _ScandirCtx(p))
    ml._prune_expired_sidecars(tmp_path / "junc.lock", QUARANTINE_RETENTION_S, now_s=time.time())
    assert (junc_sidecar / OWNER_FILE_NAME).is_file()


def test_huge_json_numbers_double_close_and_windows_inspect_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard 5000-digit ints / 10**400 floats, single os.close on EIO, and Windows inspect safety."""
    # 1. Huge JSON numbers fail closed without crashing (ValueError / OverflowError).
    huge_digits = b'{"token":"tok1","pid":' + (b"9" * 5000) + b"}"
    assert ml._parse_owner_record(huge_digits) is None

    live_huge_ct: dict[str, object] = {
        "version": 2,
        "token": "huge-ct",
        "host": platform.node(),
        "boot_id": ml._local_boot_id(),
        "machine_id": ml._local_machine_id(),
        "pidns": ml._local_pidns(),
        "timens": ml._local_timens(),
        "pid": os.getpid(),
        "create_time": 10**400,
    }
    assert ml._probe_owner_liveness(live_huge_ct) is True

    # 2. _prepare_stage_dir never double-closes fd if os.close() raises NFS flush EIO.
    lock_path = tmp_path / "close_eio.lock"
    real_open = os.open
    real_close = os.close
    staged_fds: list[int] = []
    active_staged_fds: set[int] = set()
    staged_close_count = 0

    def spy_open(
        path: os.PathLike[str] | str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        # If the OS recycled a previously closed fd number for a brand-new open (e.g.,
        # _remove_flat_dir opening stage_dir), stop treating it as the old owner.json fd.
        active_staged_fds.discard(fd)
        if Path(path).name == OWNER_FILE_NAME and ".stage-" in str(path):
            staged_fds.append(fd)
            active_staged_fds.add(fd)
        return fd

    def fail_staged_close(fd: int) -> None:
        nonlocal staged_close_count
        if fd in active_staged_fds:
            staged_close_count += 1
            real_close(fd)
            raise OSError(errno.EIO, "simulated NFS flush EIO on close")
        real_close(fd)

    monkeypatch.setattr("os.open", spy_open)
    monkeypatch.setattr("os.close", fail_staged_close)
    with pytest.raises(OSError, match="simulated NFS flush EIO on close"):
        acquire_dir_lock(lock_path, timeout=0.5)
    monkeypatch.setattr("os.open", real_open)
    monkeypatch.setattr("os.close", real_close)
    assert len(staged_fds) == 1
    assert staged_close_count == 1
    assert not any(p.name.startswith(".close_eio.lock.stage-") for p in tmp_path.iterdir())

    # 3. Windows _inspect_lock_path: transient OSError after concurrent release -> "absent",
    #    and hard byte cap catches growth past _MAX_OWNER_BYTES even if lstat().st_size was stale.
    monkeypatch.setattr(ml, "_PINNED_DIR_HANDLES", False)
    win_lock = tmp_path / "win_insp.lock"
    h1 = acquire_dir_lock(win_lock, timeout=0.5)
    real_path_open = Path.open

    def open_during_concurrent_release(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == win_lock / OWNER_FILE_NAME:
            monkeypatch.setattr(Path, "open", real_path_open)
            assert h1.release() is True
            raise PermissionError("simulated WinError 32 on concurrently released owner.json")
        return real_path_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_during_concurrent_release)
    assert ml._inspect_lock_path(win_lock).kind == "absent"

    # Oversized owner.json with stale small lstat().st_size is still caught by bounded read.
    win_lock.mkdir()
    big_file = win_lock / OWNER_FILE_NAME
    big_file.write_bytes(b'{"token":"big","pad":"' + (b"x" * (ml._MAX_OWNER_BYTES + 128)) + b'"}')
    real_lstat = os.lstat

    class _StaleSizeStat:
        def __init__(self, base: os.stat_result) -> None:
            self.st_mode = base.st_mode
            self.st_dev = base.st_dev
            self.st_ino = base.st_ino
            self.st_mtime = base.st_mtime
            self.st_size = 64  # stale smaller size before concurrent growth

    def stale_lstat(path: os.PathLike[str] | str, *, dir_fd: int | None = None) -> Any:
        st = real_lstat(path, dir_fd=dir_fd)
        return _StaleSizeStat(st) if (dir_fd is None and Path(path) == big_file) else st

    monkeypatch.setattr("os.lstat", stale_lstat)
    big_insp = ml._inspect_lock_path(win_lock)
    assert big_insp.kind == "unexpected"
    assert "exceeds max size" in big_insp.detail


def test_c1_pruning_preserves_unrelated_dirs_and_sibling_live_locks(tmp_path: Path) -> None:
    """C1: Pruning never deletes unrelated dirs, files inside them, or sibling live locks."""
    lock_path = tmp_path / "data.lock"
    old = time.time() - 3600

    # 1. Unrelated dir with non-hex stage name + owner.json + payload.txt.
    stage_report = tmp_path / ".data.lock.stage-report"
    stage_report.mkdir()
    (stage_report / OWNER_FILE_NAME).write_text('{"note": "unrelated"}', encoding="utf-8")
    (stage_report / "payload.txt").write_text("keep-me", encoding="utf-8")
    os.utime(stage_report, (old, old))

    # 2. Strict hex stage name with matching valid owner.json PLUS unexpected payload.txt.
    hex_tok = "1" * 24
    stage_extra = tmp_path / f".data.lock.stage-{hex_tok}"
    rec = _dead_owner_record(hex_tok)
    rec["lock_name"] = "data.lock"
    _write_owner_record(stage_extra, rec)
    (stage_extra / "payload.txt").write_text("keep-extra", encoding="utf-8")
    os.utime(stage_extra, (old, old))

    # 3. Empty .stale-* directory must be skipped intact; empty strict .stage-/.clean- may be rmdir'd.
    empty_stale = tmp_path / f".data.lock.stale-{'9' * 24}"
    empty_stale.mkdir()
    os.utime(empty_stale, (old, old))

    empty_stage = tmp_path / f".data.lock.stage-{'2' * 24}"
    empty_stage.mkdir()
    os.utime(empty_stage, (old, old))

    empty_cleanup = tmp_path / f".data.lock.clean-{'3' * 24}"
    empty_cleanup.mkdir()
    os.utime(empty_cleanup, (old, old))

    # 4. Independent sibling live locks whose names look like sidecars of data.lock.
    rel_orders = tmp_path / ".data.lock.rel-orders"
    stage_live = tmp_path / f".data.lock.stage-{'4' * 24}"
    cleanup_live = tmp_path / f".data.lock.clean-{'5' * 24}"
    stale_live = tmp_path / f".data.lock.stale-{'6' * 24}"
    sibling_leases = [
        acquire_dir_lock(p, timeout=0.5) for p in (rel_orders, stage_live, cleanup_live, stale_live)
    ]
    for p in (rel_orders, stage_live, cleanup_live, stale_live):
        os.utime(p, (old, old))

    try:
        for reclaim_dead in (False, True):
            with dir_lock(lock_path, timeout=0.5, reclaim_dead=reclaim_dead):
                # Unrelated directories and their owner.json files remain completely intact.
                assert (stage_report / OWNER_FILE_NAME).read_text(encoding="utf-8") == (
                    '{"note": "unrelated"}'
                )
                assert (stage_report / "payload.txt").read_text(encoding="utf-8") == "keep-me"
                assert (stage_extra / OWNER_FILE_NAME).is_file()
                assert (stage_extra / "payload.txt").read_text(encoding="utf-8") == "keep-extra"
                assert empty_stale.is_dir()
                assert not empty_stage.exists()
                assert not empty_cleanup.exists()
                # Every sibling live lock is still intact with its own lock_name.
                for p, sib in zip(
                    (rel_orders, stage_live, cleanup_live, stale_live),
                    sibling_leases,
                    strict=True,
                ):
                    assert (p / OWNER_FILE_NAME).is_file()
                    sib_rec = json.loads((p / OWNER_FILE_NAME).read_text(encoding="utf-8"))
                    assert sib_rec["token"] == sib.token
                    assert sib_rec["lock_name"] == p.name
    finally:
        for sib in sibling_leases:
            assert sib.release() is True


def test_c2_pruning_detaches_stage_before_unlink_preventing_empty_dir_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2: Interrupting pruning between unlink and rmdir never lets a waiter publish an empty dir."""
    lock_path = tmp_path / "data.lock"
    real_prepare = ml._prepare_stage_dir
    real_rmdir = os.rmdir
    first_stage: list[Path] = []

    def prepare_then_interrupted_prune(path: Path, tok: str) -> tuple[Path, os.stat_result]:
        stage, st = real_prepare(path, tok)
        if not first_stage:
            first_stage.append(stage)
            old = time.time() - (QUARANTINE_RETENTION_S + 120)
            os.utime(stage, (old, old))

            interrupted = False

            def fail_rmdir_on_cleanup(
                p: os.PathLike[str] | str, *, dir_fd: int | None = None
            ) -> None:
                nonlocal interrupted
                if ".clean-" in Path(p).name and not interrupted:
                    interrupted = True
                    raise OSError(errno.EIO, "simulated crash between unlink and rmdir")
                real_rmdir(p, dir_fd=dir_fd)

            monkeypatch.setattr("os.rmdir", fail_rmdir_on_cleanup)
            ml._prune_expired_sidecars(lock_path, QUARANTINE_RETENTION_S, now_s=time.time())
            monkeypatch.setattr("os.rmdir", real_rmdir)
            assert interrupted is True
            # Stage was atomically detached BEFORE unlink; the leftover empty dir is .clean-*.
            assert not stage.exists()
            cleanup_dirs = [p for p in tmp_path.iterdir() if ".data.lock.clean-" in p.name]
            assert len(cleanup_dirs) == 1
            assert list(cleanup_dirs[0].iterdir()) == []
        return stage, st

    monkeypatch.setattr(ml, "_prepare_stage_dir", prepare_then_interrupted_prune)
    lease = acquire_dir_lock(lock_path, timeout=0.5, poll_interval=0.01)
    monkeypatch.setattr(ml, "_prepare_stage_dir", real_prepare)
    try:
        assert len(first_stage) == 1
        assert lock_path.is_dir()
        assert (lock_path / OWNER_FILE_NAME).is_file()
        rec = json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))
        assert rec["token"] == lease.token
        # Second caller with timeout=0 MUST NOT acquire (lock_path is populated, never empty).
        with pytest.raises(LockTimeoutError):
            acquire_dir_lock(lock_path, timeout=0.0)
    finally:
        assert lease.release() is True


def test_c3_reclaim_guard_protects_mixed_timeout_paused_reclaimer_and_dead_malformed_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C3: Live .guard-* guard protects .stale-* from shorter-timeout pruners; self-release is clean."""
    lock_path = tmp_path / "data.lock"
    dead_tok = "c3" * 12
    _write_owner_record(lock_path, _dead_owner_record(dead_tok, lock_name="data.lock"))
    tombstone = tmp_path / f".data.lock.stale-{dead_tok}"

    real_rename = os.rename
    a_paused_before_rename = threading.Event()
    resume_a = threading.Event()
    a_rename_attempted = threading.Event()
    a_quarantine_paused = False
    a_thread_id: list[int] = []
    a_result: list[DirLock | Exception] = []

    def hooked_rename(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal a_quarantine_paused
        if (
            a_thread_id
            and threading.get_ident() == a_thread_id[0]
            and Path(src) == lock_path
            and Path(dst) == tombstone
            and not a_quarantine_paused
        ):
            a_quarantine_paused = True
            a_paused_before_rename.set()
            assert resume_a.wait(timeout=5.0)
            try:
                real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            finally:
                a_rename_attempted.set()
            return
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr("os.rename", hooked_rename)

    def waiter_a() -> None:
        a_thread_id.append(threading.get_ident())
        try:
            # Mixed timeout: A uses 600s while C will prune with timeout=0 (300s retention).
            a_result.append(acquire_dir_lock(lock_path, timeout=600.0, poll_interval=0.01))
        except Exception as exc:  # noqa: BLE001 -- capture thread outcome
            a_result.append(exc)

    ta = threading.Thread(target=waiter_a)
    ta.start()
    assert a_paused_before_rename.wait(timeout=5.0)

    # A has published a live .guard-<24hex> hazard pointer.
    guards = [p for p in tmp_path.iterdir() if p.name.startswith(".data.lock.guard-")]
    assert len(guards) == 1

    # B reclaims the dead lock, acquires, and releases cleanly (zero .stale-<B> left behind).
    lease_b = acquire_dir_lock(lock_path, timeout=1.0, poll_interval=0.01)
    b_token = lease_b.token
    assert lease_b.release() is True
    assert not (tmp_path / f".data.lock.stale-{b_token}").exists()
    assert tombstone.is_dir()

    # Age dead_tok's tombstone by 400s (> C's 300s timeout=0 threshold).
    aged = time.time() - 400.0
    os.utime(tombstone, (aged, aged))

    # C acquires with timeout=0 (runs _prune_expired_sidecars with retention_s=300).
    lease_c = acquire_dir_lock(lock_path, timeout=0.0)
    try:
        # C MUST NOT have pruned tombstone because A's live .guard-* protects dead_tok.
        assert tombstone.is_dir(), "C pruned tombstone despite A's active reclaim guard"

        # Resume A right before its os.rename(lock_path, tombstone).
        resume_a.set()
        assert a_rename_attempted.wait(timeout=5.0)
        # Wait briefly so A exits _quarantine_dead_lock and enters contention wait on C.
        time.sleep(0.05)

        # C MUST STILL own lock_path, and A MUST NOT have acquired it.
        assert a_result == []
        assert lock_path.is_dir()
        rec_c = json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))
        assert rec_c["token"] == lease_c.token
        assert lease_c.release() is True
    finally:
        resume_a.set()

    # Once C releases, A acquires cleanly and releases cleanly with zero leftover guards.
    ta.join(timeout=5.0)
    monkeypatch.setattr("os.rename", real_rename)
    assert len(a_result) == 1
    assert isinstance(a_result[0], DirLock)
    assert a_result[0].release() is True
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".data.lock.guard-")]

    # Dead local guard IS unlinked and allows expired tombstone pruning; malformed/symlink guards fail closed.
    dead_guard = tmp_path / f".data.lock.guard-{'a' * 24}"
    dead_guard.write_text(
        json.dumps(
            {
                "version": 2,
                "kind": "reclaim_guard",
                "lock_name": "data.lock",
                "target_token": dead_tok,
                "host": platform.node(),
                "boot_id": ml._local_boot_id(),
                "machine_id": ml._local_machine_id(),
                "pidns": ml._local_pidns(),
                "timens": ml._local_timens(),
                "pid": 2147483647,
                "create_time": 1.0,
            }
        ),
        encoding="utf-8",
    )
    bad_guard = tmp_path / f".data.lock.guard-{'b' * 24}"
    bad_guard.write_text("{not valid json", encoding="utf-8")

    # Malformed guard fails closed: blocks pruning tombstone and stays intact.
    ml._prune_expired_sidecars(lock_path, QUARANTINE_RETENTION_S, now_s=time.time())
    assert not dead_guard.exists()
    assert bad_guard.is_file()
    assert tombstone.is_dir()

    # Once malformed guard is removed, expired tombstone is pruned cleanly.
    bad_guard.unlink()
    ml._prune_expired_sidecars(lock_path, QUARANTINE_RETENTION_S, now_s=time.time())
    assert not tombstone.exists()


def test_c4_linux_both_unknown_pidns_returns_none_without_probing_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C4: On Linux, pidns=None with local_pidns()=None returns None without probing local PID."""
    probe_called = False

    def fail_if_called(*_args: object, **_kwargs: object) -> bool | None:
        nonlocal probe_called
        probe_called = True
        raise AssertionError("_probe_local_pid must not be called when Linux pidns is unknown")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(ml, "_local_boot_id", lambda: "boot-uuid-linux")
    monkeypatch.setattr(ml, "_local_pidns", lambda **_kw: None)
    monkeypatch.setattr(ml, "_probe_local_pid", fail_if_called)

    owner: dict[str, object] = {
        "version": 2,
        "token": "linux-unknown-pidns",
        "host": platform.node(),
        "boot_id": "boot-uuid-linux",
        "pidns": None,
        "pid": 2147483647,
        "create_time": 1.0,
    }
    assert ml._probe_owner_liveness(owner) is None
    assert probe_called is False

    # Non-Linux platforms (no PID namespaces) still probe local PID when both pidns are None.
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(ml, "_local_machine_id", lambda: None)
    monkeypatch.setattr(ml, "_probe_local_pid", lambda _pid, **_kw: False)
    assert ml._probe_owner_liveness(owner) is False


def test_c5_interrupt_immediately_after_rename_releases_only_own_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C5: KeyboardInterrupt raised right after os.rename commits releases our lock cleanly."""
    lock_path = tmp_path / "interrupt.lock"
    real_rename = os.rename
    interrupted_once = False

    def rename_then_interrupt(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal interrupted_once
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(dst) == lock_path and not interrupted_once:
            interrupted_once = True
            raise KeyboardInterrupt("simulated interrupt immediately after rename")

    monkeypatch.setattr("os.rename", rename_then_interrupt)
    with pytest.raises(KeyboardInterrupt, match="immediately after rename"):
        acquire_dir_lock(lock_path, timeout=0.5)
    monkeypatch.setattr("os.rename", real_rename)

    assert interrupted_once is True
    assert not lock_path.exists()
    assert list(tmp_path.iterdir()) == []

    # Immediate retry succeeds without self-deadlock.
    lease = acquire_dir_lock(lock_path, timeout=0.0)
    try:
        # Interrupt BEFORE rename while another holder owns lock_path leaves holder intact.
        def interrupt_before_rename(
            _src: os.PathLike[str] | str,
            dst: os.PathLike[str] | str,
            *,
            src_dir_fd: int | None = None,
            dst_dir_fd: int | None = None,
        ) -> None:
            if Path(dst) == lock_path:
                raise KeyboardInterrupt("simulated interrupt before rename")
            real_rename(_src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        monkeypatch.setattr("os.rename", interrupt_before_rename)
        with pytest.raises(KeyboardInterrupt, match="before rename"):
            acquire_dir_lock(lock_path, timeout=0.5)
        monkeypatch.setattr("os.rename", real_rename)
        assert lock_path.is_dir()
        rec = json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))
        assert rec["token"] == lease.token
    finally:
        assert lease.release() is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX FIFO test")
def test_c6_fifo_owner_file_does_not_block_zero_timeout_acquire(tmp_path: Path) -> None:
    """C6: A FIFO at lock_path/owner.json does not block timeout=0 acquire and stays intact."""
    lock_path = tmp_path / "fifo.lock"
    lock_path.mkdir()
    fifo_path = lock_path / OWNER_FILE_NAME
    os.mkfifo(fifo_path)

    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from metaproc.io.mkdir_lock import LockTimeoutError, acquire_dir_lock\n"
        "try:\n"
        "    acquire_dir_lock(Path(sys.argv[1]), timeout=0.0)\n"
        "except LockTimeoutError:\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(lock_path)],
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    assert stat.S_ISFIFO(os.lstat(fifo_path).st_mode)


def test_c7_relative_lock_path_anchored_across_chdir_and_invalid_raw_names_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C7: Relative paths are anchored at acquisition without resolving symlinks; invalid names fail."""
    for bad in ("", ".", "..", "/", "sub/.", "sub/./", "sub/..", Path("."), Path(".."), Path("/")):
        with pytest.raises(ValueError, match="invalid lock path name"):
            acquire_dir_lock(bad, timeout=0.0)

    child = tmp_path / "child"
    child.mkdir()
    monkeypatch.chdir(tmp_path)

    # 1. Context manager API across os.chdir().
    with dir_lock("ctx.lock", timeout=0.5):
        assert (tmp_path / "ctx.lock").is_dir()
        os.chdir(child)
    assert not (tmp_path / "ctx.lock").exists()
    assert list(tmp_path.iterdir()) == [child]

    # 2. Split acquire/release API across os.chdir().
    os.chdir(tmp_path)
    lease = acquire_dir_lock("split.lock", timeout=0.5)
    assert lease.lock_path.is_absolute()
    assert lease.lock_path == tmp_path / "split.lock"
    os.chdir(child)
    assert lease.release() is True
    assert not (tmp_path / "split.lock").exists()

    # 3. Relative symlink is anchored WITHOUT resolving the symlink target.
    os.chdir(tmp_path)
    target = tmp_path / "sym_target"
    target.mkdir()
    (tmp_path / "rel_sym.lock").symlink_to(target, target_is_directory=True)
    with pytest.raises(NotADirectoryError):
        acquire_dir_lock("rel_sym.lock", timeout=0.1)
    assert (tmp_path / "rel_sym.lock").is_symlink()
    assert list(target.iterdir()) == []


def test_c8_mkdir_lock_imports_and_operates_without_ctypes(tmp_path: Path) -> None:
    """C8: Importing and using mkdir_lock works even when ctypes/_ctypes is unavailable."""
    lock_path = tmp_path / "no_ctypes.lock"
    script = (
        "import builtins, sys\n"
        "from pathlib import Path\n"
        "real_import = builtins.__import__\n"
        "def block_ctypes(name, *args, **kwargs):\n"
        "    if name == 'ctypes' or name.startswith('ctypes.') or name == '_ctypes':\n"
        "        raise ImportError('ctypes blocked')\n"
        "    return real_import(name, *args, **kwargs)\n"
        "builtins.__import__ = block_ctypes\n"
        "from metaproc.io.mkdir_lock import acquire_dir_lock\n"
        "lock_p = Path(sys.argv[1])\n"
        "lease = acquire_dir_lock(lock_p, timeout=0.5)\n"
        "assert lock_p.is_dir()\n"
        "assert lease.release() is True\n"
        "assert not lock_p.exists()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(lock_path)],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"


def test_c3_audit_pruner_guards_stale_prune_non_self_release_raises_and_win_utime_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pruner publishes .guard-* & re-scans; release raises OSError on unwritable parent; win utime retries."""
    # 1. Pruner publishes its own .guard-* before detaching .stale-<T> and re-scans.
    lock_path = tmp_path / "guarded.lock"
    stale_tok = "a1" * 12
    tombstone = tmp_path / f".guarded.lock.stale-{stale_tok}"
    _write_owner_record(tombstone, _dead_owner_record(stale_tok, lock_name="guarded.lock"))
    old = time.time() - (QUARANTINE_RETENTION_S + 120)
    os.utime(tombstone, (old, old))

    real_publish = ml._publish_reclaim_guard
    concurrent_guards: list[Path] = []

    def inject_concurrent_guard(
        path: Path, target_token: str, *, deadline: float | None = None
    ) -> Path:
        prune_guard = real_publish(path, target_token, deadline=deadline)
        if not concurrent_guards:
            # Simulate another reclaimer publishing a live guard concurrently right after pruner.
            concurrent_guards.append(real_publish(path, target_token, deadline=deadline))
        return prune_guard

    monkeypatch.setattr(ml, "_publish_reclaim_guard", inject_concurrent_guard)
    ml._prune_expired_sidecars(lock_path, QUARANTINE_RETENTION_S, now_s=time.time())
    monkeypatch.setattr(ml, "_publish_reclaim_guard", real_publish)
    assert len(concurrent_guards) == 1
    assert tombstone.is_dir(), "pruner deleted .stale-<T> despite concurrent guard in re-scan"
    # Only the injected concurrent guard remains; pruner unlinked its own guard in finally.
    remaining_guards = [p for p in tmp_path.iterdir() if p.name.startswith(".guarded.lock.guard-")]
    assert remaining_guards == concurrent_guards
    concurrent_guards[0].unlink()
    ml._prune_expired_sidecars(lock_path, QUARANTINE_RETENTION_S, now_s=time.time())
    assert not tombstone.exists()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".guarded.lock.guard-")]

    # 2. Release propagates OSError on unwritable parent during guard publication.
    remote_lock = tmp_path / "remote.lock"
    remote_rec = _dead_owner_record("b2" * 12, lock_name="remote.lock")
    remote_rec["host"] = "other-host.example"
    _write_owner_record(remote_lock, remote_rec)

    def fail_guard_publish(*_args: object, **_kwargs: object) -> Path:
        raise OSError(errno.EROFS, "simulated read-only parent directory")

    monkeypatch.setattr(ml, "_publish_reclaim_guard", fail_guard_publish)
    with pytest.raises(OSError, match="read-only parent directory"):
        release_dir_lock(remote_lock)
    monkeypatch.setattr(ml, "_publish_reclaim_guard", real_publish)
    assert (remote_lock / OWNER_FILE_NAME).is_file()

    # 3. _touch_dir_nofollow retries transient Windows PermissionError on os.utime.
    real_utime = os.utime
    utime_attempts = 0

    def flaky_utime(path: Any, times: Any = None, **kwargs: Any) -> None:
        nonlocal utime_attempts
        if utime_attempts < 2:
            utime_attempts += 1
            raise PermissionError("simulated WinError 5 on utime")
        real_utime(path, times, **kwargs)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ml, "_PINNED_DIR_HANDLES", False)
    monkeypatch.setattr("os.utime", flaky_utime)
    assert ml._touch_dir_nofollow(remote_lock) is True
    assert utime_attempts == 2


def test_d1_delayed_owner_release_vs_concurrent_subprocess_release_preserves_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D1: Unified guarded release protects successor when owner and subprocess release same handle."""
    lock_path = tmp_path / "d1.lock"
    h1 = acquire_dir_lock(lock_path, timeout=0.5)
    assert h1.token is not None and h1.dev is not None and h1.ino is not None
    tombstone = tmp_path / f".d1.lock.stale-{h1.token}"

    real_rename = os.rename
    owner_paused = threading.Event()
    resume_owner = threading.Event()
    owner_tid: list[int] = []
    owner_result: list[bool] = []
    paused_once = False

    def pause_owner_before_rename(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal paused_once
        if (
            owner_tid
            and threading.get_ident() == owner_tid[0]
            and Path(src) == lock_path
            and Path(dst) == tombstone
            and not paused_once
        ):
            paused_once = True
            owner_paused.set()
            assert resume_owner.wait(timeout=10.0)
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr("os.rename", pause_owner_before_rename)

    def run_owner_release() -> None:
        owner_tid.append(threading.get_ident())
        owner_result.append(h1.release())

    t_owner = threading.Thread(target=run_owner_release)
    t_owner.start()
    assert owner_paused.wait(timeout=5.0)

    # Owner published its .guard-<24hex> BEFORE final verification.
    guards = [p for p in tmp_path.iterdir() if p.name.startswith(".d1.lock.guard-")]
    assert len(guards) == 1

    # A separate subprocess releases the exact same (path, token, dev, ino) handle.
    sub_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from metaproc.io.mkdir_lock import release_dir_lock\n"
        "ok = release_dir_lock(\n"
        "    Path(sys.argv[1]),\n"
        "    token=sys.argv[2],\n"
        "    expected_dev=int(sys.argv[3]),\n"
        "    expected_ino=int(sys.argv[4]),\n"
        ")\n"
        "assert ok is True, f'expected True, got {ok!r}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", sub_script, str(lock_path), h1.token, str(h1.dev), str(h1.ino)],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    # Subprocess saw owner's live guard and retained .stale-<h1.token>.
    assert tombstone.is_dir()

    # Successor h2 acquires lock_path cleanly.
    h2 = acquire_dir_lock(lock_path, timeout=0.0)
    try:
        # Resume owner's delayed rename; .stale-<h1.token> blocks it atomically.
        resume_owner.set()
        t_owner.join(timeout=5.0)
        monkeypatch.setattr("os.rename", real_rename)

        assert owner_result == [False]
        assert lock_path.is_dir()
        rec = json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))
        assert rec["token"] == h2.token
        with pytest.raises(LockTimeoutError):
            acquire_dir_lock(lock_path, timeout=0.0)
        assert h2.release() is True
    finally:
        resume_owner.set()
        t_owner.join(timeout=5.0)
        monkeypatch.setattr("os.rename", real_rename)
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".d1.lock.guard-")]


def test_d2_mixed_case_guard_matches_by_target_token_across_spellings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D2: Guard scans match ^\\..+\\.guard-[0-9a-f]{24}$ by target_token across all case spellings."""
    # Part 1: Deterministic cross-platform check (works on both case-sensitive Linux & macOS).
    lock_lo = tmp_path / "record.lock"
    dead_tok = "d2" * 12
    other_tok = "e2" * 12
    tombstone = tmp_path / f".record.lock.stale-{dead_tok}"
    _write_owner_record(tombstone, _dead_owner_record(dead_tok, lock_name="record.lock"))
    aged = time.time() - 400.0
    os.utime(tombstone, (aged, aged))

    upper_guard = ml._publish_reclaim_guard(tmp_path / "RECORD.LOCK", dead_tok)
    unrelated_guard = ml._publish_reclaim_guard(tmp_path / "other.lock", other_tok)
    assert upper_guard.name.startswith(".RECORD.LOCK.guard-")
    try:
        blocked, block_all = ml._scan_reclaim_guards(tmp_path, "record.lock")
        assert block_all is False
        assert dead_tok in blocked
        assert other_tok in blocked

        # Lowercase pruner MUST honor uppercase .RECORD.LOCK.guard-* targeting dead_tok.
        ml._prune_expired_sidecars(lock_lo, QUARANTINE_RETENTION_S, now_s=time.time())
        assert tombstone.is_dir(), "pruner ignored mixed-case .RECORD.LOCK.guard-*"

        # Releasing record.lock while an uppercase guard targets its live token retains tombstone.
        live_lease = acquire_dir_lock(lock_lo, timeout=0.5)
        assert live_lease.token is not None
        live_upper_guard = ml._publish_reclaim_guard(tmp_path / "RECORD.LOCK", live_lease.token)
        try:
            assert live_lease.release() is True
            assert (tmp_path / f".record.lock.stale-{live_lease.token}").is_dir()
        finally:
            live_upper_guard.unlink()
            ml._remove_flat_dir(tmp_path / f".record.lock.stale-{live_lease.token}")

        # Once upper_guard is gone, unrelated_guard (different target_token) does NOT block prune.
        upper_guard.unlink()
        ml._prune_expired_sidecars(lock_lo, QUARANTINE_RETENTION_S, now_s=time.time())
        assert not tombstone.exists()
    finally:
        upper_guard.unlink(missing_ok=True)
        unrelated_guard.unlink(missing_ok=True)

    # Part 2: Full mixed-case delayed-waiter reproduction on case-insensitive volumes (macOS/Win).
    probe_lo = tmp_path / "case_probe.tmp"
    probe_lo.write_text("x", encoding="utf-8")
    is_case_insensitive = (tmp_path / "CASE_PROBE.TMP").exists()
    probe_lo.unlink()
    if not is_case_insensitive:
        return

    ci_dir = tmp_path / "ci_case"
    ci_dir.mkdir()
    ci_lo = ci_dir / "record.lock"
    ci_hi = ci_dir / "RECORD.LOCK"
    race_tok = "f2" * 12
    _write_owner_record(ci_lo, _dead_owner_record(race_tok, lock_name="record.lock"))
    ci_tomb_hi = ci_dir / f".RECORD.LOCK.stale-{race_tok}"
    ci_tomb_lo = ci_dir / f".record.lock.stale-{race_tok}"

    real_rename = os.rename
    a_paused = threading.Event()
    resume_a = threading.Event()
    a_done_rename = threading.Event()
    a_tid: list[int] = []
    a_res: list[DirLock | Exception] = []
    paused_once = False

    def pause_a_upper(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal paused_once
        if (
            a_tid
            and threading.get_ident() == a_tid[0]
            and Path(src) == ci_hi
            and Path(dst) == ci_tomb_hi
            and not paused_once
        ):
            paused_once = True
            a_paused.set()
            assert resume_a.wait(timeout=10.0)
            try:
                real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            finally:
                a_done_rename.set()
            return
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr("os.rename", pause_a_upper)

    def waiter_a() -> None:
        a_tid.append(threading.get_ident())
        try:
            a_res.append(acquire_dir_lock(ci_hi, timeout=600.0, poll_interval=0.01))
        except Exception as exc:  # noqa: BLE001 -- capture thread outcome
            a_res.append(exc)

    ta = threading.Thread(target=waiter_a)
    ta.start()
    assert a_paused.wait(timeout=5.0)

    lease_b = acquire_dir_lock(ci_lo, timeout=1.0, poll_interval=0.01)
    assert lease_b.release() is True
    assert ci_tomb_lo.is_dir()
    os.utime(ci_tomb_lo, (time.time() - 400.0, time.time() - 400.0))

    lease_c = acquire_dir_lock(ci_lo, timeout=0.0)
    try:
        assert ci_tomb_lo.is_dir(), "C pruned tombstone despite A's uppercase .RECORD.LOCK.guard-*"
        resume_a.set()
        assert a_done_rename.wait(timeout=5.0)
        time.sleep(0.05)
        assert a_res == []
        assert json.loads((ci_lo / OWNER_FILE_NAME).read_text(encoding="utf-8"))["token"] == (
            lease_c.token
        )
        assert lease_c.release() is True
    finally:
        resume_a.set()
        ta.join(timeout=5.0)
        monkeypatch.setattr("os.rename", real_rename)
    assert len(a_res) == 1 and isinstance(a_res[0], DirLock)
    assert a_res[0].release() is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX dir_fd ESTALE guard test")
def test_d3_estale_on_guard_open_fstat_and_read_fails_closed_preserving_tombstone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D3: ESTALE on guard open, fstat, or read returns unreadable (block_all=True), never absent."""
    # Direct _read_reclaim_guard_file / _scan_reclaim_guards unit checks for open, fstat, read.
    unit_dir = tmp_path / "unit"
    unit_dir.mkdir()
    unit_guard = ml._publish_reclaim_guard(unit_dir / "g.lock", "aa" * 12)
    real_open = os.open
    real_fstat = os.fstat
    real_read = os.read

    for mode in ("open", "fstat", "read"):
        guard_fds: set[int] = set()

        def spy_open(
            path: os.PathLike[str] | str,
            flags: int,
            mode_bits: int = 0o777,
            *,
            dir_fd: int | None = None,
            _mode: str = mode,
            _guard_fds: set[int] = guard_fds,
        ) -> int:
            if Path(path).name == unit_guard.name:
                if _mode == "open":
                    raise OSError(errno.ESTALE, "simulated ESTALE on guard open")
                fd = real_open(path, flags, mode_bits, dir_fd=dir_fd)
                _guard_fds.add(fd)
                return fd
            return real_open(path, flags, mode_bits, dir_fd=dir_fd)

        def spy_fstat(
            fd: int,
            _mode: str = mode,
            _guard_fds: set[int] = guard_fds,
        ) -> os.stat_result:
            if _mode == "fstat" and fd in _guard_fds:
                raise OSError(errno.ESTALE, "simulated ESTALE on guard fstat")
            return real_fstat(fd)

        def spy_read(
            fd: int,
            n: int,
            _mode: str = mode,
            _guard_fds: set[int] = guard_fds,
        ) -> bytes:
            if _mode == "read" and fd in _guard_fds:
                raise OSError(errno.ESTALE, "simulated ESTALE on guard read")
            return real_read(fd, n)

        monkeypatch.setattr("os.open", spy_open)
        monkeypatch.setattr("os.fstat", spy_fstat)
        monkeypatch.setattr("os.read", spy_read)
        blocked, block_all = ml._scan_reclaim_guards(unit_dir, "g.lock")
        monkeypatch.setattr("os.open", real_open)
        monkeypatch.setattr("os.fstat", real_fstat)
        monkeypatch.setattr("os.read", real_read)
        assert block_all is True, f"expected block_all=True on ESTALE during {mode}"
        assert blocked == set()
        assert unit_guard.is_file()

    # Delayed-waiter end-to-end reproduction for both open and read ESTALE across all scans.
    real_rename = os.rename
    for fail_phase in ("open", "read"):
        case_dir = tmp_path / f"estale_{fail_phase}"
        case_dir.mkdir()
        lock_path = case_dir / "data.lock"
        dead_tok = ("d3" if fail_phase == "open" else "d4") * 12
        _write_owner_record(lock_path, _dead_owner_record(dead_tok, lock_name="data.lock"))
        tombstone = case_dir / f".data.lock.stale-{dead_tok}"

        a_paused = threading.Event()
        resume_a = threading.Event()
        a_done_rename = threading.Event()
        a_tid: list[int] = []
        a_res: list[DirLock | Exception] = []
        paused_once = False

        def pause_a(
            src: os.PathLike[str] | str,
            dst: os.PathLike[str] | str,
            *,
            src_dir_fd: int | None = None,
            dst_dir_fd: int | None = None,
            _lock_path: Path = lock_path,
            _tombstone: Path = tombstone,
            _a_tid: list[int] = a_tid,
            _a_paused: threading.Event = a_paused,
            _resume_a: threading.Event = resume_a,
            _a_done: threading.Event = a_done_rename,
        ) -> None:
            nonlocal paused_once
            if (
                _a_tid
                and threading.get_ident() == _a_tid[0]
                and Path(src) == _lock_path
                and Path(dst) == _tombstone
                and not paused_once
            ):
                paused_once = True
                _a_paused.set()
                assert _resume_a.wait(timeout=10.0)
                try:
                    real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
                finally:
                    _a_done.set()
                return
            real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        monkeypatch.setattr("os.rename", pause_a)

        def waiter_a(
            _lock_path: Path = lock_path,
            _a_tid: list[int] = a_tid,
            _a_res: list[DirLock | Exception] = a_res,
        ) -> None:
            _a_tid.append(threading.get_ident())
            try:
                _a_res.append(acquire_dir_lock(_lock_path, timeout=600.0, poll_interval=0.01))
            except Exception as exc:  # noqa: BLE001 -- capture thread outcome
                _a_res.append(exc)

        ta = threading.Thread(target=waiter_a)
        ta.start()
        assert a_paused.wait(timeout=5.0)
        a_guards = [p for p in case_dir.iterdir() if p.name.startswith(".data.lock.guard-")]
        assert len(a_guards) == 1
        a_guard_name = a_guards[0].name

        lease_b = acquire_dir_lock(lock_path, timeout=1.0, poll_interval=0.01)
        assert lease_b.release() is True
        assert tombstone.is_dir()
        os.utime(tombstone, (time.time() - 400.0, time.time() - 400.0))

        # Inject ESTALE on EVERY open or read of A's guard during C's acquire/prune.
        injected_count = 0
        opened_a_guard_fds: set[int] = set()

        def estale_open(
            path: os.PathLike[str] | str,
            flags: int,
            mode_bits: int = 0o777,
            *,
            dir_fd: int | None = None,
            _guard_name: str = a_guard_name,
            _phase: str = fail_phase,
            _fds: set[int] = opened_a_guard_fds,
        ) -> int:
            nonlocal injected_count
            if Path(path).name == _guard_name:
                if _phase == "open":
                    injected_count += 1
                    raise OSError(errno.ESTALE, "simulated ESTALE opening A guard")
                fd = real_open(path, flags, mode_bits, dir_fd=dir_fd)
                _fds.add(fd)
                return fd
            return real_open(path, flags, mode_bits, dir_fd=dir_fd)

        def estale_read(
            fd: int,
            n: int,
            _phase: str = fail_phase,
            _fds: set[int] = opened_a_guard_fds,
        ) -> bytes:
            nonlocal injected_count
            if _phase == "read" and fd in _fds:
                injected_count += 1
                raise OSError(errno.ESTALE, "simulated ESTALE reading A guard")
            return real_read(fd, n)

        monkeypatch.setattr("os.open", estale_open)
        monkeypatch.setattr("os.read", estale_read)
        lease_c = acquire_dir_lock(lock_path, timeout=0.0)
        monkeypatch.setattr("os.open", real_open)
        monkeypatch.setattr("os.read", real_read)
        try:
            assert injected_count >= 1
            assert tombstone.is_dir(), f"C pruned tombstone on guard {fail_phase} ESTALE"
            resume_a.set()
            assert a_done_rename.wait(timeout=5.0)
            time.sleep(0.05)
            assert a_res == []
            assert (
                json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))["token"]
                == lease_c.token
            )
            assert lease_c.release() is True
        finally:
            resume_a.set()
            ta.join(timeout=5.0)
            monkeypatch.setattr("os.rename", real_rename)
        assert len(a_res) == 1 and isinstance(a_res[0], DirLock)
        assert a_res[0].release() is True


@pytest.mark.skipif(not hasattr(os, "pathconf"), reason="POSIX PC_NAME_MAX boundary test")
def test_d4_sidecar_32_byte_boundary_221_222_223_and_224_rejects_at_acquire(
    tmp_path: Path,
) -> None:
    """D4: Equal 32-byte overhead lets 221-223B names acquire+release and rejects 224B at acquire."""
    name_max = os.pathconf(tmp_path, "PC_NAME_MAX")
    max_ok = name_max - 32
    if name_max == 255:
        assert max_ok == 223

    sub_release_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from metaproc.io.mkdir_lock import release_dir_lock\n"
        "ok = release_dir_lock(\n"
        "    Path(sys.argv[1]),\n"
        "    token=sys.argv[2],\n"
        "    expected_dev=int(sys.argv[3]),\n"
        "    expected_ino=int(sys.argv[4]),\n"
        ")\n"
        "assert ok is True, f'expected True, got {ok!r}'\n"
    )

    for length in (max_ok - 2, max_ok - 1, max_ok):
        case_dir = tmp_path / f"len_{length}"
        case_dir.mkdir()
        lock_path = case_dir / ("a" * length)
        assert len(lock_path.name.encode("utf-8")) == length

        # 1. Context manager API.
        with dir_lock(lock_path, timeout=0.0):
            assert lock_path.is_dir()
        assert list(case_dir.iterdir()) == []

        # 2. Split API self-release.
        lease = acquire_dir_lock(lock_path, timeout=0.0)
        assert lease.release() is True
        assert list(case_dir.iterdir()) == []

        # 3. Non-self subprocess release of the exact same handle.
        lease_sub = acquire_dir_lock(lock_path, timeout=0.0)
        assert (
            lease_sub.token is not None and lease_sub.dev is not None and lease_sub.ino is not None
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                sub_release_script,
                str(lock_path),
                lease_sub.token,
                str(lease_sub.dev),
                str(lease_sub.ino),
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        assert proc.returncode == 0, f"len={length} stderr={proc.stderr!r}"
        assert list(case_dir.iterdir()) == []

    # 4. Dead-lock quarantine + prune also works at the exact 223-byte boundary.
    q_dir = tmp_path / "quarantine_max"
    q_dir.mkdir()
    q_lock = q_dir / ("b" * max_ok)
    q_tok = "ab" * 12
    _write_owner_record(q_lock, _dead_owner_record(q_tok, lock_name=q_lock.name))
    q_lease = acquire_dir_lock(q_lock, timeout=0.0)
    tomb = q_dir / f".{q_lock.name}.stale-{q_tok}"
    assert tomb.is_dir()
    assert q_lease.release() is True
    os.utime(
        tomb,
        (time.time() - (QUARANTINE_RETENTION_S + 60), time.time() - (QUARANTINE_RETENTION_S + 60)),
    )
    ml._prune_expired_sidecars(q_lock, QUARANTINE_RETENTION_S, now_s=time.time())
    assert list(q_dir.iterdir()) == []

    # 5. 224 bytes (max_ok + 1) fails immediately at acquire with ENAMETOOLONG before publication.
    too_long_dir = tmp_path / "too_long"
    too_long_dir.mkdir()
    too_long = too_long_dir / ("c" * (max_ok + 1))
    with pytest.raises(OSError) as exc_info:
        acquire_dir_lock(too_long, timeout=0.0)
    assert exc_info.value.errno == errno.ENAMETOOLONG
    assert not too_long.exists()
    assert list(too_long_dir.iterdir()) == []

    with pytest.raises(OSError) as ctx_exc:
        with dir_lock(too_long, timeout=0.0):
            pass
    assert ctx_exc.value.errno == errno.ENAMETOOLONG
    assert list(too_long_dir.iterdir()) == []


def test_d5_ambiguous_rename_eio_reconciles_post_rename_and_preserves_other_holder_pre_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D5: Ambiguous EIO after os.rename releases our committed lock; pre-rename EIO preserves holder."""
    lock_path = tmp_path / "eio.lock"
    real_rename = os.rename
    post_eio_injected = False

    def commit_then_eio(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal post_eio_injected
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(dst) == lock_path and not post_eio_injected:
            post_eio_injected = True
            raise OSError(errno.EIO, "simulated ambiguous post-rename EIO")

    monkeypatch.setattr("os.rename", commit_then_eio)
    with pytest.raises(OSError, match="ambiguous post-rename EIO") as exc_info:
        acquire_dir_lock(lock_path, timeout=0.5)
    monkeypatch.setattr("os.rename", real_rename)

    assert exc_info.value.errno == errno.EIO
    assert post_eio_injected is True
    assert not lock_path.exists()
    assert list(tmp_path.iterdir()) == []

    # Immediate retry succeeds without self-deadlock.
    holder = acquire_dir_lock(lock_path, timeout=0.0)
    try:
        # Pre-rename EIO against an existing different holder must leave holder completely intact.
        def fail_before_rename(
            src: os.PathLike[str] | str,
            dst: os.PathLike[str] | str,
            *,
            src_dir_fd: int | None = None,
            dst_dir_fd: int | None = None,
        ) -> None:
            if Path(dst) == lock_path:
                raise OSError(errno.EIO, "simulated pre-rename EIO")
            real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        monkeypatch.setattr("os.rename", fail_before_rename)
        with pytest.raises(OSError, match="pre-rename EIO"):
            acquire_dir_lock(lock_path, timeout=0.5)
        monkeypatch.setattr("os.rename", real_rename)

        assert lock_path.is_dir()
        rec = json.loads((lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8"))
        assert rec["token"] == holder.token
        assert os.lstat(lock_path).st_ino == holder.ino
        assert not [p for p in tmp_path.iterdir() if ".stage-" in p.name]
    finally:
        assert holder.release() is True
    assert list(tmp_path.iterdir()) == []


def test_d6_pruning_requires_explicit_lock_name_and_strict_24_hex_suffix(tmp_path: Path) -> None:
    """D6: Aged sidecars missing lock_name or 24-hex suffix survive under reclaim_dead=False/True."""
    lock_path = tmp_path / "data.lock"
    old = time.time() - 3600

    # 1. Exact Review D reproduction: .data.lock.stale-report/ with owner.json missing lock_name.
    stale_report = tmp_path / ".data.lock.stale-report"
    _write_owner_record(
        stale_report,
        {"version": 2, "token": "report", "host": "local", "pid": os.getpid()},
    )
    os.utime(stale_report, (old, old))

    # 2. Strict 24-hex .stale-, .stage-, and .clean- dirs whose owner.json omits lock_name.
    missing_name_stale = tmp_path / f".data.lock.stale-{'1' * 24}"
    _write_owner_record(missing_name_stale, _dead_owner_record("1" * 24))
    missing_name_stage = tmp_path / f".data.lock.stage-{'2' * 24}"
    _write_owner_record(missing_name_stage, _dead_owner_record("2" * 24))
    missing_name_clean = tmp_path / f".data.lock.clean-{'3' * 24}"
    _write_owner_record(missing_name_clean, _dead_owner_record("3" * 24))
    for p in (missing_name_stale, missing_name_stage, missing_name_clean):
        os.utime(p, (old, old))

    # 3. Positive control: aged .stale-<24hex> WITH matching lock_name="data.lock" IS pruned.
    valid_tok = "4" * 24
    valid_stale = tmp_path / f".data.lock.stale-{valid_tok}"
    _write_owner_record(valid_stale, _dead_owner_record(valid_tok, lock_name="data.lock"))
    os.utime(valid_stale, (old, old))

    for reclaim_dead in (False, True):
        with dir_lock(lock_path, timeout=0.5, reclaim_dead=reclaim_dead):
            assert (stale_report / OWNER_FILE_NAME).is_file()
            assert (missing_name_stale / OWNER_FILE_NAME).is_file()
            assert (missing_name_stage / OWNER_FILE_NAME).is_file()
            assert (missing_name_clean / OWNER_FILE_NAME).is_file()
            assert not valid_stale.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX dir_fd ESTALE refresh test")
def test_e1_repeated_estale_in_refresh_never_returns_absent_or_bypasses_zero_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E1: Repeated ESTALE in _refresh_verified_dead_dir_mtime returns failed and bounds timeout=0."""
    lock_path = tmp_path / "e1.lock"

    # Acquire lock in a real subprocess and let it exit without releasing.
    sub_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from metaproc.io.mkdir_lock import acquire_dir_lock\n"
        "lease = acquire_dir_lock(Path(sys.argv[1]), timeout=0.5)\n"
        "print(lease.token)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", sub_script, str(lock_path)],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    dead_token = proc.stdout.strip()
    orig_owner_text = (lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8")
    orig_stat = os.lstat(lock_path)

    real_refresh = ml._refresh_verified_dead_dir_mtime
    real_open = os.open
    refresh_calls = 0

    def estale_on_refresh_open(
        path: Path,
        *,
        expected_dev: int,
        expected_ino: int,
        expected_token: str,
        deadline: float | None = None,
        raise_on_error: bool = False,
    ) -> str:
        nonlocal refresh_calls
        refresh_calls += 1

        def fail_open(
            p: os.PathLike[str] | str,
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            if dir_fd is None and Path(p) == lock_path:
                raise OSError(errno.ESTALE, "simulated ESTALE during refresh open")
            return real_open(p, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr("os.open", fail_open)
        try:
            return real_refresh(
                path,
                expected_dev=expected_dev,
                expected_ino=expected_ino,
                expected_token=expected_token,
                deadline=deadline,
                raise_on_error=raise_on_error,
            )
        finally:
            monkeypatch.setattr("os.open", real_open)

    # Direct check: ESTALE returns "failed" (never "absent") and raises under raise_on_error=True.
    assert (
        estale_on_refresh_open(
            lock_path,
            expected_dev=orig_stat.st_dev,
            expected_ino=orig_stat.st_ino,
            expected_token=dead_token,
            raise_on_error=False,
        )
        == "failed"
    )
    with pytest.raises(OSError) as estale_exc:
        estale_on_refresh_open(
            lock_path,
            expected_dev=orig_stat.st_dev,
            expected_ino=orig_stat.st_ino,
            expected_token=dead_token,
            raise_on_error=True,
        )
    assert estale_exc.value.errno == errno.ESTALE

    # End-to-end with timeout=0: must terminate with bounded calls and unchanged owner.
    refresh_calls = 0
    monkeypatch.setattr(ml, "_refresh_verified_dead_dir_mtime", estale_on_refresh_open)
    with pytest.raises(LockTimeoutError):
        acquire_dir_lock(lock_path, timeout=0.0)
    monkeypatch.setattr(ml, "_refresh_verified_dead_dir_mtime", real_refresh)

    assert 1 <= refresh_calls <= 3, f"expected bounded refresh calls, got {refresh_calls}"
    assert (lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8") == orig_owner_text
    assert os.lstat(lock_path).st_ino == orig_stat.st_ino

    # Clean recovery succeeds once ESTALE clears.
    recovered = acquire_dir_lock(lock_path, timeout=0.0)
    assert recovered.release() is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX dir_fd EIO live-path test")
def test_e2_release_preserves_io_errors_in_live_path_check_guard_and_utime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2: release_dir_lock propagates EIO from os.lstat in _dir_handle_matches_live_path and utime."""
    lock_path = tmp_path / "e2.lock"
    sub_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from metaproc.io.mkdir_lock import acquire_dir_lock\n"
        "lease = acquire_dir_lock(Path(sys.argv[1]), timeout=0.5)\n"
        "print(lease.token)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", sub_script, str(lock_path)],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    tok = proc.stdout.strip()
    orig_owner_text = (lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8")

    # 1. Inject EIO from os.lstat(lock_path) inside _dir_handle_matches_live_path during
    #    _refresh_verified_dead_dir_mtime (3rd live-path check in release_dir_lock).
    real_matches = ml._dir_handle_matches_live_path
    real_lstat = os.lstat
    match_calls = 0

    def eio_on_nth_live_check(
        path: Path,
        dir_fd: int,
        fst: os.stat_result,
        *,
        raise_on_error: bool = False,
        target_call: int = 3,
    ) -> bool:
        nonlocal match_calls
        match_calls += 1
        if match_calls == target_call and path == lock_path:

            def fail_lstat(
                p: os.PathLike[str] | str, *, dir_fd: int | None = None
            ) -> os.stat_result:
                if dir_fd is None and Path(p) == lock_path:
                    raise OSError(errno.EIO, "simulated lstat EIO in live-path check")
                return real_lstat(p, dir_fd=dir_fd)

            monkeypatch.setattr("os.lstat", fail_lstat)
            try:
                return real_matches(path, dir_fd, fst, raise_on_error=raise_on_error)
            finally:
                monkeypatch.setattr("os.lstat", real_lstat)
        return real_matches(path, dir_fd, fst, raise_on_error=raise_on_error)

    for target_call in (1, 2, 3):
        match_calls = 0
        monkeypatch.setattr(
            ml,
            "_dir_handle_matches_live_path",
            lambda p, fd, fst, *, raise_on_error=False, _tc=target_call: eio_on_nth_live_check(
                p, fd, fst, raise_on_error=raise_on_error, target_call=_tc
            ),
        )
        with pytest.raises(OSError, match="simulated lstat EIO") as exc_info:
            release_dir_lock(lock_path, token=tok)
        monkeypatch.setattr(ml, "_dir_handle_matches_live_path", real_matches)
        assert exc_info.value.errno == errno.EIO
        assert (lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8") == orig_owner_text
        assert not [p for p in tmp_path.iterdir() if ".guard-" in p.name]

    # 2. Inject EIO from os.utime during _refresh_verified_dead_dir_mtime.
    real_utime = os.utime

    def fail_utime(path: Any, times: Any = None, **kwargs: Any) -> None:
        raise OSError(errno.EIO, "simulated utime EIO during release")

    monkeypatch.setattr("os.utime", fail_utime)
    with pytest.raises(OSError, match="simulated utime EIO") as utime_exc:
        release_dir_lock(lock_path, token=tok)
    monkeypatch.setattr("os.utime", real_utime)
    assert utime_exc.value.errno == errno.EIO
    assert (lock_path / OWNER_FILE_NAME).read_text(encoding="utf-8") == orig_owner_text
    assert not [p for p in tmp_path.iterdir() if ".guard-" in p.name]

    # 3. Clean retry succeeds and leaves directory completely empty.
    assert release_dir_lock(lock_path, token=tok) is True
    assert list(tmp_path.iterdir()) == []
