"""Tests for disk-backed RunPool host admission."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from metaproc.io import process_liveness as pl_rules
from metaproc.io.process_liveness import (
    current_process_identity,
    local_boot_id,
    local_machine_id,
)
from metaproc.runpool import host_admission as ha
from metaproc.runpool.host_admission import (
    DEFAULT_HOST_ADMISSION_TIMEOUT_S,
    EMPTY_SLOT_GRACE_S,
    SLOT_QUARANTINE_RETENTION_S,
    UNRECORDED_LEASE_GRACE_S,
    HostAdmissionGate,
    list_host_admission_slots,
)


def test_reclaims_stale_slot_when_recorded_processes_are_dead(tmp_path: Path) -> None:
    namespace_dir = tmp_path / "slots" / "local-agents"
    slot_dir = namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)
    _ = (slot_dir / "lease.json").write_text(
        json.dumps(
            {
                "schema": "metaproc.runpool.host-admission/v1",
                "namespace": "local-agents",
                "slot_id": 0,
                "limit": 1,
                "token": "old",
                "label": "old",
                "pool_id": "old-pool",
                "owner_pid": 999999999,
                "owner_create_time": None,
                "child_pid": None,
                "child_create_time": None,
                "acquired_at": "2026-05-17T00:00:00Z",
                "updated_at": "2026-05-17T00:00:00Z",
                "metadata": {},
            }
        ),
        encoding="utf-8",
    )
    old_mtime = time.time() - UNRECORDED_LEASE_GRACE_S - 1
    os.utime(slot_dir, (old_mtime, old_mtime))

    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)

    async def _run():
        lease = await gate.acquire(label="new", pool_id="pool-new")
        assert lease.slot_id == 0
        assert lease.token != "old"
        gate.release(lease)

    asyncio.run(_run())
    assert not slot_dir.exists()


def test_does_not_reclaim_slot_with_live_child(tmp_path: Path) -> None:
    namespace_dir = tmp_path / "slots" / "local-agents"
    slot_dir = namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)
    _ = (slot_dir / "lease.json").write_text(
        json.dumps(
            {
                "schema": "metaproc.runpool.host-admission/v1",
                "namespace": "local-agents",
                "slot_id": 0,
                "limit": 2,
                "token": "old",
                "label": "old",
                "pool_id": "old-pool",
                "owner_pid": 999999999,
                "owner_create_time": None,
                "child_pid": os.getpid(),
                "child_create_time": None,
                "acquired_at": "2026-05-17T00:00:00Z",
                "updated_at": "2026-05-17T00:00:00Z",
                "metadata": {},
            }
        ),
        encoding="utf-8",
    )

    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=2, poll_interval_s=0.01)

    async def _run():
        lease = await gate.acquire(label="new", pool_id="pool-new")
        assert lease.slot_id == 1
        gate.release(lease)

    asyncio.run(_run())
    assert slot_dir.exists()
    shutil.rmtree(slot_dir)


def test_does_not_reclaim_recent_unrecorded_lease(tmp_path: Path) -> None:
    namespace_dir = tmp_path / "slots" / "local-agents"
    slot_dir = namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)
    _ = (slot_dir / "lease.json").write_text(
        json.dumps(
            {
                "schema": "metaproc.runpool.host-admission/v1",
                "namespace": "local-agents",
                "slot_id": 0,
                "limit": 1,
                "token": "old",
                "label": "old",
                "pool_id": "old-pool",
                "owner_pid": 999999999,
                "owner_create_time": None,
                "child_pid": None,
                "child_create_time": None,
                "acquired_at": "2026-05-17T00:00:00Z",
                "updated_at": "2026-05-17T00:00:00Z",
                "metadata": {},
            }
        ),
        encoding="utf-8",
    )

    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)

    async def _run():
        try:
            _ = await asyncio.wait_for(
                gate.acquire(label="new", pool_id="pool-new"),
                timeout=0.05,
            )
        except TimeoutError:
            return
        raise AssertionError("recent unrecorded lease should not be reclaimed")

    asyncio.run(_run())
    assert slot_dir.exists()
    shutil.rmtree(slot_dir)


def test_acquire_times_out_when_all_slots_remain_live(tmp_path: Path) -> None:
    gate = HostAdmissionGate(
        root_dir=tmp_path / "slots",
        limit=1,
        poll_interval_s=0.005,
        acquire_timeout_s=0.02,
    )

    async def _run() -> None:
        lease = await gate.acquire(label="first", pool_id="pool-first")
        refusals: list[str] = []
        with pytest.raises(TimeoutError, match="host admission slot"):
            await gate.acquire(
                label="second", pool_id="pool-second", on_wait=lambda: refusals.append("wait")
            )
        assert refusals == ["wait"]
        gate.release(lease)

    asyncio.run(_run())


def test_the_suite_never_uses_the_host_wide_slot_root() -> None:
    """A test gate without a root shares no slots with live runs on the machine."""
    gate = HostAdmissionGate(root_dir=None, limit=1)
    assert gate.root_dir != Path.home() / ".metaproc" / "runpool" / "host-slots"
    assert list_host_admission_slots() == []


def test_two_launchers_stale_slot_reclaim_aba_never_deletes_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two launchers racing to reclaim dead slot-0 cannot delete the winner's new slot."""
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    slot_dir = namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)
    (slot_dir / "lease.json").write_text(
        json.dumps(
            {
                "schema": "metaproc.runpool.host-admission/v1",
                "namespace": "local-agents",
                "slot_id": 0,
                "limit": 1,
                "token": "dead-slot-token",
                "label": "dead",
                "pool_id": "dead-pool",
                "owner_pid": 999999999,
                "owner_create_time": None,
                "child_pid": None,
                "child_create_time": None,
                "acquired_at": "2026-05-17T00:00:00Z",
                "updated_at": "2026-05-17T00:00:00Z",
                "metadata": {},
            }
        ),
        encoding="utf-8",
    )
    old_mtime = time.time() - UNRECORDED_LEASE_GRACE_S - 5
    os.utime(slot_dir, (old_mtime, old_mtime))

    real_quarantine = ha._quarantine_slot_dir
    l2_inspected = threading.Event()
    l1_acquired = threading.Event()
    l2_done = threading.Event()
    leases: list[object] = []
    quarantine_calls = 0
    call_lock = threading.Lock()

    def gated_quarantine(target: Path, inspection: ha._SlotInspection) -> bool:
        nonlocal quarantine_calls
        with call_lock:
            quarantine_calls += 1
            call_num = quarantine_calls
        if call_num == 1:
            # First caller (launcher 2) pauses after inspecting dead slot until launcher 1 wins.
            l2_inspected.set()
            assert l1_acquired.wait(timeout=5.0)
        return real_quarantine(target, inspection)

    monkeypatch.setattr(ha, "_quarantine_slot_dir", gated_quarantine)

    gate1 = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    gate2 = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.15
    )

    def launcher2() -> None:
        try:
            lease = asyncio.run(gate2.acquire(label="l2", pool_id="p2"))
            leases.append(lease)
        except TimeoutError:
            pass
        finally:
            l2_done.set()

    t2 = threading.Thread(target=launcher2)
    t2.start()
    assert l2_inspected.wait(timeout=5.0)

    lease1 = asyncio.run(gate1.acquire(label="l1", pool_id="p1"))
    leases.append(lease1)
    l1_acquired.set()
    t2.join(timeout=5.0)
    assert l2_done.is_set()

    try:
        assert len(leases) == 1
        assert slot_dir.is_dir()
        payload = json.loads((slot_dir / "lease.json").read_text(encoding="utf-8"))
        assert payload["token"] == lease1.token
        # Quarantine tombstone exists and is ignored by read-only listing.
        assert (namespace_dir / ".slot-0.stale-dead-slot-token").is_dir()
        listed = list_host_admission_slots(root_dir=slots_root)
        assert len(listed) == 1
        assert listed[0].label == "l1"
    finally:
        gate1.release(lease1)


