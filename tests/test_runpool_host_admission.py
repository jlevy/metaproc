"""Tests for disk-backed RunPool host admission."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import platform
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from strif import LOCK_INSTANCE_ID_ENV

from metaproc.io import process_liveness as pl_rules
from metaproc.io._lock_fs import (
    is_symlink_or_reparse_point,
    open_dir_nofollow,
    probe_fs_now,
    remove_flat_lock_dir,
)
from metaproc.io.process_liveness import (
    ProcessIdentity,
    current_process_identity,
    local_boot_id,
    local_machine_id,
    parse_float,
    process_create_time,
)
from metaproc.runpool import host_admission as ha
from metaproc.runpool.host_admission import (
    BAD_LEASE_RECORD_GRACE_S,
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

    def hooked_read_fd(dir_fd: int, *, strict: bool = False) -> ha._LeaseReadResult:
        nonlocal paused
        if not paused:
            paused = True
            l2_in_scan.set()
            assert l3_active.wait(timeout=5.0)
        return real_read_fd(dir_fd, strict=strict)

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
    """Polling live slots creates zero stage dirs and uncontended acquire skips .fs-clock."""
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
    """Orphaned .lease.json.tmp.* is cleaned on release and prune; non-sidecar .slot-* is kept."""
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


def _gate_with_one_slot(tmp_path: Path) -> HostAdmissionGate:
    return HostAdmissionGate(
        root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )


def test_windows_release_retry_reinspects_and_keeps_a_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _gate_with_one_slot(tmp_path)
    real_rename = os.rename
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
    assert gate.release(l1) is True
    monkeypatch.undo()
    assert len(l2_box) == 1
    assert json.loads(l2_box[0].lease_file.read_text(encoding="utf-8"))["token"] == l2_box[0].token
    assert gate.release(l2_box[0]) is True


def test_windows_quarantine_retry_reinspects_and_keeps_a_live_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _gate_with_one_slot(tmp_path)
    real_rename = os.rename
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
    monkeypatch.undo()
    assert len(l2_q) == 1
    assert json.loads(l2_q[0].lease_file.read_text(encoding="utf-8"))["token"] == l2_q[0].token
    assert gate.release(l2_q[0]) is True


def test_late_release_after_quarantine_cannot_evict_a_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Release and quarantine share ``.slot-0.stale-<token>``, so the later one loses."""
    gate = _gate_with_one_slot(tmp_path)
    l1_late = asyncio.run(gate.acquire(label="late1", pool_id="pl1"))
    real_inspect = ha._inspect_slot_dir
    l2_late: list[ha.HostAdmissionLease] = []
    intercepted = False

    def quarantine_after_slot_inspect(path: Path, **kwargs: Any) -> ha._SlotInspection:
        nonlocal intercepted
        insp = real_inspect(path, **kwargs)
        if path == l1_late.slot_dir and not intercepted:
            intercepted = True
            assert ha._quarantine_slot_dir(path, insp) is True
            l2_late.append(asyncio.run(gate.acquire(label="late2", pool_id="pl2")))
        return insp

    monkeypatch.setattr(ha, "_inspect_slot_dir", quarantine_after_slot_inspect)
    gate.release(l1_late)
    monkeypatch.undo()
    assert len(l2_late) == 1
    assert l2_late[0].slot_dir.is_dir()
    assert (l1_late.slot_dir.parent / f".slot-0.stale-{l1_late.token}").is_dir()
    assert (
        json.loads(l2_late[0].lease_file.read_text(encoding="utf-8"))["token"] == l2_late[0].token
    )
    assert gate.release(l2_late[0]) is True


def test_concurrent_in_process_releases_never_delete_a_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _gate_with_one_slot(tmp_path)
    real_rename = os.rename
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
    monkeypatch.undo()
    assert len(l2_conc) == 1
    assert l2_conc[0].slot_dir.is_dir()
    assert (
        json.loads(l2_conc[0].lease_file.read_text(encoding="utf-8"))["token"] == l2_conc[0].token
    )
    assert gate.release(l2_conc[0]) is True


def test_interrupt_during_post_commit_pruning_releases_the_committed_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _gate_with_one_slot(tmp_path)

    def interrupt_slot_prune(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt("simulated interrupt during slot prune")

    monkeypatch.setattr(ha, "_prune_expired_slot_sidecars", interrupt_slot_prune)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(gate.acquire(label="post-boom", pool_id="ppb"))
    assert not (gate.namespace_dir / "slot-0").exists()


def test_read_error_on_a_detached_slot_handle_reports_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _gate_with_one_slot(tmp_path)
    l_err = asyncio.run(gate.acquire(label="err", pool_id="perr"))
    real_read_lease = ha._read_lease_from_fd

    def detach_and_err(
        _dir_fd: int, *, strict: bool = False
    ) -> tuple[str, dict[str, object] | None, str]:
        monkeypatch.setattr(ha, "_read_lease_from_fd", real_read_lease)
        gate.release(l_err)
        return "error", None, "simulated EIO on detached slot fd"

    monkeypatch.setattr(ha, "_read_lease_from_fd", detach_and_err)
    assert ha._inspect_slot_dir(l_err.slot_dir).kind == "absent"


def test_quarantine_refreshes_mtime_before_rename_so_a_pruner_keeps_the_tombstone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    slot_dir = namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)
    (slot_dir / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token="aged-dead-slot")), encoding="utf-8"
    )
    old = time.time() - 10_000
    os.utime(slot_dir, (old, old))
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
    monkeypatch.undo()
    try:
        assert checked_mid_rename is True
        assert tombstone.is_dir()
    finally:
        gate.release(lease)


def test_huge_json_numbers_fail_closed_without_raising() -> None:
    assert parse_float(10**400) is None
    assert ha._parse_json_mapping(b'{"token":"x","owner_pid":' + (b"9" * 5000) + b"}") is None
    huge_payload: dict[str, object] = {
        "owner_host": platform.node(),
        "owner_machine_id": current_process_identity().machine_id,
        "owner_boot_id": current_process_identity().boot_id,
        "owner_pidns": current_process_identity().pidns,
        "owner_timens": current_process_identity().timens,
        "owner_pid": os.getpid(),
        "owner_create_time": 10**400,
    }
    assert (
        ha._slot_process_liveness(
            huge_payload, pid_key="owner_pid", create_time_key="owner_create_time"
        )
        is True
    )


class _JunctionStat:
    def __init__(self, base: os.stat_result) -> None:
        self.st_mode = base.st_mode
        self.st_dev = base.st_dev
        self.st_ino = base.st_ino
        self.st_size = base.st_size
        self.st_mtime = base.st_mtime
        self.st_reparse_tag = 0xA0000003
        self.st_file_attributes = 0x410


def _use_windows_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ha, "_PINNED_DIR_HANDLES", False)
    monkeypatch.setattr("metaproc.io._lock_fs.PINNED_DIR_HANDLES", False)


def test_windows_reparse_point_slot_is_refused_by_inspect_and_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    junc_dir = tmp_path / "slots" / "local-agents" / "slot-junc"
    junc_dir.mkdir(parents=True)
    (junc_dir / "lease.json").write_text('{"token":"keep"}', encoding="utf-8")
    real_lstat = os.lstat
    junc_st: Any = _JunctionStat(real_lstat(junc_dir))
    assert is_symlink_or_reparse_point(junc_st) is True

    _use_windows_fallback(monkeypatch)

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


