"""Tests for disk-backed RunPool host admission."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import platform
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from metaproc.io._lock_fs import (
    is_symlink_or_reparse_point,
    probe_fs_now,
    remove_flat_lock_dir,
)
from metaproc.io.process_liveness import (
    ProcessIdentity,
    current_process_identity,
    local_boot_id,
    parse_float,
)
from metaproc.runpool import host_admission as ha
from metaproc.runpool.host_admission import (
    DEFAULT_HOST_ADMISSION_TIMEOUT_S,
    SLOT_QUARANTINE_RETENTION_S,
    UNRECORDED_LEASE_GRACE_S,
    HostAdmissionGate,
    list_host_admission_slots,
)


def _dead_slot_payload(
    token: str = "old", *, limit: int = 1, slot_name: str | None = None
) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": "metaproc.runpool.host-admission/v1",
        "namespace": "local-agents",
        "slot_id": 0,
        "limit": limit,
        "token": token,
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
    if slot_name is not None:
        payload["slot_name"] = slot_name
    return payload


def test_reclaims_stale_slot_when_recorded_processes_are_dead(tmp_path: Path) -> None:
    namespace_dir = tmp_path / "slots" / "local-agents"
    slot_dir = namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)
    _ = (slot_dir / "lease.json").write_text(json.dumps(_dead_slot_payload()), encoding="utf-8")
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
    payload = _dead_slot_payload(limit=2)
    payload["child_pid"] = os.getpid()
    _ = (slot_dir / "lease.json").write_text(json.dumps(payload), encoding="utf-8")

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
    _ = (slot_dir / "lease.json").write_text(json.dumps(_dead_slot_payload()), encoding="utf-8")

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
        json.dumps(_dead_slot_payload(token="dead-slot-token")),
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

    def gated_quarantine(
        target: Path,
        inspection: ha._SlotInspection,
        *,
        deadline: float | None = None,
    ) -> bool:
        nonlocal quarantine_calls
        with call_lock:
            quarantine_calls += 1
            call_num = quarantine_calls
        if call_num == 1:
            l2_inspected.set()
            assert l1_acquired.wait(timeout=5.0)
        return real_quarantine(target, inspection, deadline=deadline)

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
        # Flat tombstone exists (with lease.json directly inside) and is ignored by listing.
        tombstone = namespace_dir / ".slot-0.stale-dead-slot-token"
        assert (tombstone / "lease.json").is_file()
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
    payload = _dead_slot_payload(token="remote-tok")
    payload.update(
        {
            "owner_host": "other-host.example",
            "owner_boot_id": "other-boot",
            "owner_pidns": None,
            "owner_create_time": 1.0,
        }
    )
    (slot_dir / "lease.json").write_text(json.dumps(payload), encoding="utf-8")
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


def test_host_admission_prunes_expired_flat_sidecars(tmp_path: Path) -> None:
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    # Retention must exceed acquire_timeout_s + SLOT_QUARANTINE_RETENTION_S.
    mid_hex = "11" * 12
    still_retained = namespace_dir / f".slot-0.stale-{mid_hex}"
    still_retained.mkdir(parents=True)
    (still_retained / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token=mid_hex, slot_name="slot-0")), encoding="utf-8"
    )
    mid_mtime = time.time() - (SLOT_QUARANTINE_RETENTION_S + 30)
    os.utime(still_retained, (mid_mtime, mid_mtime))

    old_hex = "22" * 12
    expired_stale = namespace_dir / f".slot-0.stale-{old_hex}"
    expired_stale.mkdir(parents=True)
    (expired_stale / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token=old_hex, slot_name="slot-0")), encoding="utf-8"
    )
    clean_hex = "a" * 24
    expired_cleanup = namespace_dir / f".slot-0.clean-{clean_hex}"
    expired_cleanup.mkdir(parents=True)
    cleanup_payload = _dead_slot_payload(token="33" * 12, slot_name="slot-0")
    (expired_cleanup / "lease.json").write_text(json.dumps(cleanup_payload), encoding="utf-8")
    stage_hex = "b" * 24
    expired_stage = namespace_dir / f".slot-0.stage-{stage_hex}"
    expired_stage.mkdir(parents=True)
    stage_payload = _dead_slot_payload(token=stage_hex, slot_name="slot-0")
    (expired_stage / "lease.json").write_text(json.dumps(stage_payload), encoding="utf-8")
    old_mtime = time.time() - (DEFAULT_HOST_ADMISSION_TIMEOUT_S + SLOT_QUARANTINE_RETENTION_S + 30)
    for sidecar in (expired_stale, expired_cleanup, expired_stage):
        os.utime(sidecar, (old_mtime, old_mtime))

    gate = HostAdmissionGate(root_dir=slots_root, limit=1, poll_interval_s=0.01)
    lease = asyncio.run(gate.acquire(label="fresh", pool_id="p"))
    try:
        assert still_retained.is_dir()
        assert not expired_stale.exists()
        assert not expired_cleanup.exists()
        assert not expired_stage.exists()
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
    old = time.time() - (UNRECORDED_LEASE_GRACE_S + 60)
    os.utime(l1.slot_dir, (old, old))

    real_read_fd = ha._read_lease_from_fd
    l2_in_scan = threading.Event()
    l3_active = threading.Event()
    paused = False

    def hooked_read_fd(dir_fd: int) -> ha._LeaseReadResult:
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


def test_lost_nfs_rename_reply_recovers_owned_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If os.rename commits on server then raises ENOENT on replay, launcher recognizes its win."""
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)
    slot_dir = gate.namespace_dir / "slot-0"
    real_rename = os.rename
    dropped = False

    def drop_reply(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal dropped
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(dst) == slot_dir and not dropped:
            dropped = True
            raise FileNotFoundError("simulated lost NFS RENAME reply")

    monkeypatch.setattr("os.rename", drop_reply)
    lease = asyncio.run(gate.acquire(label="nfs", pool_id="pnfs"))
    monkeypatch.setattr("os.rename", real_rename)
    try:
        assert dropped is True
        payload = json.loads(lease.lease_file.read_text(encoding="utf-8"))
        assert payload["token"] == lease.token
        assert lease.ino == os.lstat(slot_dir).st_ino
    finally:
        gate.release(lease)


def test_windows_transient_permission_error_retries_on_slot_acquire_and_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)
    slot_dir = gate.namespace_dir / "slot-0"
    real_rename = os.rename
    acquire_flaky = 0
    release_flaky = 0

    def flaky_rename(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal acquire_flaky, release_flaky
        if Path(dst) == slot_dir and acquire_flaky < 2:
            acquire_flaky += 1
            raise PermissionError("simulated WinError 5")
        if Path(src) == slot_dir and release_flaky < 2:
            release_flaky += 1
            raise PermissionError("simulated WinError 32")
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    # Create the loop before faking win32: asyncio would otherwise pick its Windows
    # event loop when this is the first loop in the process.
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("os.rename", flaky_rename)
    try:
        lease = loop.run_until_complete(gate.acquire(label="win", pool_id="pwin"))
    finally:
        loop.close()
    assert acquire_flaky == 2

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
    (slot_dir / "lease.json").write_text(json.dumps(_dead_slot_payload()), encoding="utf-8")

    # Skew local wall clock +3600s ahead; fresh unrecorded slot stays protected by server clock.
    real_time = time.time
    monkeypatch.setattr("time.time", lambda: real_time() + 3600.0)
    with pytest.raises(TimeoutError):
        asyncio.run(gate.acquire(label="skew", pool_id="pskew"))
    assert slot_dir.is_dir()


def test_base_exception_during_slot_stage_cleans_up_stage_and_leaves_no_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)
    slot_dir = gate.namespace_dir / "slot-0"

    def interrupt_stage(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt("simulated interrupt during stage write")

    monkeypatch.setattr(ha, "_write_bytes_create_only", interrupt_stage)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(gate.acquire(label="boom", pool_id="pboom"))
    assert not slot_dir.exists()
    assert list(gate.namespace_dir.iterdir()) == []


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


def test_orphaned_slot_tombstone_recovers_after_retention(tmp_path: Path) -> None:
    """Expired non-empty .slot-0.stale-<24hex> is pruned during contention; fresh one blocks."""
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    slot_dir = namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)
    orphan_tok = "0a" * 12
    (slot_dir / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token=orphan_tok, slot_name="slot-0")),
        encoding="utf-8",
    )
    old_slot = time.time() - (UNRECORDED_LEASE_GRACE_S + 30)
    os.utime(slot_dir, (old_slot, old_slot))

    q_dir = namespace_dir / f".slot-0.stale-{orphan_tok}"
    q_dir.mkdir()
    (q_dir / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token=orphan_tok, slot_name="slot-0")), encoding="utf-8"
    )

    # 1. Fresh non-empty tombstone blocks reclamation (ABA safety).
    gate_short = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.03
    )
    with pytest.raises(TimeoutError):
        asyncio.run(gate_short.acquire(label="blocked", pool_id="p"))
    assert q_dir.is_dir()

    # 2. Expired tombstone (> retention_s) is pruned during contention and slot-0 recovers cleanly.
    old_q = time.time() - 10_000
    os.utime(q_dir, (old_q, old_q))
    gate_recover = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.2
    )
    lease = asyncio.run(gate_recover.acquire(label="recovered", pool_id="p2"))
    try:
        assert lease.slot_id == 0
        assert (q_dir / "lease.json").is_file()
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
    old = time.time() - (UNRECORDED_LEASE_GRACE_S + 60)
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