def test_evicted_holder_late_release_and_record_child_cannot_clobber_or_resurrect(
    tmp_path: Path,
) -> None:
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)

    lease1 = asyncio.run(gate.acquire(label="first", pool_id="p1"))
    gate.release(lease1)
    assert not lease1.slot_dir.exists()

    # 1. Late record_child on a released slot must NOT resurrect slot-0.
    gate.record_child(lease1, child_pid=os.getpid(), external_id="child1", backend="local")
    assert not lease1.slot_dir.exists()

    # 2. Successor acquires slot-0; displaced holder's late release and record_child must be no-ops.
    lease2 = asyncio.run(gate.acquire(label="second", pool_id="p2"))
    try:
        gate.record_child(lease1, child_pid=os.getpid(), external_id="stale", backend="local")
        gate.release(lease1)
        assert lease2.slot_dir.is_dir()
        payload = json.loads(lease2.lease_file.read_text(encoding="utf-8"))
        assert payload["token"] == lease2.token
        assert payload["child_pid"] is None
    finally:
        gate.release(lease2)


def test_host_admission_refuses_symlinks_and_fails_closed_on_remote_scope(tmp_path: Path) -> None:
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    namespace_dir.mkdir(parents=True)

    target = tmp_path / "victim"
    target.mkdir()
    keep = target / "precious.txt"
    keep.write_text("do not delete", encoding="utf-8")
    slot_symlink = namespace_dir / "slot-0"
    slot_symlink.symlink_to(target, target_is_directory=True)

    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.04
    )
    with pytest.raises(TimeoutError):
        asyncio.run(gate.acquire(label="x", pool_id="p"))
    assert slot_symlink.is_symlink()
    assert keep.read_text(encoding="utf-8") == "do not delete"
    # The symlink blocks slot-0, so the operator view lists it instead of hiding it.
    [listed_symlink] = list_host_admission_slots(root_dir=slots_root)
    assert listed_symlink.status == "unreadable"
    assert listed_symlink.unreadable_detail == "slot path is a symlink"

    # Foreign-host slot with a dead-looking PID fails closed (never reclaimed).
    slot_symlink.unlink()
    slot_dir = namespace_dir / "slot-0"
    slot_dir.mkdir()
    (slot_dir / "lease.json").write_text(
        json.dumps(
            {
                "schema": "metaproc.runpool.host-admission/v1",
                "namespace": "local-agents",
                "slot_id": 0,
                "limit": 1,
                "token": "remote-tok",
                "label": "remote",
                "pool_id": "remote-pool",
                "owner_host": "other-host.example",
                "owner_boot_id": "other-boot",
                "owner_pidns": None,
                "owner_pid": 999999999,
                "owner_create_time": 1.0,
                "child_pid": None,
                "child_create_time": None,
                "acquired_at": "2026-05-17T00:00:00Z",
                "updated_at": "2026-05-17T00:00:00Z",
                "metadata": {},
            }
        ),
        encoding="utf-8",
    )
    old_mtime = time.time() - UNRECORDED_LEASE_GRACE_S - 10
    os.utime(slot_dir, (old_mtime, old_mtime))

    with pytest.raises(TimeoutError):
        asyncio.run(gate.acquire(label="x", pool_id="p"))
    assert slot_dir.is_dir()
    listed = list_host_admission_slots(root_dir=slots_root)
    assert len(listed) == 1
    # The gate cannot prove a remote owner dead, so the listing says so instead of "alive".
    assert listed[0].status == "unknown"
    assert listed[0].owner_alive is None