def test_windows_inspect_reports_absent_after_a_concurrent_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = HostAdmissionGate(
        root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    _use_windows_fallback(monkeypatch)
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


def test_windows_inspect_enforces_the_byte_cap_when_lstat_size_is_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    big_slot = tmp_path / "slots" / "local-agents" / "slot-big"
    big_slot.mkdir(parents=True)
    big_lease = big_slot / "lease.json"
    big_lease.write_bytes(
        b'{"token":"big","pad":"' + (b"x" * (ha._MAX_LEASE_FILE_BYTES + 128)) + b'"}'
    )
    _use_windows_fallback(monkeypatch)
    real_lstat = os.lstat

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


def test_slot_pruning_preserves_unrelated_dirs_and_mismatched_sidecars(tmp_path: Path) -> None:
    """Slot pruning skips unrelated dirs, extra files, empty .stale-*, and token mismatches."""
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


def test_slot_pruning_detaches_stage_before_unlink_and_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interrupting slot pruning between unlink and rmdir never publishes an empty slot dir."""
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


def test_slot_reclaim_guard_protects_paused_reclaimer_from_shorter_retention_pruner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live .slot-0.guard-* guard protects aged .stale-* from shorter-timeout pruner."""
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
                "machine_id": ident.machine_id,
                "boot_id": ident.boot_id,
                "pidns": ident.pidns,
                "timens": ident.timens,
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


def test_interrupt_immediately_after_slot_rename_releases_own_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KeyboardInterrupt immediately after os.rename(stage, slot) releases our slot cleanly."""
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
def test_fifo_lease_file_does_not_block_inspection_or_acquire(tmp_path: Path) -> None:
    """A FIFO at slot-0/lease.json never hangs _inspect_slot_dir or acquire and stays intact."""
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


def test_host_admission_anchors_relative_root_dir_across_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Relative root_dir is anchored at HostAdmissionGate construction without resolving symlinks."""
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


def test_slot_pruner_publishes_guard_and_rescans_before_stale_detach(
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


def test_delayed_owner_release_vs_concurrent_subprocess_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unified guarded slot release preserves successor across concurrent subprocess release."""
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


_OLD_S = 10_000


def _aged_valid_tombstone(namespace_dir: Path, token: str) -> Path:
    tombstone = namespace_dir / f".slot-0.stale-{token}"
    tombstone.mkdir(parents=True)
    (tombstone / "lease.json").write_text(
        json.dumps(_dead_slot_payload(token=token, slot_name="slot-0")), encoding="utf-8"
    )
    _age_path(tombstone, _OLD_S)
    return tombstone


def test_mixed_case_guard_blocks_pruning_of_its_tombstone(tmp_path: Path) -> None:
    namespace_dir = tmp_path / "slots" / "local-agents"
    token = "d2" * 12
    tombstone = _aged_valid_tombstone(namespace_dir, token)
    upper_guard = ha._publish_slot_reclaim_guard(namespace_dir / "SLOT-0", token)
    assert upper_guard.name.startswith(".SLOT-0.guard-")
    try:
        ha._prune_expired_slot_sidecars(
            namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time()
        )
        assert tombstone.is_dir(), "slot pruner missed mixed-case .SLOT-0.guard-*"
    finally:
        upper_guard.unlink()
    ha._prune_expired_slot_sidecars(namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time())
    assert not tombstone.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="ESTALE is a POSIX errno")
@pytest.mark.parametrize("phase", ["open", "read"])
def test_estale_on_a_guard_fails_closed_and_keeps_tombstones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    namespace_dir = tmp_path / "slots" / "local-agents"
    tombstone = _aged_valid_tombstone(namespace_dir, "d3" * 12)
    live_guard = ha._publish_slot_reclaim_guard(namespace_dir / "slot-0", "00" * 12)
    real_open = os.open
    real_read = os.read
    fds: set[int] = set()

    def estale_open(
        path: os.PathLike[str] | str,
        flags: int,
        mode_bits: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if Path(path).name == live_guard.name:
            if phase == "open":
                raise OSError(errno.ESTALE, "simulated ESTALE on slot guard open")
            fd = real_open(path, flags, mode_bits, dir_fd=dir_fd)
            fds.add(fd)
            return fd
        return real_open(path, flags, mode_bits, dir_fd=dir_fd)

    def estale_read(fd: int, n: int) -> bytes:
        if phase == "read" and fd in fds:
            raise OSError(errno.ESTALE, "simulated ESTALE on slot guard read")
        return real_read(fd, n)

    monkeypatch.setattr("os.open", estale_open)
    monkeypatch.setattr("os.read", estale_read)
    try:
        ha._prune_expired_slot_sidecars(
            namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time()
        )
    finally:
        monkeypatch.undo()
        live_guard.unlink()
    assert tombstone.is_dir(), f"slot pruner deleted tombstone on guard {phase} ESTALE"


def test_pruning_keeps_sidecars_that_do_not_verify(tmp_path: Path) -> None:
    """A non-hex suffix, or a lease without ``slot_name``, is not this module's tombstone."""
    namespace_dir = tmp_path / "slots" / "local-agents"
    verified = _aged_valid_tombstone(namespace_dir, "d6" * 12)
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
        _age_path(p, _OLD_S)

    ha._prune_expired_slot_sidecars(namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time())
    assert not verified.exists()
    assert (stale_report / "lease.json").is_file()
    assert (missing_name_stale / "lease.json").is_file()


def test_error_after_a_committed_rename_releases_the_own_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _gate_with_one_slot(tmp_path)
    slot_dir = gate.namespace_dir / "slot-0"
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
        asyncio.run(gate.acquire(label="eio", pool_id="peio"))
    monkeypatch.undo()
    assert post_eio_done is True
    assert not slot_dir.exists()


def test_error_before_rename_keeps_another_holders_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _gate_with_one_slot(tmp_path)
    slot_dir = gate.namespace_dir / "slot-0"
    real_rename = os.rename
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
    monkeypatch.undo()
    assert len(other_holder) == 1
    assert json.loads(other_holder[0].lease_file.read_text(encoding="utf-8"))["token"] == (
        other_holder[0].token
    )
    assert gate.release(other_holder[0]) is True


@pytest.mark.skipif(sys.platform == "win32", reason="ESTALE is a POSIX errno")
def test_estale_while_refreshing_a_slot_is_a_failure_not_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _gate_with_one_slot(tmp_path)
    lease = asyncio.run(gate.acquire(label="estale", pool_id="pe"))
    st = os.lstat(lease.slot_dir)
    real_open = os.open

    def estale_slot_open(
        path: os.PathLike[str] | str,
        flags: int,
        mode_bits: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if dir_fd is None and Path(path) == lease.slot_dir:
            raise OSError(errno.ESTALE, "simulated ESTALE refreshing slot")
        return real_open(path, flags, mode_bits, dir_fd=dir_fd)

    def refresh(*, raise_on_error: bool) -> str:
        return ha._refresh_verified_slot_dir_mtime(
            lease.slot_dir,
            expected_dev=st.st_dev,
            expected_ino=st.st_ino,
            expected_token=lease.token,
            raise_on_error=raise_on_error,
        )

    monkeypatch.setattr("os.open", estale_slot_open)
    assert refresh(raise_on_error=False) == "failed"
    with pytest.raises(OSError) as estale_err:
        refresh(raise_on_error=True)
    monkeypatch.undo()
    assert estale_err.value.errno == errno.ESTALE
    assert gate.release(lease) is True


@pytest.mark.skipif(sys.platform == "win32", reason="pinned-handle identity check")
def test_lstat_error_in_the_identity_check_propagates_and_release_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = _gate_with_one_slot(tmp_path)
    lease = asyncio.run(gate.acquire(label="eio", pool_id="pe"))
    st = os.lstat(lease.slot_dir)
    real_lstat = os.lstat

    def eio_slot_lstat(
        path: os.PathLike[str] | str, *, dir_fd: int | None = None
    ) -> os.stat_result:
        if dir_fd is None and Path(path) == lease.slot_dir:
            raise OSError(errno.EIO, "simulated lstat EIO on slot")
        return real_lstat(path, dir_fd=dir_fd)

    monkeypatch.setattr("os.lstat", eio_slot_lstat)
    with pytest.raises(OSError, match="simulated lstat EIO on slot"):
        ha._inspect_slot_dir(lease.slot_dir, raise_on_error=True)
    with pytest.raises(OSError, match="simulated lstat EIO on slot"):
        ha._refresh_verified_slot_dir_mtime(
            lease.slot_dir,
            expected_dev=st.st_dev,
            expected_ino=st.st_ino,
            expected_token=lease.token,
            raise_on_error=True,
        )
    # release() logs the I/O error, reports it, and leaves the slot for a retry.
    assert gate.release(lease) is False
    monkeypatch.undo()
    assert lease.lease_file.is_file()
    assert gate.release(lease) is True
    assert not lease.slot_dir.exists()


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


def _start_ticks_required() -> int:
    ticks = current_process_identity().start_ticks
    if ticks is None:
        pytest.skip("needs Linux start ticks")
    return ticks


def test_live_slot_holder_seen_from_another_time_namespace_is_not_reclaimed(
    tmp_path: Path,
) -> None:
    """Review D1: start ticks are compared only within one time namespace.

    A reader whose boottime offset is larger sees the holder's start ticks shifted
    later, which would look like a reused PID. The slot records its owner's time
    namespace; a reader in another one judges the owner, and the child it spawned,
    unknown.
    """
    ticks = _start_ticks_required()
    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.1
    )
    lease = asyncio.run(gate.acquire(label="live", pool_id="p"))
    gate.record_child(lease, child_pid=os.getpid(), external_id=None, backend="local")
    payload = json.loads(lease.lease_file.read_text(encoding="utf-8"))
    assert payload["owner_timens"] == current_process_identity().timens
    # What a holder in a time namespace with a smaller boot-time offset records: a
    # strictly earlier start, kept non-negative because a CI runner may start the tests
    # minutes after it boots.
    payload.update(
        owner_timens="time:[1]",
        owner_start_ticks=ticks // 2,
        child_start_ticks=ticks // 2,
    )
    lease.lease_file.write_text(json.dumps(payload), encoding="utf-8")
    try:
        [snapshot] = list_host_admission_slots(root_dir=slots_root)
        assert snapshot.status == "unknown"
        with pytest.raises(TimeoutError):
            asyncio.run(gate.acquire(label="contender", pool_id="p2"))
        # Read in its own time namespace, the same record is a reused PID.
        payload["owner_timens"] = current_process_identity().timens
        lease.lease_file.write_text(json.dumps(payload), encoding="utf-8")
        [snapshot] = list_host_admission_slots(root_dir=slots_root)
        assert snapshot.status == "stale"
    finally:
        gate.release(lease)


_SLOT_HOLDER_SCRIPT = textwrap.dedent(
    """
    import asyncio, os, sys, time
    from pathlib import Path
    from metaproc.runpool.host_admission import HostAdmissionGate
    gate = HostAdmissionGate(root_dir=Path(sys.argv[1]), limit=1, acquire_timeout_s=5.0)
    lease = asyncio.run(gate.acquire(label="holder", pool_id="a"))
    gate.record_child(lease, child_pid=os.getpid(), external_id=None, backend="local")
    print("HELD", flush=True)
    time.sleep(60)
    """
)

_SLOT_READER_SCRIPT = textwrap.dedent(
    """
    import asyncio, sys
    from pathlib import Path
    from metaproc.runpool.host_admission import HostAdmissionGate, list_host_admission_slots
    root = Path(sys.argv[1])
    print(" ".join(s.status for s in list_host_admission_slots(root_dir=root)))
    gate = HostAdmissionGate(root_dir=root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.3)
    try:
        lease = asyncio.run(gate.acquire(label="reader", pool_id="b"))
        print("admitted")
        gate.release(lease)
    except TimeoutError:
        print("timeout")
    """
)


def test_reader_in_another_time_namespace_never_takes_a_live_slot(tmp_path: Path) -> None:
    """Review D1 as reported: a real time namespace with a larger boottime offset."""
    unshare = shutil.which("unshare")
    if unshare is None or not sys.platform.startswith("linux"):
        pytest.skip("needs unshare on Linux")
    prefix = [unshare, "--time", "--boottime", "100000", "--monotonic", "100000"]
    if os.geteuid() != 0:
        prefix = [unshare, "--user", "--map-root-user", *prefix[1:]]
    probe = subprocess.run([*prefix, "true"], capture_output=True, check=False, timeout=30)
    if probe.returncode != 0:
        pytest.skip("unshare cannot create a time namespace here")
    slots_root = tmp_path / "slots"
    holder = subprocess.Popen(
        [sys.executable, "-c", _SLOT_HOLDER_SCRIPT, str(slots_root)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "HELD"
        result = subprocess.run(
            [*prefix, sys.executable, "-c", _SLOT_READER_SCRIPT, str(slots_root)],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["unknown", "timeout"], result.stderr
    finally:
        holder.kill()
        holder.wait()


def _guard_namespace(tmp_path: Path) -> tuple[Path, Path]:
    namespace_dir = tmp_path / "slots" / "ns"
    namespace_dir.mkdir(parents=True)
    return namespace_dir, namespace_dir / "slot-0"


def test_live_guard_survives_a_boot_time_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review D5: a guard records start ticks, so a btime step keeps its writer alive."""
    import psutil._pslinux as pslinux  # noqa: PLC0415 -- Linux-only psutil backend

    _start_ticks_required()
    namespace_dir, slot_dir = _guard_namespace(tmp_path)
    guard_path = ha._publish_slot_reclaim_guard(slot_dir, "tok-live-guard")
    guard = json.loads(guard_path.read_text(encoding="utf-8"))
    ident = current_process_identity()
    assert (guard["machine_id"], guard["timens"], guard["start_ticks"]) == (
        ident.machine_id,
        ident.timens,
        ident.start_ticks,
    )
    real_btime = pslinux.boot_time()
    monkeypatch.setattr(pslinux, "boot_time", lambda: real_btime + 5.0)
    blocked, block_all = ha._scan_slot_reclaim_guards(namespace_dir)
    assert blocked == {"tok-live-guard"}
    assert block_all is False
    assert guard_path.is_file()


def test_guard_from_an_earlier_boot_is_removed(tmp_path: Path) -> None:
    """Review D5: a guard written in an earlier boot of this machine is proven dead."""
    _uuid_boot_id_required()
    _host_pid_namespace_required()
    namespace_dir, slot_dir = _guard_namespace(tmp_path)
    guard_path = ha._publish_slot_reclaim_guard(slot_dir, "tok-old-boot")
    guard = json.loads(guard_path.read_text(encoding="utf-8"))
    guard["boot_id"] = _EARLIER_BOOT
    guard_path.write_text(json.dumps(guard), encoding="utf-8")
    blocked, block_all = ha._scan_slot_reclaim_guards(namespace_dir)
    assert (blocked, block_all) == (set(), False)
    assert not guard_path.exists()


def test_guard_from_another_time_namespace_keeps_blocking(tmp_path: Path) -> None:
    """Review D1 for guards: a live writer in another time namespace is unknown."""
    ticks = _start_ticks_required()
    namespace_dir, slot_dir = _guard_namespace(tmp_path)
    guard_path = ha._publish_slot_reclaim_guard(slot_dir, "tok-other-timens")
    guard = json.loads(guard_path.read_text(encoding="utf-8"))
    guard.update(timens="time:[1]", start_ticks=ticks // 2)
    guard_path.write_text(json.dumps(guard), encoding="utf-8")
    blocked, _block_all = ha._scan_slot_reclaim_guards(namespace_dir)
    assert blocked == {"tok-other-timens"}
    assert guard_path.is_file()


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
        create_time = process_create_time(pid)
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
    assert snapshot.unreadable_detail
    assert slot_dir.is_dir()


# --- Lost commit replies, bad records, torn guards, and release results ---


def _age_path(path: Path, seconds: float) -> None:
    old = time.time() - seconds
    os.utime(path, (old, old), follow_symlinks=False)


def _sidecars(namespace_dir: Path, tag: str) -> list[str]:
    return sorted(p.name for p in namespace_dir.iterdir() if tag in p.name)


@pytest.mark.skipif(not ha._PINNED_DIR_HANDLES, reason="POSIX pinned-handle protocol")
@pytest.mark.parametrize(
    "fault",
    ["none", "lease-enoent-once", "slot-enoent-once", "slot-enoent-until-rebuild"],
)
def test_lost_commit_reply_returns_the_committed_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """A rename that committed but reported ENOENT still yields the lease that names us.

    The faults model what an NFS client can show right after a lost RENAME reply: a
    stale negative lookup of ``lease.json`` or of the slot itself, for one inspection
    or for longer than the reconciliation retries.
    """
    gate = HostAdmissionGate(
        root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01, acquire_timeout_s=1.0
    )
    slot_dir = gate.namespace_dir / "slot-0"
    real_rename = os.rename
    real_open = os.open
    real_open_dir = open_dir_nofollow
    lost = False
    lease_enoent = 1 if fault == "lease-enoent-once" else 0
    slot_enoent = {"slot-enoent-once": 1, "slot-enoent-until-rebuild": ha._RECONCILE_ATTEMPTS}.get(
        fault, 0
    )

    def lose_first_reply(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal lost
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(dst) == slot_dir and not lost:
            lost = True
            raise FileNotFoundError("simulated lost NFS RENAME reply")

    def stale_lease_lookup(path: Any, flags: int, mode: int = 0o777, *, dir_fd: Any = None) -> int:
        nonlocal lease_enoent
        if lost and lease_enoent and path == "lease.json" and dir_fd is not None:
            lease_enoent -= 1
            raise FileNotFoundError(errno.ENOENT, "simulated stale negative lookup", path)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    def stale_slot_lookup(path: Path) -> int:
        nonlocal slot_enoent
        if lost and slot_enoent and Path(path) == slot_dir:
            slot_enoent -= 1
            raise FileNotFoundError(errno.ENOENT, "simulated stale negative lookup", str(path))
        return real_open_dir(path)

    monkeypatch.setattr("os.rename", lose_first_reply)
    monkeypatch.setattr("os.open", stale_lease_lookup)
    monkeypatch.setattr("metaproc.runpool.host_admission.open_dir_nofollow", stale_slot_lookup)
    lease = asyncio.run(gate.acquire(label="nfs", pool_id="pnfs"))
    monkeypatch.undo()
    try:
        assert lost
        payload = json.loads(lease.lease_file.read_text(encoding="utf-8"))
        assert payload["token"] == lease.token
        assert lease.ino == os.lstat(slot_dir).st_ino
        assert _sidecars(gate.namespace_dir, ".stage-") == []
    finally:
        assert gate.release(lease) is True
    assert not slot_dir.exists()


@pytest.mark.skipif(not ha._PINNED_DIR_HANDLES, reason="POSIX pinned-handle protocol")
def test_lost_commit_reply_with_unreadable_lease_frees_the_slot_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An inconclusive reconciliation never leaves a slot that names this live process."""
    gate = HostAdmissionGate(
        root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    slot_dir = gate.namespace_dir / "slot-0"
    real_rename = os.rename
    real_open = os.open
    lost = False
    eio_left = 1

    def lose_first_reply(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal lost
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(dst) == slot_dir and not lost:
            lost = True
            raise FileNotFoundError("simulated lost NFS RENAME reply")

    def eio_once(path: Any, flags: int, mode: int = 0o777, *, dir_fd: Any = None) -> int:
        nonlocal eio_left
        if lost and eio_left and path == "lease.json" and dir_fd is not None:
            eio_left -= 1
            raise OSError(errno.EIO, "simulated EIO", path)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr("os.rename", lose_first_reply)
    monkeypatch.setattr("os.open", eio_once)
    with pytest.raises(OSError, match="simulated EIO"):
        asyncio.run(gate.acquire(label="nfs", pool_id="pnfs"))
    monkeypatch.undo()

    assert not slot_dir.exists()
    retry = asyncio.run(gate.acquire(label="retry", pool_id="pnfs"))
    assert gate.release(retry) is True


def test_fault_outlasting_the_cleanup_is_released_by_the_next_acquire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Review D2: the cleanup's failed release is kept on the gate and retried.

    The commit's reply is lost and the lease stays unreadable through the cleanup, so
    the slot still names this process when acquire() raises. The next acquire() on the
    same gate releases it first, so the slot is not stranded for the process's life.
    """
    gate = HostAdmissionGate(
        root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5
    )
    slot_dir = gate.namespace_dir / "slot-0"
    real_rename = os.rename
    real_open = os.open
    lost = False
    eio_left = 2

    def lose_first_reply(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal lost
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(dst) == slot_dir and not lost:
            lost = True
            raise FileNotFoundError("simulated lost NFS RENAME reply")

    def eio_twice(path: Any, flags: int, mode: int = 0o777, *, dir_fd: Any = None) -> int:
        nonlocal eio_left
        if lost and eio_left and path == "lease.json" and dir_fd is not None:
            eio_left -= 1
            raise OSError(errno.EIO, "simulated EIO", path)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr("os.rename", lose_first_reply)
    monkeypatch.setattr("os.open", eio_twice)
    with pytest.raises(OSError, match="simulated EIO"):
        asyncio.run(gate.acquire(label="nfs", pool_id="pnfs"))
    monkeypatch.undo()

    # The cleanup could not read the slot, so it still holds this process's stage.
    assert slot_dir.is_dir()
    assert gate.pending_release_count == 1
    [snapshot] = list_host_admission_slots(root_dir=tmp_path / "slots")
    assert snapshot.status == "alive"

    with caplog.at_level(logging.INFO, logger=ha.__name__):
        retry = asyncio.run(gate.acquire(label="retry", pool_id="pnfs"))
    assert "Retried release of host admission slot" in caplog.text
    assert gate.pending_release_count == 0
    assert retry.slot_id == 0
    assert gate.release(retry) is True
    assert not slot_dir.exists()


@pytest.mark.parametrize("eio_left", [3, 20])
def test_acquire_retries_pending_releases_while_it_waits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    eio_left: int,
) -> None:
    """Review E1: a fault that outlasts the first retry does not cost the whole timeout.

    The lost commit reply leaves the slot holding this gate's own pending lease, which
    reads as alive. With limit 1 the next acquire() waits on it, so it retries the
    pending release before every scan and is admitted once the fault clears. A retry
    that keeps failing is logged once per acquisition, not on every poll.
    """
    gate = HostAdmissionGate(
        root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01, acquire_timeout_s=3.0
    )
    slot_dir = gate.namespace_dir / "slot-0"
    real_rename = os.rename
    real_open = os.open
    lost = False
    faults_left = eio_left

    def lose_first_reply(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        nonlocal lost
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if Path(dst) == slot_dir and not lost:
            lost = True
            raise FileNotFoundError("simulated lost NFS RENAME reply")

    def eio(path: Any, flags: int, mode: int = 0o777, *, dir_fd: Any = None) -> int:
        nonlocal faults_left
        if lost and faults_left and path == "lease.json" and dir_fd is not None:
            faults_left -= 1
            raise OSError(errno.EIO, "simulated EIO", path)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr("os.rename", lose_first_reply)
    monkeypatch.setattr("os.open", eio)
    with pytest.raises(OSError, match="simulated EIO"):
        asyncio.run(gate.acquire(label="nfs", pool_id="pnfs"))
    assert gate.pending_release_count == 1
    assert faults_left > 0  # the fault outlasts the next acquire's first retry

    caplog.clear()
    started = time.monotonic()
    with caplog.at_level(logging.DEBUG, logger=ha.__name__):
        retry = asyncio.run(gate.acquire(label="retry", pool_id="pnfs"))
    elapsed = time.monotonic() - started
    monkeypatch.undo()

    assert faults_left == 0
    assert elapsed < 2.0, elapsed
    assert retry.slot_id == 0
    assert gate.pending_release_count == 0
    # The first failed retry warns; its repeats while the fault lasts are debug records.
    retry_records = [
        r
        for r in caplog.records
        if r.getMessage().startswith(("Refusing to release", "Retrying release"))
    ]
    warnings = [r.getMessage() for r in retry_records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1, warnings
    assert "simulated EIO" in warnings[0], warnings
    assert all(r.funcName == "release" for r in retry_records)
    repeats = [r for r in retry_records if r.levelno == logging.DEBUG]
    if eio_left > 3:
        assert repeats  # the long fault outlasts several retries
    assert gate.release(retry) is True


def test_stage_that_vanished_is_not_deferred_once_its_rebuild_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Review E2: the rebuilt stage's commit leaves nothing to release later.

    The first stage is removed just before its rename. Reconciliation does not find it
    at the slot, so the call rebuilds once and commits. The vanished stage cannot reach
    the slot any more, so it is not kept for a retry that would warn about this live
    lease and log a release that did not happen.
    """
    gate = HostAdmissionGate(
        root_dir=tmp_path / "slots", limit=2, poll_interval_s=0.01, acquire_timeout_s=1.0
    )
    real_rename = os.rename
    vanished: list[str] = []

    def vanish_first_stage(
        src: os.PathLike[str] | str,
        dst: os.PathLike[str] | str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        if not vanished and Path(dst).name.startswith("slot-") and ".stage-" in Path(src).name:
            vanished.append(Path(src).name)
            shutil.rmtree(src)
        real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr("os.rename", vanish_first_stage)
    first = asyncio.run(gate.acquire(label="first", pool_id="p"))
    monkeypatch.undo()
    assert vanished, "the stage was never removed before its rename"
    assert first.slot_id == 0
    assert gate.pending_release_count == 0

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ha.__name__):
        second = asyncio.run(gate.acquire(label="second", pool_id="p"))
    assert second.slot_id == 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING], caplog.text
    assert "Retried release" not in caplog.text
    assert "on retry" not in caplog.text
    # The first lease still holds slot 0.
    [held] = [s for s in list_host_admission_slots(root_dir=tmp_path / "slots") if s.slot_id == 0]
    assert held.status == "alive"
    assert gate.release(first) is True
    assert gate.release(second) is True


def test_retry_pending_releases_keeps_what_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review D2: a release that keeps failing stays pending; RunPool shutdown retries it."""
    gate = HostAdmissionGate(
        root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01, acquire_timeout_s=0.2
    )
    lease = asyncio.run(gate.acquire(label="held", pool_id="p"))
    gate.defer_release(lease)
    monkeypatch.setattr(HostAdmissionGate, "release", lambda _self, _lease: False)
    assert gate.retry_pending_releases() is False
    assert gate.pending_release_count == 1
    monkeypatch.undo()
    assert gate.retry_pending_releases() is True
    assert gate.pending_release_count == 0
    assert not lease.slot_dir.exists()


def test_gates_that_share_pending_releases_retry_one_set(tmp_path: Path) -> None:
    """A release either gate defers is retried by the other; other namespaces are refused."""
    holder = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, acquire_timeout_s=0.2)
    lease = asyncio.run(holder.acquire(label="held", pool_id="p"))
    holder.defer_release(lease)
    joiner = HostAdmissionGate(
        root_dir=tmp_path / "slots",
        limit=1,
        acquire_timeout_s=0.2,
        pending_releases=holder.pending_releases,
    )
    assert joiner.pending_release_count == holder.pending_release_count == 1
    assert joiner.retry_pending_releases() is True
    assert holder.pending_release_count == 0
    assert not lease.slot_dir.exists()

    with pytest.raises(ValueError, match="one namespace"):
        HostAdmissionGate(
            root_dir=tmp_path / "slots",
            namespace="other",
            limit=1,
            acquire_timeout_s=0.2,
            pending_releases=holder.pending_releases,
        )


def test_a_set_shared_by_a_chain_of_gates_stays_one_set(tmp_path: Path) -> None:
    """Review H1: a gate keeps the set it was created with, so sharing is transitive.

    Each gate is created from the one before it, and a release that the first defers,
    including while later gates are being created from another thread, is retried by
    the last.
    """
    slots = tmp_path / "slots"
    first = HostAdmissionGate(root_dir=slots, limit=1, acquire_timeout_s=0.2)
    lease = asyncio.run(first.acquire(label="held", pool_id="p"))
    stop = threading.Event()

    def defer_repeatedly() -> None:
        while not stop.is_set():
            first.defer_release(lease)

    deferrer = threading.Thread(target=defer_repeatedly)
    deferrer.start()
    try:
        chain = [first]
        for _ in range(50):
            chain.append(
                HostAdmissionGate(
                    root_dir=slots,
                    limit=1,
                    acquire_timeout_s=0.2,
                    pending_releases=chain[-1].pending_releases,
                )
            )
    finally:
        stop.set()
        deferrer.join()
    assert {gate.pending_release_count for gate in chain} == {1}
    assert all(gate.pending_releases is first.pending_releases for gate in chain)
    assert chain[-1].retry_pending_releases() is True
    assert {gate.pending_release_count for gate in chain} == {0}
    assert not lease.slot_dir.exists()


@pytest.mark.skipif(not ha._PINNED_DIR_HANDLES, reason="POSIX pinned-handle protocol")
def test_reconciliation_that_stays_inconclusive_raises(tmp_path: Path) -> None:
    """Review D2: three inconclusive looks at our own inode raise instead of guessing."""
    slot_dir = tmp_path / "slot-0"
    slot_dir.mkdir()
    (slot_dir / "lease.json").write_bytes(b"{torn")
    stage_stat = os.lstat(slot_dir)
    with pytest.raises(OSError, match="could not confirm whether host admission slot"):
        ha._reconcile_lost_slot_rename(slot_dir, "a" * 32, stage_stat)
    # A slot that holds another inode is not ours, and an absent one was never committed.
    other = tmp_path / "other"
    other.mkdir()
    assert ha._reconcile_lost_slot_rename(slot_dir, "a" * 32, os.lstat(other)) is None
    assert ha._reconcile_lost_slot_rename(tmp_path / "absent", "a" * 32, stage_stat) is None


@pytest.mark.skipif(not ha._PINNED_DIR_HANDLES, reason="POSIX pinned-handle protocol")
@pytest.mark.parametrize(
    ("record", "detail"),
    [
        pytest.param(None, "slot directory is empty", id="empty-directory"),
        pytest.param(b"", "is empty", id="zero-length-lease"),
        pytest.param(b'{"schema": "metaproc.runpool.host-ad', "invalid", id="truncated-lease"),
        pytest.param(b"[1, 2, 3]", "invalid", id="json-array-lease"),
        pytest.param(b"[" * 200_000, "invalid", id="deeply-nested-lease"),
        # Review D3: the shapes C5 left stuck.
        pytest.param(
            {"lease.jsonk3x9q2m7p1z0a.partial": b'{"schema": "metaproc.run'},
            "unfinished",
            id="released-writer-killed-after-creating-its-temp-file",
        ),
        pytest.param(
            {".lease.json.tmp.0123456789abcdef": b""},
            "unfinished",
            id="only-this-versions-temp-file",
        ),
        pytest.param(
            b'{"owner_host": "x", "owner_pid": 2147483647, "child_pid": 2147483647}',
            "no valid token",
            id="object-without-token",
        ),
        pytest.param(b"{}", "no valid token", id="empty-object"),
    ],
)
def test_slot_with_a_bad_record_is_reclaimed_after_the_grace_period(
    tmp_path: Path, record: bytes | dict[str, bytes] | None, detail: str
) -> None:
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    slot_dir = namespace_dir / "slot-0"
    slot_dir.mkdir(parents=True)
    if isinstance(record, dict):
        for name, content in record.items():
            (slot_dir / name).write_bytes(content)
    elif record is not None:
        (slot_dir / "lease.json").write_bytes(record)
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.2
    )

    # Young: never reclaimed, and listed as unreadable with the reason.
    _age_path(slot_dir, BAD_LEASE_RECORD_GRACE_S / 2)
    with pytest.raises(TimeoutError):
        asyncio.run(gate.acquire(label="early", pool_id="p"))
    [snapshot] = list_host_admission_slots(root_dir=slots_root)
    assert snapshot.status == "unreadable"
    assert snapshot.unreadable_detail is not None and detail in snapshot.unreadable_detail

    # Past the grace period: reclaimed.
    _age_path(slot_dir, BAD_LEASE_RECORD_GRACE_S + 60)
    lease = asyncio.run(gate.acquire(label="late", pool_id="p"))
    try:
        assert lease.slot_id == 0
        assert json.loads(lease.lease_file.read_text(encoding="utf-8"))["token"] == lease.token
    finally:
        assert gate.release(lease) is True

    # A quarantined bad record is pruned like any tombstone once it expires.
    for tombstone in namespace_dir.glob(".slot-0.stale-*"):
        _age_path(tombstone, gate._quarantine_retention_s() + 60)
    again = asyncio.run(gate.acquire(label="prune", pool_id="p"))
    assert gate.release(again) is True
    assert _sidecars(namespace_dir, ".stale-") == []
    assert _sidecars(namespace_dir, ".clean-") == []


def test_slot_with_an_unexpected_entry_is_never_reclaimed(tmp_path: Path) -> None:
    slots_root = tmp_path / "slots"
    slot_dir = slots_root / "local-agents" / "slot-0"
    (slot_dir / "unexpected-subdir").mkdir(parents=True)
    _age_path(slot_dir, BAD_LEASE_RECORD_GRACE_S * 10)
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.1
    )
    with pytest.raises(TimeoutError):
        asyncio.run(gate.acquire(label="blocked", pool_id="p"))
    assert (slot_dir / "unexpected-subdir").is_dir()


@pytest.mark.skipif(not ha._PINNED_DIR_HANDLES, reason="POSIX pinned-handle protocol")
def test_expired_torn_guard_is_removed_so_tombstones_are_pruned_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)
    namespace_dir = gate.namespace_dir
    namespace_dir.mkdir(parents=True)
    torn_guard = namespace_dir / f".slot-0.guard-{'ab' * 12}"
    torn_guard.write_bytes(b"")
    _age_path(torn_guard, gate._quarantine_retention_s() + 60)

    with caplog.at_level(logging.WARNING, logger="metaproc.runpool.host_admission"):
        for _ in range(3):
            assert gate.release(asyncio.run(gate.acquire(label="cycle", pool_id="p"))) is True
    assert not torn_guard.exists()
    assert any("Removed expired malformed" in r.getMessage() for r in caplog.records)

    for tombstone in namespace_dir.glob(".slot-0.stale-*"):
        _age_path(tombstone, gate._quarantine_retention_s() + 60)
    assert gate.release(asyncio.run(gate.acquire(label="prune", pool_id="p"))) is True
    assert _sidecars(namespace_dir, ".stale-") == []


@pytest.mark.skipif(not ha._PINNED_DIR_HANDLES, reason="POSIX pinned-handle protocol")
def test_young_torn_guard_keeps_blocking_and_is_reported_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)
    namespace_dir = gate.namespace_dir
    namespace_dir.mkdir(parents=True)
    torn_guard = namespace_dir / f".slot-0.guard-{'cd' * 12}"
    torn_guard.write_bytes(b"")

    with caplog.at_level(logging.WARNING, logger="metaproc.runpool.host_admission"):
        for _ in range(3):
            assert gate.release(asyncio.run(gate.acquire(label="cycle", pool_id="p"))) is True
    assert torn_guard.exists()
    # A guard that may protect a paused actor keeps its tombstones.
    assert len(_sidecars(namespace_dir, ".stale-")) == 3
    reports = [r for r in caplog.records if "Malformed slot reclaim guard" in r.getMessage()]
    assert len(reports) == 1
    assert str(torn_guard) in reports[0].getMessage()


@pytest.mark.skipif(not ha._PINNED_DIR_HANDLES, reason="POSIX pinned-handle protocol")
def test_guard_in_another_format_keeps_blocking_after_the_retention_period(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Review D9: only an empty, non-JSON or non-object guard is torn and expires."""
    namespace_dir = tmp_path / "slots" / "local-agents"
    token = "e9" * 12
    tombstone = _aged_valid_tombstone(namespace_dir, token)
    future_guard = namespace_dir / f".slot-0.guard-{'9f' * 12}"
    future_guard.write_text(
        json.dumps({"version": 3, "kind": "reclaim_guard", "target_token": token}),
        encoding="utf-8",
    )
    _age_path(future_guard, _OLD_S)
    with caplog.at_level(logging.WARNING, logger="metaproc.runpool.host_admission"):
        for _ in range(2):
            ha._prune_expired_slot_sidecars(
                namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time()
            )
    assert future_guard.is_file()
    assert tombstone.is_dir()
    reports = [r for r in caplog.records if "unrecognized format" in r.getMessage()]
    assert len(reports) == 1
    assert str(future_guard) in reports[0].getMessage()


@pytest.mark.skipif(not ha._PINNED_DIR_HANDLES, reason="POSIX pinned-handle protocol")
@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"", id="torn-before-its-data-reached-disk"),
        pytest.param(b'{"version": 2, "kind": "reclaim', id="truncated"),
        pytest.param(None, id="valid-guard"),
    ],
)
def test_expired_guard_temp_file_is_pruned_whatever_it_holds(
    tmp_path: Path, content: bytes | None
) -> None:
    """Review D8: a ``.clean-`` guard temp file older than the retention period goes."""
    namespace_dir = tmp_path / "slots" / "local-agents"
    namespace_dir.mkdir(parents=True)
    slot_dir = namespace_dir / "slot-0"
    old_tmp = namespace_dir / f".slot-0.clean-{'0a' * 12}"
    young_tmp = namespace_dir / f".slot-0.clean-{'0b' * 12}"
    if content is None:
        guard = ha._publish_slot_reclaim_guard(slot_dir, "f0" * 12)
        content = guard.read_bytes()
        guard.unlink()
    old_tmp.write_bytes(content)
    young_tmp.write_bytes(content)
    _age_path(old_tmp, _OLD_S)
    ha._prune_expired_slot_sidecars(namespace_dir, SLOT_QUARANTINE_RETENTION_S, now_s=time.time())
    assert not old_tmp.exists()
    assert young_tmp.is_file()


def test_release_reports_failure_and_a_retry_frees_the_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = HostAdmissionGate(
        root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01, acquire_timeout_s=0.1
    )
    lease = asyncio.run(gate.acquire(label="held", pool_id="p"))

    def no_space(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "simulated ENOSPC")

    monkeypatch.setattr("metaproc.runpool.host_admission.atomic_publish_regular_file", no_space)
    assert gate.release(lease) is False
    assert lease.slot_dir.is_dir()
    [snapshot] = list_host_admission_slots(root_dir=gate.root_dir)
    assert snapshot.status == "alive"

    monkeypatch.undo()
    assert gate.release(lease) is True
    assert not lease.slot_dir.exists()
    # Releasing again, or releasing a lease whose slot another lease now holds, is a success.
    assert gate.release(lease) is True
    successor = asyncio.run(gate.acquire(label="next", pool_id="p"))
    assert gate.release(lease) is True
    assert successor.slot_dir.is_dir()
    assert gate.release(successor) is True


def test_deeply_nested_record_does_not_escape_listing_or_acquire(tmp_path: Path) -> None:
    slots_root = tmp_path / "slots"
    slot_dir = slots_root / "local-agents" / "slot-0"
    slot_dir.mkdir(parents=True)
    (slot_dir / "lease.json").write_bytes(b"[" * 200_000)
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.05
    )
    with pytest.raises(TimeoutError):
        asyncio.run(gate.acquire(label="nested", pool_id="p"))
    [snapshot] = list_host_admission_slots(root_dir=slots_root)
    assert snapshot.status == "unreadable"


_CONTENTION_WORKER = textwrap.dedent(
    """
    import asyncio, os, random, sys, time
    from pathlib import Path
    from metaproc.runpool.host_admission import HostAdmissionGate

    root, log_path = Path(sys.argv[1]), sys.argv[2]
    limit, cycles, die = int(sys.argv[3]), int(sys.argv[4]), sys.argv[5] == "die"
    gate = HostAdmissionGate(root_dir=root, limit=limit, poll_interval_s=0.002, acquire_timeout_s=60)
    fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    rng = random.Random(os.getpid())

    async def main():
        for i in range(cycles):
            lease = await gate.acquire(label=f"w{os.getpid()}", pool_id="contention")
            # Record a child so a killed holder's slot is reclaimable without the grace period.
            gate.record_child(lease, child_pid=os.getpid(), external_id=None, backend="local")
            os.write(fd, f"{time.monotonic_ns()} E {os.getpid()} {lease.slot_id}\\n".encode())
            if die and i == cycles // 2:
                os.kill(os.getpid(), 9)
            time.sleep(rng.uniform(0.001, 0.004))
            os.write(fd, f"{time.monotonic_ns()} X {os.getpid()} {lease.slot_id}\\n".encode())
            assert gate.release(lease)

    asyncio.run(main())
    """
)


def _max_live_holders(events: list[tuple[int, str, int, int]], killed: set[int]) -> int:
    """Replay a sorted ``(ts, "E"|"X", pid, slot)`` hold log; fail on a double hold.

    A killed worker's last hold has no ``X``: it ends when the worker dies, which is
    before anyone can reclaim its slot. Only that final hold ends by death; the killed
    worker's earlier holds end at their own ``X`` like everyone else's.
    """
    final_hold = {pid: ts for ts, kind, pid, _slot in events if kind == "E" and pid in killed}
    hold_started: dict[int, int] = {}
    holders: dict[int, set[int]] = {}
    max_live = 0
    for ts, kind, pid, slot in events:
        slot_holders = holders.setdefault(slot, set())
        if kind == "E":
            dead = {h for h in slot_holders if final_hold.get(h) == hold_started.get(h)}
            slot_holders.difference_update(dead)
            assert not slot_holders, f"slot-{slot} held twice"
            slot_holders.add(pid)
            hold_started[pid] = ts
            max_live = max(max_live, sum(len(h) for h in holders.values()))
        else:
            slot_holders.discard(pid)
    return max_live


def test_hold_log_checker_sees_a_double_hold_by_a_worker_killed_later() -> None:
    """Review D6: worker 100 overlaps worker 200 on slot 0, then is killed in a later hold."""
    overlap = [(1, "E", 100, 0), (2, "E", 200, 0), (3, "X", 100, 0), (4, "X", 200, 0)]
    killed_later = [(5, "E", 100, 1)]
    with pytest.raises(AssertionError, match="slot-0 held twice"):
        _max_live_holders(overlap + killed_later, {100})
    # The final hold of a killed worker ends at its death.
    died_holding = [(1, "E", 100, 0), (2, "E", 200, 0), (3, "X", 200, 0)]
    assert _max_live_holders(died_holding, {100}) == 1


@pytest.mark.skipif(not ha._PINNED_DIR_HANDLES, reason="POSIX multi-process run")
@pytest.mark.timeout(120)
def test_multi_process_contention_never_exceeds_the_limit(tmp_path: Path) -> None:
    """Real renames across processes, including holders killed mid-hold."""
    root = tmp_path / "slots"
    log_path = tmp_path / "holds.log"
    limit, workers, cycles, killers = 2, 6, 12, 2
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                _CONTENTION_WORKER,
                str(root),
                str(log_path),
                str(limit),
                str(cycles),
                "die" if i < killers else "live",
            ],
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(workers)
    ]
    errors: list[str] = []
    for proc in procs:
        _, err = proc.communicate(timeout=100)
        if proc.returncode not in (0, -signal.SIGKILL):
            errors.append(err[-600:])
    assert errors == []
    killed = {p.pid for p in procs if p.returncode == -signal.SIGKILL}
    assert len(killed) == killers

    events = sorted(
        (int(ts), kind, int(pid), int(slot))
        for ts, kind, pid, slot in (line.split() for line in log_path.read_text().splitlines())
    )
    max_live = _max_live_holders(events, killed)
    assert sum(1 for e in events if e[1] == "E") == (workers - killers) * cycles + killers * (
        cycles // 2 + 1
    )
    assert max_live <= limit

    namespace_dir = root / "local-agents"
    for tag in (".stage-", ".guard-", ".clean-"):
        assert _sidecars(namespace_dir, tag) == []


