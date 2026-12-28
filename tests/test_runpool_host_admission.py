"""Tests for disk-backed RunPool host admission."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path

import psutil
import pytest

from metaproc.io.process_liveness import current_owner_scope
from metaproc.runpool.host_admission import (
    SLOTS_SCHEMA,
    SLOTS_STATE_FILE,
    UNRECORDED_LEASE_GRACE_S,
    HostAdmissionGate,
    list_host_admission_slots,
)


def _write_slots(root: Path, slots: dict[str, dict[str, object]]) -> Path:
    ns_dir = root / "local-agents"
    ns_dir.mkdir(parents=True, exist_ok=True)
    state_path = ns_dir / SLOTS_STATE_FILE
    state_path.write_text(
        json.dumps({"schema": SLOTS_SCHEMA, "namespace": "local-agents", "slots": slots}),
        encoding="utf-8",
    )
    return state_path


def test_reclaims_stale_slot_when_recorded_processes_are_dead(tmp_path: Path) -> None:
    root = tmp_path / "slots"
    scope = current_owner_scope()
    _write_slots(
        root,
        {
            "0": {
                "schema": SLOTS_SCHEMA,
                "namespace": "local-agents",
                "slot_id": 0,
                "limit": 1,
                "token": "old",
                "label": "old",
                "pool_id": "old-pool",
                "owner_host": scope.host,
                "owner_boot_id": scope.boot_id,
                "owner_pidns": scope.pidns,
                "owner_pid": 999999999,
                "owner_create_time": None,
                "child_pid": None,
                "child_create_time": None,
                "acquired_at": "2026-05-17T00:00:00Z",
                "acquired_epoch": time.time() - UNRECORDED_LEASE_GRACE_S - 1,
                "updated_at": "2026-05-17T00:00:00Z",
                "metadata": {},
            }
        },
    )

    gate = HostAdmissionGate(root_dir=root, limit=1, poll_interval_s=0.01)

    async def _run() -> None:
        lease = await gate.acquire(label="new", pool_id="pool-new")
        assert lease.slot_id == 0
        assert lease.token != "old"
        gate.release(lease)

    asyncio.run(_run())
    assert list_host_admission_slots(root_dir=root) == []


def test_does_not_reclaim_slot_with_live_child(tmp_path: Path) -> None:
    root = tmp_path / "slots"
    scope = current_owner_scope()
    _write_slots(
        root,
        {
            "0": {
                "schema": SLOTS_SCHEMA,
                "namespace": "local-agents",
                "slot_id": 0,
                "limit": 2,
                "token": "old",
                "label": "old",
                "pool_id": "old-pool",
                "owner_host": scope.host,
                "owner_boot_id": scope.boot_id,
                "owner_pidns": scope.pidns,
                "owner_pid": 999999999,
                "owner_create_time": None,
                "child_pid": os.getpid(),
                "child_create_time": None,
                "acquired_at": "2026-05-17T00:00:00Z",
                "acquired_epoch": time.time() - UNRECORDED_LEASE_GRACE_S - 10,
                "updated_at": "2026-05-17T00:00:00Z",
                "metadata": {},
            }
        },
    )

    gate = HostAdmissionGate(root_dir=root, limit=2, poll_interval_s=0.01)

    async def _run() -> None:
        lease = await gate.acquire(label="new", pool_id="pool-new")
        assert lease.slot_id == 1
        gate.release(lease)

    asyncio.run(_run())
    remaining = list_host_admission_slots(root_dir=root)
    assert [s.slot_id for s in remaining] == [0]


def test_does_not_reclaim_recent_unrecorded_lease(tmp_path: Path) -> None:
    root = tmp_path / "slots"
    scope = current_owner_scope()
    _write_slots(
        root,
        {
            "0": {
                "schema": SLOTS_SCHEMA,
                "namespace": "local-agents",
                "slot_id": 0,
                "limit": 1,
                "token": "old",
                "label": "old",
                "pool_id": "old-pool",
                "owner_host": scope.host,
                "owner_boot_id": scope.boot_id,
                "owner_pidns": scope.pidns,
                "owner_pid": 999999999,
                "owner_create_time": None,
                "child_pid": None,
                "child_create_time": None,
                "acquired_at": "2026-05-17T00:00:00Z",
                "acquired_epoch": time.time(),
                "updated_at": "2026-05-17T00:00:00Z",
                "metadata": {},
            }
        },
    )

    gate = HostAdmissionGate(root_dir=root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.05)

    async def _run() -> None:
        with pytest.raises(TimeoutError):
            await gate.acquire(label="new", pool_id="pool-new")

    asyncio.run(_run())
    assert [s.slot_id for s in list_host_admission_slots(root_dir=root)] == [0]


def test_remote_host_slot_fails_closed_as_unknown(tmp_path: Path) -> None:
    root = tmp_path / "slots"
    _write_slots(
        root,
        {
            "0": {
                "schema": SLOTS_SCHEMA,
                "namespace": "local-agents",
                "slot_id": 0,
                "limit": 1,
                "token": "remote-tok",
                "label": "remote",
                "pool_id": "remote-pool",
                "owner_host": "other-host.invalid",
                "owner_boot_id": "other-boot",
                "owner_pidns": None,
                "owner_pid": 999999999,
                "owner_create_time": 1.0,
                "child_pid": None,
                "child_create_time": None,
                "acquired_at": "2026-05-17T00:00:00Z",
                "acquired_epoch": 1.0,
                "updated_at": "2026-05-17T00:00:00Z",
                "metadata": {},
            }
        },
    )

    snapshots = list_host_admission_slots(root_dir=root)
    assert len(snapshots) == 1
    assert snapshots[0].status == "unknown"

    gate = HostAdmissionGate(root_dir=root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.05)
    with pytest.raises(TimeoutError):
        asyncio.run(gate.acquire(label="new", pool_id="pool-new"))


def test_prior_boot_slot_on_same_host_is_reclaimed(tmp_path: Path) -> None:
    root = tmp_path / "slots"
    scope = current_owner_scope()
    prior_time = psutil.boot_time() - 3600.0
    _write_slots(
        root,
        {
            "0": {
                "schema": SLOTS_SCHEMA,
                "namespace": "local-agents",
                "slot_id": 0,
                "limit": 1,
                "token": "old-boot",
                "label": "old",
                "pool_id": "old-pool",
                "owner_host": scope.host,
                "owner_boot_id": "prior-boot-uuid",
                "owner_pidns": scope.pidns,
                "owner_pid": os.getpid(),  # recycled PID from earlier boot
                "owner_create_time": prior_time,
                "child_pid": None,
                "child_create_time": None,
                "acquired_at": "2026-05-17T00:00:00Z",
                "acquired_epoch": prior_time,
                "updated_at": "2026-05-17T00:00:00Z",
                "metadata": {},
            }
        },
    )

    gate = HostAdmissionGate(root_dir=root, limit=1, poll_interval_s=0.01)

    async def _run() -> None:
        lease = await gate.acquire(label="new", pool_id="pool-new")
        assert lease.slot_id == 0
        assert lease.token != "old-boot"
        gate.release(lease)

    asyncio.run(_run())


def test_concurrent_acquire_and_release_preserves_slot_uniqueness(tmp_path: Path) -> None:
    root = tmp_path / "slots"
    active_slots: set[int] = set()
    active_lock = threading.Lock()
    errors: list[BaseException] = []

    def worker(worker_id: int) -> None:
        gate = HostAdmissionGate(
            root_dir=root, limit=2, poll_interval_s=0.005, acquire_timeout_s=10.0
        )

        async def _loop() -> None:
            for i in range(4):
                lease = await gate.acquire(label=f"w{worker_id}-{i}", pool_id=f"p{worker_id}")
                with active_lock:
                    assert lease.slot_id not in active_slots, (
                        f"double-allocated slot {lease.slot_id}"
                    )
                    active_slots.add(lease.slot_id)
                gate.record_child(
                    lease, child_pid=os.getpid(), external_id=f"ext-{i}", backend="local"
                )
                await asyncio.sleep(0.005)
                with active_lock:
                    active_slots.remove(lease.slot_id)
                gate.release(lease)

        try:
            asyncio.run(_loop())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
    assert not errors
    assert list_host_admission_slots(root_dir=root) == []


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