def test_host_admission_prunes_expired_quarantines(tmp_path: Path) -> None:
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    # Retention must exceed acquire_timeout_s + SLOT_QUARANTINE_RETENTION_S.
    still_retained = namespace_dir / ".slot-0.stale-midtok"
    still_retained.mkdir(parents=True)
    (still_retained / ".quarantined").write_text("mid\n", encoding="utf-8")
    mid_mtime = time.time() - (SLOT_QUARANTINE_RETENTION_S + 30)
    os.utime(still_retained, (mid_mtime, mid_mtime))

    expired_stale = namespace_dir / ".slot-0.stale-oldtok"
    expired_stale.mkdir(parents=True)
    (expired_stale / ".quarantined").write_text("old\n", encoding="utf-8")
    expired_released = namespace_dir / ".slot-0.released-crashed"
    expired_released.mkdir(parents=True)
    old_mtime = time.time() - (DEFAULT_HOST_ADMISSION_TIMEOUT_S + SLOT_QUARANTINE_RETENTION_S + 30)
    os.utime(expired_stale, (old_mtime, old_mtime))
    os.utime(expired_released, (old_mtime, old_mtime))

    gate = HostAdmissionGate(root_dir=slots_root, limit=1, poll_interval_s=0.01)
    lease = asyncio.run(gate.acquire(label="fresh", pool_id="p"))
    try:
        assert still_retained.is_dir()
        assert not expired_stale.exists()
        assert not expired_released.exists()
    finally:
        gate.release(lease)