# --- Instance ids (strif's STRIF_LOCK_INSTANCE_ID) ---

_INSTANCE_ID = "web-0/agent"
_RESTARTED_CONTAINER_PIDNS = "pid:[4026532888]"


def _exact_boot_id_required() -> None:
    boot_id = local_boot_id()
    if boot_id is None or not pl_rules._is_exact_boot_id(boot_id):
        pytest.skip("needs an exact kernel boot id (Linux or macOS)")


def test_slot_and_guard_record_the_deployments_instance_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, _INSTANCE_ID)
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, poll_interval_s=0.01)
    lease = asyncio.run(gate.acquire(label="with-id", pool_id="p"))
    try:
        payload = json.loads(lease.lease_file.read_text(encoding="utf-8"))
        assert payload["owner_instance_id"] == _INSTANCE_ID
    finally:
        assert gate.release(lease) is True
    _namespace_dir, slot_dir = _guard_namespace(tmp_path / "guards")
    guard_path = ha._publish_slot_reclaim_guard(slot_dir, "tok-with-id")
    assert json.loads(guard_path.read_text(encoding="utf-8"))["instance_id"] == _INSTANCE_ID


def test_invalid_instance_id_fails_before_a_slot_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, "\u00a0")
    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(root_dir=slots_root, limit=1, poll_interval_s=0.01)
    with pytest.raises(ValueError, match="must not be blank"):
        asyncio.run(gate.acquire(label="blank-id", pool_id="p"))
    assert not slots_root.exists()


