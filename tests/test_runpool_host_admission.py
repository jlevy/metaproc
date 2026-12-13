"""Tests for disk-backed RunPool host admission."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from metaproc.runpool import host_admission as ha
from metaproc.runpool.host_admission import (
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
    assert list_host_admission_slots(root_dir=slots_root) == []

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
    assert listed[0].status == "alive"


def test_host_admission_prunes_expired_quarantines(tmp_path: Path) -> None:
    slots_root = tmp_path / "slots"
    namespace_dir = slots_root / "local-agents"
    expired = namespace_dir / ".slot-0.stale-oldtok"
    expired.mkdir(parents=True)
    (expired / ".quarantined").write_text("old\n", encoding="utf-8")
    old_mtime = time.time() - (SLOT_QUARANTINE_RETENTION_S + 30)
    os.utime(expired, (old_mtime, old_mtime))

    gate = HostAdmissionGate(root_dir=slots_root, limit=1, poll_interval_s=0.01)
    lease = asyncio.run(gate.acquire(label="fresh", pool_id="p"))
    try:
        assert not expired.exists()
    finally:
        gate.release(lease)