def test_posix_pinned_dir_handles_enabled_and_record_child_race_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX dir_fd test")
    assert ha._PINNED_DIR_HANDLES is True

    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)

    # 1. Concurrent replacement during record_child cannot clobber successor's lease.json.
    lease1 = asyncio.run(gate.acquire(label="first", pool_id="p1"))
    real_write = ha._write_lease_in_dir_fd
    lease2_holder: list[ha.HostAdmissionLease] = []
    swapped = False

    def swap_before_write(
        dir_fd: int,
        slot_dir: Path,
        expected_dev: int,
        expected_ino: int,
        payload: dict[str, object],
    ) -> bool:
        nonlocal swapped
        if not swapped:
            swapped = True
            gate.release(lease1)
            lease2_holder.append(asyncio.run(gate.acquire(label="second", pool_id="p2")))
        return real_write(dir_fd, slot_dir, expected_dev, expected_ino, payload)

    monkeypatch.setattr(ha, "_write_lease_in_dir_fd", swap_before_write)
    gate.record_child(lease1, child_pid=os.getpid(), external_id="stale", backend="local")
    monkeypatch.setattr(ha, "_write_lease_in_dir_fd", real_write)

    assert len(lease2_holder) == 1
    lease2 = lease2_holder[0]
    try:
        payload = json.loads(lease2.lease_file.read_text(encoding="utf-8"))
        assert payload["token"] == lease2.token
        assert payload["child_pid"] is None
    finally:
        gate.release(lease2)

    # 2. Concurrent removal during record_child does not raise FileNotFoundError.
    lease3 = asyncio.run(gate.acquire(label="third", pool_id="p3"))

    def unlink_before_write(
        dir_fd: int,
        slot_dir: Path,
        expected_dev: int,
        expected_ino: int,
        payload: dict[str, object],
    ) -> bool:
        gate.release(lease3)
        return real_write(dir_fd, slot_dir, expected_dev, expected_ino, payload)

    monkeypatch.setattr(ha, "_write_lease_in_dir_fd", unlink_before_write)
    gate.record_child(lease3, child_pid=os.getpid(), external_id="gone", backend="local")
    monkeypatch.setattr(ha, "_write_lease_in_dir_fd", real_write)
    assert not lease3.slot_dir.exists()


def test_stale_fd_slot_inspection_race_never_evicts_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)
    l1 = asyncio.run(gate.acquire(label="l1", pool_id="p1"))
    old = time.time() - (EMPTY_SLOT_GRACE_S + 60)
    os.utime(l1.slot_dir, (old, old))

    real_read_fd = ha._read_lease_from_fd
    l2_in_scan = threading.Event()
    l3_active = threading.Event()
    paused = False

    def hooked_read_fd(dir_fd: int) -> tuple[bool, dict[str, object] | None, bool, str]:
        nonlocal paused
        if not paused:
            paused = True
            l2_in_scan.set()
            assert l3_active.wait(timeout=5.0)
        return real_read_fd(dir_fd)

    monkeypatch.setattr(ha, "_read_lease_from_fd", hooked_read_fd)
    inspections: list[ha._SlotInspection] = []
    t = threading.Thread(target=lambda: inspections.append(ha._inspect_slot_dir(l1.slot_dir)))
    t.start()
    assert l2_in_scan.wait(timeout=5.0)

    gate.release(l1)
    l3 = asyncio.run(gate.acquire(label="l3", pool_id="p3"))
    l3_active.set()
    t.join(timeout=5.0)

    try:
        assert len(inspections) == 1
        assert inspections[0].kind == "absent"
        assert l3.slot_dir.is_dir()
        payload = json.loads(l3.lease_file.read_text(encoding="utf-8"))
        assert payload["token"] == l3.token
    finally:
        gate.release(l3)


def test_empty_slot_quarantine_single_reclaimer_protects_successor(tmp_path: Path) -> None:
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)
    slot_dir = gate.namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)
    old = time.time() - (EMPTY_SLOT_GRACE_S + 60)
    os.utime(slot_dir, (old, old))

    snap1 = ha._inspect_slot_dir(slot_dir)
    snap2 = ha._inspect_slot_dir(slot_dir)
    assert snap1.kind == "valid" and snap1.payload is None

    assert ha._quarantine_slot_dir(slot_dir, snap1) is True
    l2 = asyncio.run(gate.acquire(label="l2", pool_id="p2"))
    try:
        assert ha._quarantine_slot_dir(slot_dir, snap2) is False
        assert l2.slot_dir.is_dir()
        payload = json.loads(l2.lease_file.read_text(encoding="utf-8"))
        assert payload["token"] == l2.token
    finally:
        gate.release(l2)