def _rewrite_as_earlier_run(
    payload: dict[str, Any], variant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Make *payload* a record of an earlier run of this instance, as *variant* describes."""
    if variant == "restarted-container":
        # Same boot, but the container restarted: the record names its old PID namespace.
        payload["owner_pidns"] = _CONTAINER_PIDNS
        monkeypatch.setattr(pl_rules, "local_pidns", lambda: _RESTARTED_CONTAINER_PIDNS)
    else:
        # The pod came back on another node after its node rebooted.
        payload.update(owner_host="node-a", owner_machine_id="f" * 32)
        payload["owner_boot_id"] = _EARLIER_BOOT


@pytest.mark.parametrize(
    "variant",
    [
        pytest.param(
            "restarted-container",
            marks=pytest.mark.skipif(
                not sys.platform.startswith("linux"), reason="Linux PID namespaces"
            ),
        ),
        "rescheduled-after-a-reboot",
    ],
)
@pytest.mark.parametrize(("reader_id", "reclaimed"), [(_INSTANCE_ID, True), ("web-1/agent", False)])
def test_slot_from_an_earlier_run_of_this_instance_is_reclaimed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
    reader_id: str,
    reclaimed: bool,
) -> None:
    """Strif rule 6.2: under the reader's own instance id, another boot or PID namespace
    means an earlier run, so the slot is reclaimed without an operator. Under another
    id the owner stays unknown, as without ids (a container never reclaims across a
    restart or a reboot)."""
    _exact_boot_id_required()
    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, _INSTANCE_ID)
    slots_root = tmp_path / "slots"
    gate = HostAdmissionGate(
        root_dir=slots_root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.3
    )
    lease = asyncio.run(gate.acquire(label="earlier-run", pool_id="old"))
    payload = json.loads(lease.lease_file.read_text(encoding="utf-8"))
    _rewrite_as_earlier_run(payload, variant, monkeypatch)
    lease.lease_file.write_text(json.dumps(payload), encoding="utf-8")
    day_ago = time.time() - 86_400
    os.utime(lease.slot_dir, (day_ago, day_ago))
    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, reader_id)

    [snapshot] = list_host_admission_slots(root_dir=slots_root)
    if reclaimed:
        assert (snapshot.status, snapshot.owner_alive) == ("stale", False)
        after = asyncio.run(gate.acquire(label="next-run", pool_id="new"))
        try:
            assert after.token != lease.token
        finally:
            gate.release(after)
    else:
        assert (snapshot.status, snapshot.owner_alive) == ("unknown", None)
        with pytest.raises(TimeoutError):
            asyncio.run(gate.acquire(label="blocked", pool_id="new"))
        assert json.loads(lease.lease_file.read_text(encoding="utf-8"))["token"] == lease.token
        gate.release(lease)


def test_guard_from_an_earlier_run_of_this_instance_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _exact_boot_id_required()
    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, _INSTANCE_ID)
    namespace_dir, slot_dir = _guard_namespace(tmp_path)
    guard_path = ha._publish_slot_reclaim_guard(slot_dir, "tok-earlier-run")
    guard = json.loads(guard_path.read_text(encoding="utf-8"))
    guard.update(host="node-a", machine_id="f" * 32, boot_id=_EARLIER_BOOT)
    guard_path.write_text(json.dumps(guard), encoding="utf-8")

    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, "web-1/agent")
    assert ha._scan_slot_reclaim_guards(namespace_dir) == ({"tok-earlier-run"}, False)
    assert guard_path.is_file()

    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, _INSTANCE_ID)
    assert ha._scan_slot_reclaim_guards(namespace_dir) == (set(), False)
    assert not guard_path.exists()