def test_busy_poll_occupied_slots_skips_stage_churn_and_lazy_fs_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Polling live slots creates zero stage dirs (A1) and uncontended acquire skips .fs-clock (A5)."""
    slots_root = tmp_path / "slots"
    holder_gate = HostAdmissionGate(
        root_dir=slots_root, limit=2, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    probe_calls = 0
    real_probe = probe_fs_now

    def spy_probe(parent: Path) -> float:
        nonlocal probe_calls
        probe_calls += 1
        return real_probe(parent)

    monkeypatch.setattr(ha, "probe_fs_now", spy_probe)
    monkeypatch.setattr("metaproc.io._lock_fs.probe_fs_now", spy_probe)
    lease0 = asyncio.run(holder_gate.acquire(label="h0", pool_id="p0"))
    lease1 = asyncio.run(holder_gate.acquire(label="h1", pool_id="p1"))
    assert probe_calls == 0

    stage_mkdirs = 0
    ident_calls = 0
    real_mkdir = os.mkdir
    real_ident = current_process_identity

    def spy_mkdir(
        path: os.PathLike[str] | str, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> None:
        nonlocal stage_mkdirs
        if ".stage-" in Path(path).name:
            stage_mkdirs += 1
        real_mkdir(path, mode, dir_fd=dir_fd)

    def spy_ident() -> ProcessIdentity:
        nonlocal ident_calls
        ident_calls += 1
        return real_ident()

    monkeypatch.setattr("os.mkdir", spy_mkdir)
    monkeypatch.setattr(ha, "current_process_identity", spy_ident)
    waiter_gate = HostAdmissionGate(
        root_dir=slots_root, limit=2, poll_interval_s=0.01, acquire_timeout_s=0.05
    )
    try:
        with pytest.raises(TimeoutError):
            asyncio.run(waiter_gate.acquire(label="waiter", pool_id="pw"))
        assert stage_mkdirs == 0
        assert ident_calls == 1
    finally:
        monkeypatch.setattr("os.mkdir", real_mkdir)
        holder_gate.release(lease0)
        holder_gate.release(lease1)


def test_record_child_leftover_tmp_file_cleaned_and_narrow_sidecar_pruning(
    tmp_path: Path,
) -> None:
    """Orphaned .lease.json.tmp.* is cleaned on release & prune (A3/B7); non-sidecar .slot-* preserved (A10/B12)."""
    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    lease = asyncio.run(gate.acquire(label="tmp-crash", pool_id="ptmp"))
    # Simulate a SIGKILL between _write_bytes_create_only and os.rename in record_child().
    (lease.slot_dir / ".lease.json.tmp.deadbeef12345678").write_text("{}", encoding="utf-8")
    gate.release(lease)
    assert list(gate.namespace_dir.iterdir()) == []

    # Prepare an expired tombstone with leftover .lease.json.tmp.*, a non-sidecar .slot-notes dir,
    # and a foreign-file sidecar (must be refused fail-closed leaving BOTH files intact).
    old = time.time() - 10_000
    old_tmp_tok = "0b" * 12
    expired_with_tmp = gate.namespace_dir / f".slot-0.stale-{old_tmp_tok}"
    expired_with_tmp.mkdir()
    (expired_with_tmp / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token=old_tmp_tok, slot_name="slot-0")), encoding="utf-8"
    )
    (expired_with_tmp / ".lease.json.tmp.cafebabe01020304").write_text("{}", encoding="utf-8")
    os.utime(expired_with_tmp, (old, old))

    non_sidecar = gate.namespace_dir / ".slot-notes"
    non_sidecar.mkdir()
    os.utime(non_sidecar, (old, old))

    foreign_tok = "0c" * 12
    foreign_sidecar = gate.namespace_dir / f".slot-0.stale-{foreign_tok}"
    foreign_sidecar.mkdir()
    (foreign_sidecar / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token=foreign_tok, slot_name="slot-0")), encoding="utf-8"
    )
    (foreign_sidecar / "keep.txt").write_text("do-not-delete", encoding="utf-8")
    os.utime(foreign_sidecar, (old, old))

    lease2 = asyncio.run(gate.acquire(label="prune-check", pool_id="pprune"))
    try:
        assert not expired_with_tmp.exists()
        assert non_sidecar.is_dir()
        assert (foreign_sidecar / "lease.json").is_file()
        assert (foreign_sidecar / "keep.txt").read_text(encoding="utf-8") == "do-not-delete"
    finally:
        gate.release(lease2)


def test_host_admission_release_quarantine_monotonicity_post_commit_and_stale_fd_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify B3 (Windows retry, unified .stale-, concurrent release), A5 post-commit cleanup, A8/B13."""
    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    real_rename = os.rename

    # 1. Windows PermissionError retry on gate.release() re-inspects and preserves successor L2.
    l1 = asyncio.run(gate.acquire(label="l1", pool_id="p1"))
    l2_box: list[ha.HostAdmissionLease] = []
    swapped = False

    def win_retry_slot_swap(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal swapped
        if Path(src) == l1.slot_dir and not swapped:
            swapped = True
            det = l1.slot_dir.parent / ".slot-0.ext-swap"
            real_rename(l1.slot_dir, det)
            remove_flat_lock_dir(det, "lease.json")
            l2_box.append(asyncio.run(gate.acquire(label="l2", pool_id="p2")))
            raise PermissionError("simulated WinError 32 on slot release")
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("os.rename", win_retry_slot_swap)
    gate.release(l1)
    monkeypatch.setattr("os.rename", real_rename)
    monkeypatch.undo()
    assert len(l2_box) == 1
    assert json.loads(l2_box[0].lease_file.read_text(encoding="utf-8"))["token"] == l2_box[0].token
    gate.release(l2_box[0])

    # 2. Windows PermissionError retry on _quarantine_slot_dir re-inspects and preserves live L2.
    slot0 = gate.namespace_dir / "slot-0"
    slot0.mkdir(parents=True, exist_ok=True)
    (slot0 / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token="dead-win-slot")), encoding="utf-8"
    )
    dead_snap = ha._inspect_slot_dir(slot0)
    l2_q: list[ha.HostAdmissionLease] = []
    q_swapped = False

    def win_retry_quarantine_swap(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal q_swapped
        if Path(src) == slot0 and not q_swapped:
            q_swapped = True
            det = slot0.parent / ".slot-0.ext-qswap"
            real_rename(slot0, det)
            remove_flat_lock_dir(det, "lease.json")
            l2_q.append(asyncio.run(gate.acquire(label="q2", pool_id="pq2")))
            raise PermissionError("simulated WinError 32 on slot quarantine")
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("os.rename", win_retry_quarantine_swap)
    assert ha._quarantine_slot_dir(slot0, dead_snap) is False
    monkeypatch.setattr("os.rename", real_rename)
    monkeypatch.undo()
    assert len(l2_q) == 1
    assert json.loads(l2_q[0].lease_file.read_text(encoding="utf-8"))["token"] == l2_q[0].token
    gate.release(l2_q[0])

    # 3. Unified .slot-0.stale-<token>: late release after quarantine cannot evict successor.
    l1_late = asyncio.run(gate.acquire(label="late1", pool_id="pl1"))
    real_inspect = ha._inspect_slot_dir
    l2_late: list[ha.HostAdmissionLease] = []
    intercepted = False

    def quarantine_after_slot_inspect(
        path: Path, *, raise_on_error: bool = False
    ) -> ha._SlotInspection:
        nonlocal intercepted
        insp = real_inspect(path, raise_on_error=raise_on_error)
        if path == l1_late.slot_dir and not intercepted:
            intercepted = True
            assert ha._quarantine_slot_dir(path, insp) is True
            l2_late.append(asyncio.run(gate.acquire(label="late2", pool_id="pl2")))
        return insp

    monkeypatch.setattr(ha, "_inspect_slot_dir", quarantine_after_slot_inspect)
    gate.release(l1_late)
    monkeypatch.setattr(ha, "_inspect_slot_dir", real_inspect)
    assert len(l2_late) == 1
    assert l2_late[0].slot_dir.is_dir()
    assert (l1_late.slot_dir.parent / f".slot-0.stale-{l1_late.token}").is_dir()
    assert (
        json.loads(l2_late[0].lease_file.read_text(encoding="utf-8"))["token"] == l2_late[0].token
    )
    gate.release(l2_late[0])

    # 4. Concurrent in-process gate.release(lease) never deletes successor L2.
    l1_conc = asyncio.run(gate.acquire(label="c1", pool_id="pc1"))
    t1_done_rename = threading.Event()
    t2_ready = threading.Event()
    l2_conc: list[ha.HostAdmissionLease] = []
    first_done = False

    def paced_slot_rename(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal first_done
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(src) == l1_conc.slot_dir and not first_done:
            first_done = True
            t1_done_rename.set()
            assert t2_ready.wait(timeout=5.0)
            l2_conc.append(asyncio.run(gate.acquire(label="c2", pool_id="pc2")))

    monkeypatch.setattr("os.rename", paced_slot_rename)
    t1 = threading.Thread(target=lambda: gate.release(l1_conc))
    t2 = threading.Thread(target=lambda: (t2_ready.set(), gate.release(l1_conc)))
    t1.start()
    assert t1_done_rename.wait(timeout=5.0)
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    monkeypatch.setattr("os.rename", real_rename)
    assert len(l2_conc) == 1
    assert l2_conc[0].slot_dir.is_dir()
    assert (
        json.loads(l2_conc[0].lease_file.read_text(encoding="utf-8"))["token"] == l2_conc[0].token
    )
    gate.release(l2_conc[0])

    # 5. A5: BaseException during post-commit pruning releases the committed slot.
    def interrupt_slot_prune(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt("simulated interrupt during slot prune")

    monkeypatch.setattr(ha, "_prune_expired_slot_sidecars", interrupt_slot_prune)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(gate.acquire(label="post-boom", pool_id="ppb"))
    assert not (gate.namespace_dir / "slot-0").exists()
    monkeypatch.undo()

    # 6. A8/B13: status=="error" on an already-detached dir_fd returns "absent", not "unexpected".
    l_err = asyncio.run(gate.acquire(label="err", pool_id="perr"))
    real_read_lease = ha._read_lease_from_fd

    def detach_and_err(_dir_fd: int) -> tuple[str, dict[str, object] | None, str]:
        monkeypatch.setattr(ha, "_read_lease_from_fd", real_read_lease)
        gate.release(l_err)
        return "error", None, "simulated EIO on detached slot fd"

    monkeypatch.setattr(ha, "_read_lease_from_fd", detach_and_err)
    assert ha._inspect_slot_dir(l_err.slot_dir).kind == "absent"


def test_slot_quarantine_pre_rename_mtime_reparse_huge_json_and_win_inspect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify pre-rename tombstone touch, NTFS reparse rejection, huge JSON guard, and Win inspect."""
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    slot_dir = namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)
    (slot_dir / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token="aged-dead-slot")), encoding="utf-8"
    )
    old = time.time() - 10_000
    os.utime(slot_dir, (old, old))

    # 1. Pre-rename mtime refresh prevents concurrent pruner from deleting new .stale-<token>.
    tombstone = namespace_dir / ".slot-0.stale-aged-dead-slot"
    real_rename = os.rename
    checked_mid_rename = False

    def prune_right_after_slot_rename(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal checked_mid_rename
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(dst) == tombstone:
            assert (time.time() - os.lstat(tombstone).st_mtime) < 5.0
            ha._prune_expired_slot_sidecars(
                namespace_dir,
                SLOT_QUARANTINE_RETENTION_S,
                now_s=time.time(),
            )
            assert tombstone.is_dir(), (
                "concurrent pruner deleted freshly quarantined slot tombstone"
            )
            checked_mid_rename = True

    monkeypatch.setattr("os.rename", prune_right_after_slot_rename)
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    lease = asyncio.run(gate.acquire(label="fresh-tomb", pool_id="pft"))
    monkeypatch.setattr("os.rename", real_rename)
    try:
        assert checked_mid_rename is True
        assert tombstone.is_dir()
    finally:
        gate.release(lease)

    # 2. Huge JSON numbers fail closed without raising OverflowError or ValueError.
    assert parse_float(10**400) is None
    assert ha._parse_json_mapping(b'{"token":"x","owner_pid":' + (b"9" * 5000) + b"}") is None
    huge_payload: dict[str, object] = {
        "owner_host": platform.node(),
        "owner_boot_id": current_process_identity().boot_id,
        "owner_pidns": current_process_identity().pidns,
        "owner_pid": os.getpid(),
        "owner_create_time": 10**400,
    }
    assert (
        ha._slot_process_liveness(
            huge_payload, pid_key="owner_pid", create_time_key="owner_create_time"
        )
        is True
    )

    # 3. Windows NTFS junction / reparse points are refused by inspect, remove, and prune.
    junc_dir = namespace_dir / "slot-junc"
    junc_dir.mkdir()
    (junc_dir / "lease.json").write_text('{"token":"keep"}', encoding="utf-8")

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
    junc_st: Any = _JunctionStat(real_lstat(junc_dir))
    assert is_symlink_or_reparse_point(junc_st) is True

    monkeypatch.setattr(ha, "_PINNED_DIR_HANDLES", False)
    monkeypatch.setattr("metaproc.io._lock_fs.PINNED_DIR_HANDLES", False)

    def lstat_junc(path: os.PathLike[str] | str, *, dir_fd: int | None = None) -> Any:
        st = real_lstat(path, dir_fd=dir_fd)
        return _JunctionStat(st) if (dir_fd is None and Path(path) == junc_dir) else st

    monkeypatch.setattr("os.lstat", lstat_junc)
    junc_insp = ha._inspect_slot_dir(junc_dir)
    assert junc_insp.kind == "unexpected"
    assert "reparse point" in junc_insp.detail
    with pytest.raises(NotADirectoryError):
        remove_flat_lock_dir(junc_dir, "lease.json")
    assert (junc_dir / "lease.json").is_file()
    monkeypatch.setattr("os.lstat", real_lstat)

    # 4. Windows _inspect_slot_dir returns "absent" on transient OSError after concurrent release
    #    and enforces hard byte cap even when lstat().st_size is stale.
    l_win = asyncio.run(gate.acquire(label="win-insp", pool_id="pwi"))
    real_path_open = Path.open

    def open_after_release(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == l_win.lease_file:
            monkeypatch.setattr(Path, "open", real_path_open)
            gate.release(l_win)
            raise PermissionError("simulated WinError 32 after concurrent release")
        return real_path_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_after_release)
    assert ha._inspect_slot_dir(l_win.slot_dir).kind == "absent"

    big_slot = namespace_dir / "slot-big"
    big_slot.mkdir()
    big_lease = big_slot / "lease.json"
    big_lease.write_bytes(
        b'{"token":"big","pad":"' + (b"x" * (ha._MAX_LEASE_FILE_BYTES + 128)) + b'"}'
    )

    class _StaleSizeStat:
        def __init__(self, base: os.stat_result) -> None:
            self.st_mode = base.st_mode
            self.st_dev = base.st_dev
            self.st_ino = base.st_ino
            self.st_mtime = base.st_mtime
            self.st_size = 64

    def lstat_big(path: os.PathLike[str] | str, *, dir_fd: int | None = None) -> Any:
        st = real_lstat(path, dir_fd=dir_fd)
        return _StaleSizeStat(st) if (dir_fd is None and Path(path) == big_lease) else st

    monkeypatch.setattr("os.lstat", lstat_big)
    big_insp = ha._inspect_slot_dir(big_slot)
    assert big_insp.kind == "unexpected"
    assert "exceeds max size" in big_insp.detail


def test_c1_slot_pruning_preserves_unrelated_dirs_and_mismatched_sidecars(tmp_path: Path) -> None:
    """C1: Slot pruning skips unrelated dirs, extra files, empty .stale-*, and token mismatches."""
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    namespace_dir.mkdir(parents=True)
    old = time.time() - 10_000

    # 1. Unrelated dir matching old loose prefix (.slot-0.stage-report) with lease.json + payload.
    stage_report = namespace_dir / ".slot-0.stage-report"
    stage_report.mkdir()
    (stage_report / "lease.json").write_text('{"note": "unrelated"}', encoding="utf-8")
    (stage_report / "payload.txt").write_text("precious", encoding="utf-8")
    os.utime(stage_report, (old, old))

    # 2. Sibling .slot-0.rel-orders directory (must never be pruned).
    rel_orders = namespace_dir / ".slot-0.rel-orders"
    rel_orders.mkdir()
    (rel_orders / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token="other-live-lock")), encoding="utf-8"
    )
    os.utime(rel_orders, (old, old))

    # 3. Strict hex stage name with mismatched token (e.g., independent sibling lock/dir).
    stage_mismatch = namespace_dir / f".slot-0.stage-{'c' * 24}"
    stage_mismatch.mkdir()
    (stage_mismatch / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token="different-token")), encoding="utf-8"
    )
    os.utime(stage_mismatch, (old, old))

    # 4. Strict hex stage name with matching token PLUS unexpected payload.txt.
    hex_tok = "d" * 24
    stage_extra = namespace_dir / f".slot-0.stage-{hex_tok}"
    stage_extra.mkdir()
    p_extra = _dead_slot_payload(token=hex_tok)
    p_extra["slot_name"] = "slot-0"
    (stage_extra / "lease.json").write_text(json.dumps(p_extra), encoding="utf-8")
    (stage_extra / "payload.txt").write_text("keep-extra", encoding="utf-8")
    os.utime(stage_extra, (old, old))

    # 5. Empty .stale-* skipped intact; empty strict .stage- / .clean- rmdir'd.
    empty_stale = namespace_dir / f".slot-0.stale-{'9' * 24}"
    empty_stale.mkdir()
    os.utime(empty_stale, (old, old))

    empty_stage = namespace_dir / f".slot-0.stage-{'e' * 24}"
    empty_stage.mkdir()
    os.utime(empty_stage, (old, old))

    empty_cleanup = namespace_dir / f".slot-0.clean-{'f' * 24}"
    empty_cleanup.mkdir()
    os.utime(empty_cleanup, (old, old))

    gate = HostAdmissionGate(root_dir=slots_root, limit=1, poll_interval_s=0.01)
    lease = asyncio.run(gate.acquire(label="c1", pool_id="pc1"))
    try:
        assert (stage_report / "lease.json").read_text(encoding="utf-8") == '{"note": "unrelated"}'
        assert (stage_report / "payload.txt").read_text(encoding="utf-8") == "precious"
        assert (rel_orders / "lease.json").is_file()
        assert (stage_mismatch / "lease.json").is_file()
        assert (stage_extra / "lease.json").is_file()
        assert (stage_extra / "payload.txt").read_text(encoding="utf-8") == "keep-extra"
        assert empty_stale.is_dir()
        assert not empty_stage.exists()
        assert not empty_cleanup.exists()
    finally:
        gate.release(lease)


def test_c2_slot_pruning_detaches_stage_before_unlink_and_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2: Interrupting slot pruning between unlink and rmdir never publishes an empty slot dir."""
    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    real_prepare = HostAdmissionGate._prepare_slot_stage
    real_rmdir = os.rmdir
    first_stage: list[Path] = []

    def prepare_then_interrupted_prune(
        self: HostAdmissionGate,
        slot_id: int,
        slot_dir: Path,
        *,
        label: str,
        pool_id: str,
        metadata: dict[str, object],
        ident: ProcessIdentity,
    ) -> tuple[str, Path, os.stat_result]:
        tok, stage, st = real_prepare(
            self,
            slot_id,
            slot_dir,
            label=label,
            pool_id=pool_id,
            metadata=metadata,
            ident=ident,
        )
        if not first_stage:
            first_stage.append(stage)
            old = time.time() - 10_000
            os.utime(stage, (old, old))
            interrupted = False

            def fail_cleanup_rmdir(p: os.PathLike[str] | str, *, dir_fd: int | None = None) -> None:
                nonlocal interrupted
                if ".clean-" in Path(p).name and not interrupted:
                    interrupted = True
                    raise OSError(errno.EIO, "simulated crash between unlink and rmdir")
                real_rmdir(p, dir_fd=dir_fd)

            monkeypatch.setattr("os.rmdir", fail_cleanup_rmdir)
            ha._prune_expired_slot_sidecars(
                self.namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time()
            )
            monkeypatch.setattr("os.rmdir", real_rmdir)
            assert interrupted is True
            assert not stage.exists()
            cleanup_dirs = [p for p in self.namespace_dir.iterdir() if ".slot-0.clean-" in p.name]
            assert len(cleanup_dirs) == 1
            assert list(cleanup_dirs[0].iterdir()) == []
        return tok, stage, st

    monkeypatch.setattr(HostAdmissionGate, "_prepare_slot_stage", prepare_then_interrupted_prune)
    lease = asyncio.run(gate.acquire(label="c2", pool_id="pc2"))
    monkeypatch.setattr(HostAdmissionGate, "_prepare_slot_stage", real_prepare)
    try:
        assert len(first_stage) == 1
        assert lease.lease_file.is_file()
        assert json.loads(lease.lease_file.read_text(encoding="utf-8"))["token"] == lease.token
        # Second gate cannot acquire (slot-0 is populated, never empty).
        second_gate = HostAdmissionGate(
            root_dir=slots_root, limit=1, poll_interval_s=0.005, acquire_timeout_s=0.02
        )
        with pytest.raises(TimeoutError):
            asyncio.run(second_gate.acquire(label="second", pool_id="p2"))
    finally:
        gate.release(lease)


def test_c3_slot_reclaim_guard_protects_paused_reclaimer_from_shorter_retention_pruner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C3: Live .slot-0.guard-* guard protects aged .stale-* from shorter-timeout pruner."""
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    slot_dir = namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)
    dead_tok = "c3" * 12
    dead_payload = _dead_slot_payload(token=dead_tok, slot_name="slot-0")
    dead_payload["child_pid"] = 999999998
    (slot_dir / "lease.json").write_text(json.dumps(dead_payload), encoding="utf-8")
    old_slot = time.time() - (UNRECORDED_LEASE_GRACE_S + 30)
    os.utime(slot_dir, (old_slot, old_slot))
    tombstone = namespace_dir / f".slot-0.stale-{dead_tok}"

    real_rename = os.rename
    a_paused = threading.Event()
    resume_a = threading.Event()
    a_rename_done = threading.Event()
    paused_once = False
    a_tid: list[int] = []
    a_result: list[ha.HostAdmissionLease | Exception] = []

    def hooked_rename(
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
            and Path(src) == slot_dir
            and Path(dst) == tombstone
            and not paused_once
        ):
            paused_once = True
            a_paused.set()
            assert resume_a.wait(timeout=5.0)
            try:
                real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            finally:
                a_rename_done.set()
            return
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr("os.rename", hooked_rename)
    gate_a = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=600.0
    )

    def launcher_a() -> None:
        a_tid.append(threading.get_ident())
        try:
            a_result.append(asyncio.run(gate_a.acquire(label="a", pool_id="pa")))
        except Exception as exc:  # noqa: BLE001 -- capture thread outcome
            a_result.append(exc)

    ta = threading.Thread(target=launcher_a)
    ta.start()
    assert a_paused.wait(timeout=5.0)

    guards = [p for p in namespace_dir.iterdir() if p.name.startswith(".slot-0.guard-")]
    assert len(guards) == 1

    # B reclaims dead slot, acquires, and releases cleanly (zero .stale-<B> tombstone).
    gate_b = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=5.0
    )
    lease_b = asyncio.run(gate_b.acquire(label="b", pool_id="pb"))
    b_tok = lease_b.token
    gate_b.release(lease_b)
    assert not (namespace_dir / f".slot-0.stale-{b_tok}").exists()
    assert tombstone.is_dir()

    # Age dead_tok's tombstone by 400s (> C's short retention threshold).
    aged = time.time() - 400.0
    os.utime(tombstone, (aged, aged))

    # C acquires with tiny timeout (retention ~300s) and runs _prune_expired_slot_sidecars.
    gate_c = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    lease_c = asyncio.run(gate_c.acquire(label="c", pool_id="pc"))
    try:
        assert tombstone.is_dir(), "C pruned tombstone despite A's active reclaim guard"
        resume_a.set()
        assert a_rename_done.wait(timeout=5.0)
        time.sleep(0.05)

        # C MUST still own slot-0; A MUST NOT have acquired it.
        assert a_result == []
        assert slot_dir.is_dir()
        assert json.loads(lease_c.lease_file.read_text(encoding="utf-8"))["token"] == lease_c.token
        gate_c.release(lease_c)
    finally:
        resume_a.set()

    ta.join(timeout=5.0)
    monkeypatch.setattr("os.rename", real_rename)
    assert len(a_result) == 1
    assert isinstance(a_result[0], ha.HostAdmissionLease)
    gate_a.release(a_result[0])
    assert not [p for p in namespace_dir.iterdir() if p.name.startswith(".slot-0.guard-")]

    # Dead guard is cleaned up; malformed guard fails closed and keeps tombstone intact.
    ident = current_process_identity()
    dead_guard = namespace_dir / f".slot-0.guard-{'1' * 24}"
    dead_guard.write_text(
        json.dumps(
            {
                "version": 2,
                "kind": "reclaim_guard",
                "slot_name": "slot-0",
                "target_token": dead_tok,
                "host": ident.host,
                "boot_id": ident.boot_id,
                "pidns": ident.pidns,
                "pid": 2147483647,
                "create_time": 1.0,
            }
        ),
        encoding="utf-8",
    )
    bad_guard = namespace_dir / f".slot-0.guard-{'2' * 24}"
    bad_guard.write_text("not-json", encoding="utf-8")

    ha._prune_expired_slot_sidecars(namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time())
    assert not dead_guard.exists()
    assert bad_guard.is_file()
    assert tombstone.is_dir()

    bad_guard.unlink()
    ha._prune_expired_slot_sidecars(namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time())
    assert not tombstone.exists()


def test_c5_interrupt_immediately_after_slot_rename_releases_own_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C5: KeyboardInterrupt immediately after os.rename(stage, slot) releases our slot cleanly."""
    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    slot_dir = gate.namespace_dir / "slot-0"
    real_rename = os.rename
    interrupted = False

    def rename_then_interrupt(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal interrupted
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(dst) == slot_dir and not interrupted:
            interrupted = True
            raise KeyboardInterrupt("simulated interrupt right after slot rename")

    monkeypatch.setattr("os.rename", rename_then_interrupt)
    with pytest.raises(KeyboardInterrupt, match="right after slot rename"):
        asyncio.run(gate.acquire(label="c5", pool_id="pc5"))
    monkeypatch.setattr("os.rename", real_rename)

    assert interrupted is True
    assert not slot_dir.exists()
    assert list(gate.namespace_dir.iterdir()) == []

    # Immediate retry succeeds.
    lease = asyncio.run(gate.acquire(label="retry", pool_id="pretry"))
    gate.release(lease)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX FIFO test")
def test_c6_fifo_lease_file_does_not_block_inspection_or_acquire(tmp_path: Path) -> None:
    """C6: A FIFO at slot-0/lease.json never hangs _inspect_slot_dir or acquire and stays intact."""
    slots_root = tmp_path / "slots"
    slot_dir = slots_root / "local-agents" / "slot-0"
    slot_dir.mkdir(parents=True)
    fifo_path = slot_dir / "lease.json"
    os.mkfifo(fifo_path)

    script = (
        "import asyncio, sys\n"
        "from pathlib import Path\n"
        "from metaproc.runpool.host_admission import HostAdmissionGate\n"
        "gate = HostAdmissionGate(\n"
        "    root_dir=Path(sys.argv[1]), limit=1, poll_interval_s=0.005, acquire_timeout_s=0.02\n"
        ")\n"
        "try:\n"
        "    asyncio.run(gate.acquire(label='fifo', pool_id='pfifo'))\n"
        "except TimeoutError:\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(slots_root)],
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    assert stat.S_ISFIFO(os.lstat(fifo_path).st_mode)


def test_c7_host_admission_anchors_relative_root_dir_across_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C7: Relative root_dir is anchored at HostAdmissionGate construction without resolving symlinks."""
    child = tmp_path / "elsewhere"
    child.mkdir()
    monkeypatch.chdir(tmp_path)

    gate = HostAdmissionGate(
        root_dir=Path("rel-slots"), limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    assert gate.root_dir.is_absolute()
    assert gate.root_dir == tmp_path / "rel-slots"

    lease = asyncio.run(gate.acquire(label="rel", pool_id="prel"))
    assert lease.slot_dir == tmp_path / "rel-slots" / "local-agents" / "slot-0"
    os.chdir(child)
    gate.record_child(lease, child_pid=os.getpid(), external_id="c1", backend="local")
    payload = json.loads(lease.lease_file.read_text(encoding="utf-8"))
    assert payload["child_pid"] == os.getpid()
    gate.release(lease)
    assert not lease.slot_dir.exists()


def test_c3_audit_slot_pruner_publishes_guard_and_rescans_before_stale_detach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slot pruner publishes its own .guard-* and re-scans before detaching .stale-*."""
    namespace_dir = tmp_path / "slots" / "local-agents"
    namespace_dir.mkdir(parents=True)
    stale_tok = "a1" * 12
    tombstone = namespace_dir / f".slot-0.stale-{stale_tok}"
    tombstone.mkdir()
    (tombstone / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token=stale_tok, slot_name="slot-0")), encoding="utf-8"
    )
    old = time.time() - (SLOT_QUARANTINE_RETENTION_S + 120)
    os.utime(tombstone, (old, old))

    real_publish = ha._publish_slot_reclaim_guard
    concurrent_guards: list[Path] = []

    def inject_concurrent_slot_guard(
        slot_dir: Path, target_token: str, *, deadline: float | None = None
    ) -> Path:
        prune_guard = real_publish(slot_dir, target_token, deadline=deadline)
        if not concurrent_guards:
            concurrent_guards.append(real_publish(slot_dir, target_token, deadline=deadline))
        return prune_guard

    monkeypatch.setattr(ha, "_publish_slot_reclaim_guard", inject_concurrent_slot_guard)
    ha._prune_expired_slot_sidecars(namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time())
    monkeypatch.setattr(ha, "_publish_slot_reclaim_guard", real_publish)
    assert len(concurrent_guards) == 1
    assert tombstone.is_dir(), "slot pruner deleted .stale-* despite concurrent guard in re-scan"
    remaining = [p for p in namespace_dir.iterdir() if p.name.startswith(".slot-0.guard-")]
    assert remaining == concurrent_guards
    concurrent_guards[0].unlink()
    ha._prune_expired_slot_sidecars(namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time())
    assert not tombstone.exists()
    assert not [p for p in namespace_dir.iterdir() if p.name.startswith(".slot-0.guard-")]


def test_d1_slot_delayed_owner_release_vs_concurrent_subprocess_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D1: Unified guarded slot release preserves successor across concurrent subprocess release."""
    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    l1 = asyncio.run(gate.acquire(label="first", pool_id="p1"))
    assert l1.dev is not None and l1.ino is not None
    tombstone = l1.slot_dir.parent / f".slot-0.stale-{l1.token}"

    real_rename = os.rename
    owner_paused = threading.Event()
    resume_owner = threading.Event()
    owner_tid: list[int] = []
    paused_once = False

    def pause_owner_rename(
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
            and Path(src) == l1.slot_dir
            and Path(dst) == tombstone
            and not paused_once
        ):
            paused_once = True
            owner_paused.set()
            assert resume_owner.wait(timeout=10.0)
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr("os.rename", pause_owner_rename)

    def run_owner_release() -> None:
        owner_tid.append(threading.get_ident())
        gate.release(l1)

    t_owner = threading.Thread(target=run_owner_release)
    t_owner.start()
    assert owner_paused.wait(timeout=5.0)
    assert [p for p in gate.namespace_dir.iterdir() if p.name.startswith(".slot-0.guard-")]

    # Real subprocess releases the exact same (slot_dir, token, dev, ino) lease.
    sub_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from metaproc.runpool.host_admission import HostAdmissionGate, HostAdmissionLease\n"
        "root = Path(sys.argv[1])\n"
        "slot_dir = Path(sys.argv[2])\n"
        "gate = HostAdmissionGate(root_dir=root, limit=1)\n"
        "lease = HostAdmissionLease(\n"
        "    namespace='local-agents', slot_id=0, slot_dir=slot_dir,\n"
        "    token=sys.argv[3], label='first', limit=1, acquired_at=0.0,\n"
        "    dev=int(sys.argv[4]), ino=int(sys.argv[5]),\n"
        ")\n"
        "gate.release(lease)\n"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            sub_script,
            str(slots_root),
            str(l1.slot_dir),
            l1.token,
            str(l1.dev),
            str(l1.ino),
        ],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    assert tombstone.is_dir(), "subprocess deleted tombstone despite owner's live .guard-*"

    l2 = asyncio.run(gate.acquire(label="second", pool_id="p2"))
    try:
        resume_owner.set()
        t_owner.join(timeout=5.0)
        monkeypatch.setattr("os.rename", real_rename)

        assert l2.slot_dir.is_dir()
        assert json.loads(l2.lease_file.read_text(encoding="utf-8"))["token"] == l2.token
        gate.release(l2)
    finally:
        resume_owner.set()
        t_owner.join(timeout=5.0)
        monkeypatch.setattr("os.rename", real_rename)
    assert not [p for p in gate.namespace_dir.iterdir() if p.name.startswith(".slot-0.guard-")]


def test_d2_d3_d5_d6_e1_e2_slot_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify D2 mixed-case guard, D3 ESTALE guard, D5 EIO rename, D6 slot_name, E1/E2 errors."""
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    namespace_dir.mkdir(parents=True)
    old = time.time() - 10_000

    # D2: Mixed-case .SLOT-0.guard-<24hex> matches by target_token and blocks pruning .slot-0.stale-*.
    d2_tok = "d2" * 12
    d2_tomb = namespace_dir / f".slot-0.stale-{d2_tok}"
    d2_tomb.mkdir()
    (d2_tomb / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token=d2_tok, slot_name="slot-0")), encoding="utf-8"
    )
    os.utime(d2_tomb, (old, old))
    upper_guard = ha._publish_slot_reclaim_guard(namespace_dir / "SLOT-0", d2_tok)
    assert upper_guard.name.startswith(".SLOT-0.guard-")
    try:
        ha._prune_expired_slot_sidecars(
            namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time()
        )
        assert d2_tomb.is_dir(), "slot pruner missed mixed-case .SLOT-0.guard-*"
    finally:
        upper_guard.unlink()

    # D3: ESTALE on open and read of a live guard fails closed (block_all=True) and preserves tombstone.
    if sys.platform != "win32":
        live_guard = ha._publish_slot_reclaim_guard(namespace_dir / "slot-0", "00" * 12)
        real_open = os.open
        real_read = os.read
        try:
            for phase in ("open", "read"):
                fds: set[int] = set()

                def estale_open(
                    path: os.PathLike[str] | str,
                    flags: int,
                    mode_bits: int = 0o777,
                    *,
                    dir_fd: int | None = None,
                    _phase: str = phase,
                    _fds: set[int] = fds,
                    _gname: str = live_guard.name,
                ) -> int:
                    if Path(path).name == _gname:
                        if _phase == "open":
                            raise OSError(errno.ESTALE, "simulated ESTALE on slot guard open")
                        fd = real_open(path, flags, mode_bits, dir_fd=dir_fd)
                        _fds.add(fd)
                        return fd
                    return real_open(path, flags, mode_bits, dir_fd=dir_fd)

                def estale_read(
                    fd: int,
                    n: int,
                    _phase: str = phase,
                    _fds: set[int] = fds,
                ) -> bytes:
                    if _phase == "read" and fd in _fds:
                        raise OSError(errno.ESTALE, "simulated ESTALE on slot guard read")
                    return real_read(fd, n)

                monkeypatch.setattr("os.open", estale_open)
                monkeypatch.setattr("os.read", estale_read)
                ha._prune_expired_slot_sidecars(
                    namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time()
                )
                monkeypatch.setattr("os.open", real_open)
                monkeypatch.setattr("os.read", real_read)
                assert d2_tomb.is_dir(), f"slot pruner deleted tombstone on guard {phase} ESTALE"
        finally:
            live_guard.unlink()

    # D6: Aged .slot-0.stale-report/ and 24-hex .stale-/.clean-/.stage- missing slot_name survive.
    stale_report = namespace_dir / ".slot-0.stale-report"
    stale_report.mkdir()
    (stale_report / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token="report")), encoding="utf-8"
    )
    missing_name_stale = namespace_dir / f".slot-0.stale-{'7' * 24}"
    missing_name_stale.mkdir()
    (missing_name_stale / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token="7" * 24)), encoding="utf-8"
    )
    for p in (stale_report, missing_name_stale):
        os.utime(p, (old, old))

    ha._prune_expired_slot_sidecars(namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time())
    assert not d2_tomb.exists()
    assert (stale_report / "lease.json").is_file()
    assert (missing_name_stale / "lease.json").is_file()

    # D5: Post-rename EIO releases own committed slot; pre-rename EIO preserves different holder.
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    slot_dir = namespace_dir / "slot-0"
    real_rename = os.rename
    post_eio_done = False

    def post_rename_eio(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal post_eio_done
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(dst) == slot_dir and not post_eio_done:
            post_eio_done = True
            raise OSError(errno.EIO, "simulated post-rename slot EIO")

    monkeypatch.setattr("os.rename", post_rename_eio)
    with pytest.raises(OSError, match="post-rename slot EIO"):
        asyncio.run(gate.acquire(label="d5", pool_id="pd5"))
    monkeypatch.setattr("os.rename", real_rename)
    assert post_eio_done is True
    assert not slot_dir.exists()

    # Pre-rename EIO while another holder concurrently claims slot-0 preserves that holder.
    other_holder: list[ha.HostAdmissionLease] = []

    def pre_rename_eio_against_other(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        if Path(dst) == slot_dir and not other_holder:
            monkeypatch.setattr("os.rename", real_rename)
            acquired = gate._try_acquire_slot(0, label="other", pool_id="pother", metadata={})
            assert acquired is not None
            other_holder.append(acquired)
            raise OSError(errno.EIO, "simulated pre-rename slot EIO")
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr("os.rename", pre_rename_eio_against_other)
    with pytest.raises(OSError, match="pre-rename slot EIO"):
        asyncio.run(gate.acquire(label="contender", pool_id="pcont"))
    monkeypatch.setattr("os.rename", real_rename)
    assert len(other_holder) == 1
    assert json.loads(other_holder[0].lease_file.read_text(encoding="utf-8"))["token"] == (
        other_holder[0].token
    )
    gate.release(other_holder[0])

    # E1 & E2: ESTALE in _refresh_verified_slot_dir_mtime returns "failed" (never "absent");
    #          EIO from os.lstat in dir_handle_matches_live_path propagates under raise_on_error=True.
    if sys.platform != "win32":
        lease_e = asyncio.run(gate.acquire(label="e1e2", pool_id="pe"))
        e_st = os.lstat(lease_e.slot_dir)
        real_open = os.open
        real_lstat = os.lstat

        def estale_slot_open(
            path: os.PathLike[str] | str,
            flags: int,
            mode_bits: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            if dir_fd is None and Path(path) == lease_e.slot_dir:
                raise OSError(errno.ESTALE, "simulated ESTALE refreshing slot")
            return real_open(path, flags, mode_bits, dir_fd=dir_fd)

        monkeypatch.setattr("os.open", estale_slot_open)
        assert (
            ha._refresh_verified_slot_dir_mtime(
                lease_e.slot_dir,
                expected_dev=e_st.st_dev,
                expected_ino=e_st.st_ino,
                expected_token=lease_e.token,
                raise_on_error=False,
            )
            == "failed"
        )
        with pytest.raises(OSError) as estale_err:
            ha._refresh_verified_slot_dir_mtime(
                lease_e.slot_dir,
                expected_dev=e_st.st_dev,
                expected_ino=e_st.st_ino,
                expected_token=lease_e.token,
                raise_on_error=True,
            )
        monkeypatch.setattr("os.open", real_open)
        assert estale_err.value.errno == errno.ESTALE

        def eio_slot_lstat(
            path: os.PathLike[str] | str, *, dir_fd: int | None = None
        ) -> os.stat_result:
            if dir_fd is None and Path(path) == lease_e.slot_dir:
                raise OSError(errno.EIO, "simulated lstat EIO on slot")
            return real_lstat(path, dir_fd=dir_fd)

        monkeypatch.setattr("os.lstat", eio_slot_lstat)
        with pytest.raises(OSError, match="simulated lstat EIO on slot"):
            ha._inspect_slot_dir(lease_e.slot_dir, raise_on_error=True)
        with pytest.raises(OSError, match="simulated lstat EIO on slot"):
            ha._refresh_verified_slot_dir_mtime(
                lease_e.slot_dir,
                expected_dev=e_st.st_dev,
                expected_ino=e_st.st_ino,
                expected_token=lease_e.token,
                raise_on_error=True,
            )
        # gate.release logs the I/O error and leaves the slot intact so retry succeeds.
        gate.release(lease_e)
        monkeypatch.setattr("os.lstat", real_lstat)
        assert lease_e.lease_file.is_file()
        gate.release(lease_e)
        assert not lease_e.slot_dir.exists()


# --- Clock-independent identity, earlier boots, and fail-closed visibility ---

_EARLIER_BOOT = "11111111-2222-4333-8444-555555555555"


def _uuid_boot_id_required() -> None:
    boot_id = local_boot_id()
    if boot_id is None or boot_id.startswith("boot:"):
        pytest.skip("needs a boot-session UUID (Linux or macOS)")
    if platform.node().lower().startswith("localhost"):
        pytest.skip("a generic host name never proves an earlier boot")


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


def test_slot_left_by_an_earlier_boot_of_this_machine_is_reclaimed(tmp_path: Path) -> None:
    """After a reboot, slots held when the host went down are reclaimed, as on main."""
    _uuid_boot_id_required()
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
    assert snapshot.unreadable_detail
    assert slot_dir.is_dir()