def test_windows_transient_permission_error_retries_on_slot_mkdir_and_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)
    slot_dir = gate.namespace_dir / "slot-0"
    real_mkdir = os.mkdir
    real_rename = os.rename
    mkdir_flaky = 0
    release_flaky = 0

    def flaky_mkdir(
        path: os.PathLike[str] | str, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> None:
        nonlocal mkdir_flaky
        if Path(path) == slot_dir and mkdir_flaky < 2:
            mkdir_flaky += 1
            raise PermissionError("simulated WinError 5")
        real_mkdir(path, mode, dir_fd=dir_fd)

    def flaky_rename(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal release_flaky
        if Path(src) == slot_dir and release_flaky < 2:
            release_flaky += 1
            raise PermissionError("simulated WinError 32")
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    # Create the loop before faking win32: asyncio would otherwise pick its Windows
    # event loop when this is the first loop in the process.
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("os.mkdir", flaky_mkdir)
    try:
        lease = loop.run_until_complete(gate.acquire(label="win", pool_id="pwin"))
    finally:
        loop.close()
    assert mkdir_flaky == 2

    monkeypatch.setattr("os.rename", flaky_rename)
    gate.release(lease)
    assert release_flaky == 2
    assert not slot_dir.exists()


def test_host_admission_uses_fs_server_clock_not_skewed_wall_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = HostAdmissionGate(
        root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01, acquire_timeout_s=0.04
    )
    slot_dir = gate.namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)

    # Skew local wall clock +3600s ahead; fresh empty slot must still be protected by server clock.
    real_time = time.time
    monkeypatch.setattr("time.time", lambda: real_time() + 3600.0)
    with pytest.raises(TimeoutError):
        asyncio.run(gate.acquire(label="skew", pool_id="pskew"))
    assert slot_dir.is_dir()


def test_base_exception_during_slot_init_cleans_up_empty_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)
    slot_dir = gate.namespace_dir / "slot-0"

    def interrupt_init() -> object:
        raise KeyboardInterrupt("simulated interrupt during slot init")

    monkeypatch.setattr(ha, "current_process_identity", interrupt_init)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(gate.acquire(label="boom", pool_id="pboom"))
    assert not slot_dir.exists()


def test_int_or_none_non_finite_and_strict_scope_slot_liveness() -> None:
    assert ha._int_or_none(float("nan")) is None
    assert ha._int_or_none(float("inf")) is None
    assert ha._int_or_none(float("-inf")) is None
    assert ha._int_or_none(42.0) == 42

    # Scoped slot record missing owner_boot_id must fail closed (None), not return dead (False).
    scoped_missing_boot: dict[str, object] = {
        "owner_host": platform.node(),
        "owner_boot_id": None,
        "owner_pidns": None,
        "owner_pid": 2147483647,
        "owner_create_time": 1.0,
    }
    assert (
        ha._slot_process_liveness(
            scoped_missing_boot,
            pid_key="owner_pid",
            create_time_key="owner_create_time",
        )
        is None
    )

    # Remote or malformed owner_pid must fail closed (None), never dead (False).
    for bad_owner in (None, "not-a-pid", float("nan"), True):
        remote_malformed: dict[str, object] = {
            "owner_host": "other-host.example",
            "owner_boot_id": "other-boot",
            "owner_pidns": None,
            "owner_pid": bad_owner,
            "owner_create_time": None,
        }
        assert (
            ha._slot_process_liveness(
                remote_malformed,
                pid_key="owner_pid",
                create_time_key="owner_create_time",
            )
            is None
        )

    # Unbounded acquire_timeout_s=None keeps at least default timeout + quarantine retention.
    unbounded_gate = HostAdmissionGate(root_dir=None, limit=1, acquire_timeout_s=None)
    assert (
        unbounded_gate._quarantine_retention_s()
        >= DEFAULT_HOST_ADMISSION_TIMEOUT_S + SLOT_QUARANTINE_RETENTION_S
    )


