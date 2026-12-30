"""Tests for disk-backed RunPool host admission."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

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


def test_missing_owner_host_pid_or_epoch_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "slots"
    scope = current_owner_scope()
    _write_slots(
        root,
        {
            "0": {"schema": SLOTS_SCHEMA, "slot_id": 0, "token": "t0", "owner_pid": 999999999},
            "1": {"schema": SLOTS_SCHEMA, "slot_id": 1, "token": "t1", "owner_host": scope.host},
            "2": {
                "schema": SLOTS_SCHEMA,
                "slot_id": 2,
                "token": "t2",
                "owner_host": scope.host,
                "owner_pid": 999999999,
                "child_pid": None,
            },
        },
    )
    snapshots = list_host_admission_slots(root_dir=root)
    assert [s.status for s in snapshots[:2]] == ["unknown", "unknown"]
    gate = HostAdmissionGate(root_dir=root, limit=3, poll_interval_s=0.01, acquire_timeout_s=0.05)
    with pytest.raises(TimeoutError):
        asyncio.run(gate.acquire(label="new", pool_id="p"))


def test_acquire_keeps_event_loop_responsive_while_lock_contended(tmp_path: Path) -> None:
    from xflock import xflock  # noqa: PLC0415 -- test-only lock contention setup

    root = tmp_path / "slots"
    lock_path = root / "local-agents" / "slots.lock"
    gate = HostAdmissionGate(root_dir=root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.2)

    async def _run() -> int:
        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            for _ in range(5):
                await asyncio.sleep(0.02)
                ticks += 1

        with xflock(lock_path, timeout=1.0, make_parents=True):
            tick_task = asyncio.create_task(ticker())
            with pytest.raises(TimeoutError):
                await gate.acquire(label="blocked", pool_id="p")
            await tick_task
        return ticks

    assert asyncio.run(_run()) == 5


def test_lock_lost_during_acquire_rolls_back_committed_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager  # noqa: PLC0415 -- test-only monkeypatch

    from xflock import LockLostError  # noqa: PLC0415 -- test-only monkeypatch
    from xflock import xflock as real_xflock  # noqa: PLC0415 -- test-only monkeypatch

    root = tmp_path / "slots"
    calls = {"n": 0}

    @contextmanager
    def losing_xflock(path: Path, **kwargs: Any):
        calls["n"] += 1
        with real_xflock(path, **kwargs):
            yield
        if calls["n"] == 1:
            raise LockLostError("lost on exit", lock_path=path, token="tok")

    monkeypatch.setattr("metaproc.runpool.host_admission.xflock", losing_xflock)
    gate = HostAdmissionGate(root_dir=root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5)
    with pytest.raises(OSError, match="lock lost"):
        asyncio.run(gate.acquire(label="first", pool_id="p"))
    # Slot must have been rolled back via token-bound release, not leaked.
    assert list_host_admission_slots(root_dir=root) == []


def test_foreign_entries_leftover_on_acquire_returns_committed_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from contextlib import contextmanager  # noqa: PLC0415 -- test-only monkeypatch

    from xflock import ForeignEntriesLeftoverError  # noqa: PLC0415 -- test-only monkeypatch
    from xflock import xflock as real_xflock  # noqa: PLC0415 -- test-only monkeypatch

    root = tmp_path / "slots"

    @contextmanager
    def dirty_exit_xflock(path: Path, **kwargs: Any):
        with real_xflock(path, **kwargs):
            yield
        raise ForeignEntriesLeftoverError(
            "leftover", lock_path=path, token="tok", entries=("stray.txt",)
        )

    monkeypatch.setattr("metaproc.runpool.host_admission.xflock", dirty_exit_xflock)
    gate = HostAdmissionGate(root_dir=root, limit=1, poll_interval_s=0.01, acquire_timeout_s=0.5)
    with caplog.at_level("WARNING", logger="metaproc.runpool.host_admission"):
        lease = asyncio.run(gate.acquire(label="first", pool_id="p"))
    assert lease.slot_id == 0
    assert len(list_host_admission_slots(root_dir=root)) == 1
    assert any("foreign entries remaining" in r.getMessage() for r in caplog.records)


def test_list_slots_warns_on_corrupt_state_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ns_dir = tmp_path / "slots" / "local-agents"
    ns_dir.mkdir(parents=True)
    (ns_dir / SLOTS_STATE_FILE).write_text("{corrupt", encoding="utf-8")
    with caplog.at_level("WARNING", logger="metaproc.runpool.host_admission"):
        assert list_host_admission_slots(root_dir=tmp_path / "slots") == []
    assert any("Failed to read host admission state" in r.getMessage() for r in caplog.records)


def test_acquire_cancellation_mid_commit_does_not_leak_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from metaproc.runpool import host_admission as ha_mod  # noqa: PLC0415 -- test seam

    root = tmp_path / "slots"
    gate = HostAdmissionGate(root_dir=root, limit=1, poll_interval_s=0.01, acquire_timeout_s=5.0)
    committed = threading.Event()
    proceed = threading.Event()
    real_write = ha_mod._write_slots_map
    first_write = {"done": False}

    def slow_write(state_path: Path, namespace: str, slots: Any) -> None:
        real_write(state_path, namespace, slots)
        if not first_write["done"]:
            first_write["done"] = True
            committed.set()
            proceed.wait(timeout=5.0)

    monkeypatch.setattr(ha_mod, "_write_slots_map", slow_write)

    async def _run() -> None:
        task = asyncio.create_task(gate.acquire(label="victim", pool_id="p"))
        await asyncio.to_thread(committed.wait, 5.0)
        task.cancel()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert list_host_admission_slots(root_dir=root) == []


def test_acquire_cancellation_during_lock_contention_returns_promptly(tmp_path: Path) -> None:
    from xflock import xflock  # noqa: PLC0415 -- test-only lock contention setup

    root = tmp_path / "slots"
    lock_path = root / "local-agents" / "slots.lock"
    gate = HostAdmissionGate(root_dir=root, limit=1, poll_interval_s=0.05, acquire_timeout_s=30.0)

    async def _run() -> float:
        with xflock(lock_path, timeout=1.0, make_parents=True):
            task = asyncio.create_task(gate.acquire(label="blocked", pool_id="p"))
            await asyncio.sleep(0.05)
            started = time.monotonic()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return time.monotonic() - started

    elapsed = asyncio.run(_run())
    assert elapsed < 1.0
    assert list_host_admission_slots(root_dir=root) == []