def test_stalled_creator_create_only_init_never_admits_two_holders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Creator stalled after os.mkdir(slot-0) cannot share successor I2 via create-only init."""
    slots_root = tmp_path / "slots"
    gate1 = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.08
    )
    gate2 = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    slot_dir = gate1.namespace_dir / "slot-0"

    h1_created_i1 = threading.Event()
    w1_acquired_i2 = threading.Event()
    real_mkdir = os.mkdir
    stalled_once = False

    def stall_after_first_slot_mkdir(
        path: os.PathLike[str] | str, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> None:
        nonlocal stalled_once
        real_mkdir(path, mode, dir_fd=dir_fd)
        if Path(path) == slot_dir and not stalled_once:
            stalled_once = True
            old = time.time() - (EMPTY_SLOT_GRACE_S + 60)
            os.utime(slot_dir, (old, old))
            h1_created_i1.set()
            assert w1_acquired_i2.wait(timeout=5.0)

    monkeypatch.setattr("os.mkdir", stall_after_first_slot_mkdir)

    h1_outcome: list[object] = []

    def run_h1() -> None:
        try:
            h1_outcome.append(asyncio.run(gate1.acquire(label="h1", pool_id="p1")))
        except TimeoutError as exc:
            h1_outcome.append(exc)

    t1 = threading.Thread(target=run_h1)
    t1.start()
    assert h1_created_i1.wait(timeout=5.0)

    # W1 reclaims empty I1 and acquires I2 with its own create-only .lease.init + lease.json.
    lease_w1 = asyncio.run(gate2.acquire(label="w1", pool_id="p2"))
    w1_acquired_i2.set()
    t1.join(timeout=5.0)

    try:
        assert len(h1_outcome) == 1
        assert isinstance(h1_outcome[0], TimeoutError), f"H1 should fail closed, got {h1_outcome}"
        payload = json.loads(lease_w1.lease_file.read_text(encoding="utf-8"))
        assert payload["token"] == lease_w1.token
    finally:
        gate2.release(lease_w1)


def test_orphaned_slot_quarantine_wrapper_recovers_after_retention(tmp_path: Path) -> None:
    """Expired orphaned .slot-0.stale-* wrapper is pruned during contention; fresh one blocks."""
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    slot_dir = namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)
    (slot_dir / "lease.json").write_text(
        json.dumps(
            {
                "schema": "metaproc.runpool.host-admission/v1",
                "namespace": "local-agents",
                "slot_id": 0,
                "limit": 1,
                "token": "dead-orphan-slot",
                "label": "dead",
                "pool_id": "dead-pool",
                "owner_pid": 999999999,
                "owner_create_time": None,
                "child_pid": None,
                "child_create_time": None,
                "acquired_at": "2026-05-17T00:00:00Z",
                "updated_at": "2026-05-17T00:00:00Z",
                "metadata": {},
            }
        ),
        encoding="utf-8",
    )
    old_slot = time.time() - (UNRECORDED_LEASE_GRACE_S + 30)
    os.utime(slot_dir, (old_slot, old_slot))

    q_dir = namespace_dir / ".slot-0.stale-dead-orphan-slot"
    q_dir.mkdir()
    (q_dir / ".quarantined").write_text("quarantined\n", encoding="utf-8")

    # 1. Fresh Q blocks reclamation (ABA safety).
    gate_short = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.03
    )
    with pytest.raises(TimeoutError):
        asyncio.run(gate_short.acquire(label="blocked", pool_id="p"))
    assert q_dir.is_dir()

    # 2. Expired Q (> retention_s) is pruned during contention and slot-0 recovers cleanly.
    old_q = time.time() - 10_000
    os.utime(q_dir, (old_q, old_q))
    gate_recover = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.2
    )
    lease = asyncio.run(gate_recover.acquire(label="recovered", pool_id="p2"))
    try:
        assert lease.slot_id == 0
        assert (q_dir / "dir" / "lease.json").is_file()
    finally:
        gate_recover.release(lease)


def test_unreadable_slot_lease_fails_closed_as_unexpected(tmp_path: Path) -> None:
    """EACCES on slot/lease.json returns unexpected and refuses eviction."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("chmod 000 does not deny root")

    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.04
    )
    lease = asyncio.run(gate.acquire(label="live", pool_id="p"))
    lease.lease_file.chmod(0o000)
    old = time.time() - (EMPTY_SLOT_GRACE_S + 60)
    os.utime(lease.slot_dir, (old, old))
    try:
        insp = ha._inspect_slot_dir(lease.slot_dir)
        assert insp.kind == "unexpected"
        with pytest.raises(TimeoutError):
            asyncio.run(gate.acquire(label="contender", pool_id="p2"))
        assert lease.slot_dir.is_dir()
    finally:
        lease.lease_file.chmod(0o644)
        gate.release(lease)


# --- Clock-independent identity, earlier boots, and fail-closed visibility ---

# An earlier boot id in the form this platform's kernel writes it (upper case on macOS).
_EARLIER_BOOT = (
    "11111111-2222-4333-8444-555555555555".upper()
    if sys.platform == "darwin"
    else "11111111-2222-4333-8444-555555555555"
)


def _uuid_boot_id_required() -> None:
    boot_id = local_boot_id()
    if boot_id is None or not pl_rules._is_exact_boot_id(boot_id):
        pytest.skip("needs an exact kernel boot id (Linux or macOS)")
    if not platform.node() or platform.node().lower() in pl_rules._GENERIC_HOST_NAMES:
        pytest.skip("an empty or generic host name never proves an earlier boot")
    if local_machine_id() is None:
        pytest.skip("an unknown machine id never proves an earlier boot")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="simulates Linux btime")
def test_live_slot_holder_survives_wall_clock_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clock step must not make a live owner and its live child look dead."""
    import psutil._pslinux as pslinux  # noqa: PLC0415 -- Linux-only psutil backend

    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.2
    )
    lease = asyncio.run(gate.acquire(label="live", pool_id="p"))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        gate.record_child(lease, child_pid=child.pid, external_id=None, backend="local")
        payload = json.loads(lease.lease_file.read_text(encoding="utf-8"))
        assert payload["owner_start_ticks"] is not None
        assert payload["child_start_ticks"] is not None

        real_btime = pslinux.boot_time()
        monkeypatch.setattr(pslinux, "boot_time", lambda: real_btime + 2.0)

        with pytest.raises(TimeoutError):
            asyncio.run(gate.acquire(label="contender", pool_id="p2"))
        assert json.loads(lease.lease_file.read_text(encoding="utf-8"))["token"] == lease.token
        [snapshot] = list_host_admission_slots(root_dir=slots_root)
        assert snapshot.status == "alive"
    finally:
        child.kill()
        child.wait()
        gate.release(lease)


_INITIAL_PIDNS = "pid:[4026531836]"
_CONTAINER_PIDNS = "pid:[4026532312]"


def _host_pid_namespace_required() -> None:
    if sys.platform.startswith("linux") and current_process_identity().pidns != _INITIAL_PIDNS:
        pytest.skip("an earlier boot is proven only from the host's own PID namespace")


def test_slot_left_by_an_earlier_boot_of_this_machine_is_reclaimed(tmp_path: Path) -> None:
    """After a reboot, slots held when the host went down are reclaimed, as on main."""
    _uuid_boot_id_required()
    _host_pid_namespace_required()
    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.3
    )
    lease = asyncio.run(gate.acquire(label="crashed", pool_id="old"))
    payload = json.loads(lease.lease_file.read_text(encoding="utf-8"))
    # The owner never released, and the host has rebooted since. Its PID is live now
    # (this test process), which must not matter: no process of an earlier boot survives.
    payload["owner_boot_id"] = _EARLIER_BOOT
    lease.lease_file.write_text(json.dumps(payload), encoding="utf-8")
    day_ago = time.time() - 86_400
    os.utime(lease.slot_dir, (day_ago, day_ago))

    [snapshot] = list_host_admission_slots(root_dir=slots_root)
    assert snapshot.status == "stale"
    assert snapshot.owner_alive is False

    after = asyncio.run(gate.acquire(label="after-reboot", pool_id="new"))
    try:
        assert after.slot_id == 0
        assert after.token != lease.token
    finally:
        gate.release(after)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux PID namespaces")
def test_container_slot_from_an_earlier_boot_is_not_reclaimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strif review M1: a container's slot is unknown after a reboot, never stale.

    Containers started from one image share a host name only if told to, but always a
    machine id, and a container recreated after a reboot can show the same PID namespace
    inode. So a slot whose record and reader share a container's namespace number is
    not proven to be from an earlier boot: it waits for an operator.
    """
    from metaproc.io import process_liveness as pl  # noqa: PLC0415 -- simulate a container

    _uuid_boot_id_required()
    monkeypatch.setattr(pl, "local_pidns", lambda: _CONTAINER_PIDNS)
    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.1
    )
    lease = asyncio.run(gate.acquire(label="container", pool_id="old"))
    payload = json.loads(lease.lease_file.read_text(encoding="utf-8"))
    assert payload["owner_pidns"] == _CONTAINER_PIDNS
    payload["owner_boot_id"] = _EARLIER_BOOT
    lease.lease_file.write_text(json.dumps(payload), encoding="utf-8")
    day_ago = time.time() - 86_400
    os.utime(lease.slot_dir, (day_ago, day_ago))
    try:
        [snapshot] = list_host_admission_slots(root_dir=slots_root)
        assert snapshot.status == "unknown"
        with pytest.raises(TimeoutError):
            asyncio.run(gate.acquire(label="blocked", pool_id="new"))
        assert json.loads(lease.lease_file.read_text(encoding="utf-8"))["token"] == lease.token
    finally:
        gate.release(lease)


def test_slot_from_another_pid_namespace_of_this_boot_is_listed_unknown(tmp_path: Path) -> None:
    """An owner the gate cannot prove dead is never reclaimed and never reported alive."""
    _uuid_boot_id_required()
    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.1
    )
    lease = asyncio.run(gate.acquire(label="container", pool_id="old"))
    payload = json.loads(lease.lease_file.read_text(encoding="utf-8"))
    payload["owner_pidns"] = "pid:[4026500000]"
    lease.lease_file.write_text(json.dumps(payload), encoding="utf-8")
    day_ago = time.time() - 86_400
    os.utime(lease.slot_dir, (day_ago, day_ago))
    try:
        with pytest.raises(TimeoutError):
            asyncio.run(gate.acquire(label="blocked", pool_id="new"))
        [snapshot] = list_host_admission_slots(root_dir=slots_root)
        assert snapshot.status == "unknown"
        assert snapshot.owner_alive is None
        assert snapshot.as_dict()["status"] == "unknown"
    finally:
        gate.release(lease)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux PID namespaces")
def test_slot_with_another_boot_id_from_another_pid_namespace_is_not_reclaimed(
    tmp_path: Path,
) -> None:
    """Review E1, path B: a container shown a private boot id is not an earlier boot."""
    _uuid_boot_id_required()
    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.1
    )
    lease = asyncio.run(gate.acquire(label="container", pool_id="old"))
    payload = json.loads(lease.lease_file.read_text(encoding="utf-8"))
    payload["owner_boot_id"] = _EARLIER_BOOT
    payload["owner_pidns"] = "pid:[4026500000]"
    lease.lease_file.write_text(json.dumps(payload), encoding="utf-8")
    day_ago = time.time() - 86_400
    os.utime(lease.slot_dir, (day_ago, day_ago))
    try:
        with pytest.raises(TimeoutError):
            asyncio.run(gate.acquire(label="blocked", pool_id="new"))
        [snapshot] = list_host_admission_slots(root_dir=slots_root)
        assert snapshot.status == "unknown"
    finally:
        gate.release(lease)


_V070_SLOT = Path(__file__).parent / "fixtures" / "v0_7_0_records" / "slot-lease.json"


@pytest.mark.parametrize("holder", ["live", "exited"])
def test_v070_slot_fixture_is_reclaimed_only_when_its_holder_is_gone(
    tmp_path: Path, holder: str
) -> None:
    """Review E9: a slot record captured from v0.7.0 (no scope fields) is probed by PID."""
    payload = json.loads(_V070_SLOT.read_text(encoding="utf-8"))
    assert "owner_host" not in payload
    if holder == "live":
        pid = os.getpid()
        create_time = ha._process_create_time(pid)
    else:
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        pid, create_time = proc.pid, 1.0
    payload.update(
        owner_pid=pid, owner_create_time=create_time, child_pid=pid, child_create_time=create_time
    )
    slots_root = tmp_path / "slots"
    slot_dir = slots_root / payload["namespace"] / "slot-0"
    slot_dir.mkdir(parents=True)
    (slot_dir / "lease.json").write_text(json.dumps(payload), encoding="utf-8")
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.2
    )
    [snapshot] = list_host_admission_slots(root_dir=slots_root)
    if holder == "live":
        assert snapshot.status == "alive"
        with pytest.raises(TimeoutError):
            asyncio.run(gate.acquire(label="contender", pool_id="new"))
        assert json.loads((slot_dir / "lease.json").read_text(encoding="utf-8")) == payload
    else:
        assert snapshot.status == "stale"
        lease = asyncio.run(gate.acquire(label="contender", pool_id="new"))
        try:
            assert lease.slot_id == 0
            assert lease.token != payload["token"]
        finally:
            gate.release(lease)


@pytest.mark.parametrize(
    "bad_pid", [None, "not-a-pid", float("nan"), 3.5, True, False, 0, -7, "0", "12"]
)
def test_malformed_owner_pid_is_unknown_in_local_scope(bad_pid: object) -> None:
    """The same rule as for orchestrator leases: a PID that is not a positive int is unknown."""
    ident = current_process_identity()
    payload: dict[str, object] = {
        "owner_host": ident.host,
        "owner_machine_id": ident.machine_id,
        "owner_boot_id": ident.boot_id,
        "owner_pidns": ident.pidns,
        "owner_timens": ident.timens,
        "owner_pid": bad_pid,
        "owner_create_time": None,
    }
    assert (
        ha._slot_process_liveness(payload, pid_key="owner_pid", create_time_key="owner_create_time")
        is None
    )
    # A malformed recorded child is unknown too; only a missing child means "none yet".
    payload["owner_pid"] = os.getpid()
    payload["child_pid"] = bad_pid
    expected = False if bad_pid is None else None
    assert (
        ha._slot_process_liveness(payload, pid_key="child_pid", create_time_key="child_create_time")
        is expected
    )


def test_int_or_none_rejects_non_integral_floats() -> None:
    assert ha._int_or_none(3.5) is None
    assert ha._int_or_none(3.0) == 3


def test_unreadable_slot_is_listed_and_its_refusal_logged_once_per_acquire(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    slots_root = tmp_path / "slots"
    slot_dir = slots_root / "local-agents" / "slot-0"
    (slot_dir / "unexpected-subdir").mkdir(parents=True)
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.2
    )
    with caplog.at_level(logging.WARNING, logger="metaproc.runpool.host_admission"):
        with pytest.raises(TimeoutError):
            asyncio.run(gate.acquire(label="blocked", pool_id="p"))
    refusals = [r for r in caplog.records if "Refusing to reclaim" in r.getMessage()]
    assert len(refusals) == 1

    [snapshot] = list_host_admission_slots(root_dir=slots_root)
    assert snapshot.status == "unreadable"
    assert snapshot.unreadable_detail is not None
    assert "unexpected-subdir" in snapshot.unreadable_detail
    assert slot_dir.is_dir()
