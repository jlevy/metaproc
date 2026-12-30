"""Disk-backed host admission control for local RunPool launches.

Each RunPool still owns its own per-run status, events, and process lifecycle.
This module only gates local subprocess admission across independent RunPool
parents on the same host. All slot mutations in a namespace are serialized by a
single ``xflock`` directory lock (``slots.lock``) guarding an atomically
published ``slots.json`` table, eliminating per-slot directory-removal races.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from strif import atomic_write_text
from xflock import (
    ForeignEntriesLeftoverError,
    LockCancelledError,
    LockLostError,
    LockTimeoutError,
    XfLockError,
    xflock,
)

from metaproc.io.process_liveness import (
    LivenessState,
    current_owner_scope,
    current_process_create_time,
    probe_owner_liveness,
    process_create_time,
)

log = logging.getLogger(__name__)

DEFAULT_HOST_ADMISSION_NAMESPACE = "local-agents"
DEFAULT_HOST_ADMISSION_TIMEOUT_S = 300.0
UNRECORDED_LEASE_GRACE_S = 120.0
SLOTS_SCHEMA = "metaproc.runpool.host-admission/v2"
SLOTS_STATE_FILE = "slots.json"
SLOTS_LOCK_DIR = "slots.lock"
_LOCK_OP_TIMEOUT_S = 5.0


def default_host_admission_root() -> Path:
    """Return the slot root shared by every local launcher on this host."""
    return Path.home() / ".metaproc" / "runpool" / "host-slots"


@dataclass(frozen=True)
class HostAdmissionLease:
    """Held host-wide admission slot."""

    namespace: str
    slot_id: int
    slot_dir: Path
    token: str
    label: str
    limit: int
    acquired_at: float

    @property
    def lease_file(self) -> Path:
        return self.slot_dir.parent / SLOTS_STATE_FILE


@dataclass(frozen=True)
class HostAdmissionSlotSnapshot:
    """Read-only view of one host admission slot lease."""

    namespace: str
    slot_id: int
    slot_dir: Path
    label: str
    pool_id: str
    limit: int | None
    owner_pid: int | None
    child_pid: int | None
    owner_alive: bool
    child_alive: bool
    age_s: float
    acquired_at: object
    updated_at: object
    owner_state: LivenessState | None = None
    child_state: LivenessState | None = None

    @property
    def status(self) -> str:
        """Return ``alive``, ``unknown``, or ``stale`` for this slot."""
        if self.owner_alive or self.child_alive:
            return "alive"
        if self.owner_state == "unknown" or self.child_state == "unknown":
            return "unknown"
        return "stale"

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-safe representation for CLI output."""
        return {
            "namespace": self.namespace,
            "slot_id": self.slot_id,
            "slot_dir": str(self.slot_dir),
            "label": self.label,
            "pool_id": self.pool_id,
            "limit": self.limit,
            "owner_pid": self.owner_pid,
            "child_pid": self.child_pid,
            "owner_alive": self.owner_alive,
            "child_alive": self.child_alive,
            "status": self.status,
            "age_s": self.age_s,
            "acquired_at": self.acquired_at,
            "updated_at": self.updated_at,
        }


class HostAdmissionGate:
    """A disk-backed semaphore shared by local RunPool processes."""

    def __init__(
        self,
        *,
        root_dir: Path | None,
        namespace: str = DEFAULT_HOST_ADMISSION_NAMESPACE,
        limit: int,
        poll_interval_s: float = 1.0,
        acquire_timeout_s: float | None = DEFAULT_HOST_ADMISSION_TIMEOUT_S,
    ) -> None:
        if limit <= 0:
            raise ValueError("host admission limit must be > 0")
        if poll_interval_s <= 0:
            raise ValueError("host admission poll interval must be > 0")
        if acquire_timeout_s is not None and acquire_timeout_s <= 0:
            raise ValueError("host admission timeout must be > 0 or None")
        self.root_dir: Path = root_dir or default_host_admission_root()
        self.namespace: str = _safe_segment(namespace)
        self.limit: int = limit
        self.poll_interval_s: float = poll_interval_s
        self.acquire_timeout_s: float | None = acquire_timeout_s
        self.namespace_dir: Path = self.root_dir / self.namespace
        self._lock_path: Path = self.namespace_dir / SLOTS_LOCK_DIR
        self._state_path: Path = self.namespace_dir / SLOTS_STATE_FILE

    async def acquire(
        self,
        *,
        label: str,
        pool_id: str,
        metadata: dict[str, object] | None = None,
        on_wait: Callable[[], None] | None = None,
    ) -> HostAdmissionLease:
        """Wait until a host slot is available and return its lease.

        Raises :class:`TimeoutError` after ``acquire_timeout_s`` so a
        permanently occupied or corrupted namespace cannot stall a run forever.
        Pass ``None`` explicitly to retain unbounded waiting.
        ``on_wait`` observes the first unsuccessful scan, once per acquisition;
        it reports a real refusal without flooding the event log on every poll.
        """
        self.namespace_dir.mkdir(parents=True, exist_ok=True)
        deadline = (
            None if self.acquire_timeout_s is None else time.monotonic() + self.acquire_timeout_s
        )
        reported_wait = False
        while True:
            remaining_s = None if deadline is None else max(0.0, deadline - time.monotonic())
            lock_timeout = (
                _LOCK_OP_TIMEOUT_S
                if remaining_s is None
                else min(_LOCK_OP_TIMEOUT_S, max(0.0, remaining_s))
            )
            cancelled = threading.Event()
            attempt_task = asyncio.ensure_future(
                asyncio.to_thread(
                    self._try_acquire_any_slot,
                    label=label,
                    pool_id=pool_id,
                    metadata=metadata or {},
                    lock_timeout_s=lock_timeout,
                    cancelled=cancelled,
                )
            )
            try:
                lease = await asyncio.shield(attempt_task)
            except asyncio.CancelledError:
                cancelled.set()
                while not attempt_task.done():
                    try:
                        await asyncio.shield(attempt_task)
                    except asyncio.CancelledError:
                        continue
                late_lease: HostAdmissionLease | None = None
                with contextlib.suppress(BaseException):
                    late_lease = attempt_task.result()
                if late_lease is not None:
                    release_task = asyncio.ensure_future(self.arelease(late_lease))
                    while not release_task.done():
                        try:
                            await asyncio.shield(release_task)
                        except asyncio.CancelledError:
                            continue
                    with contextlib.suppress(BaseException):
                        release_task.result()
                raise
            if lease is not None:
                return lease
            if not reported_wait and on_wait is not None:
                on_wait()
                reported_wait = True
            if deadline is not None:
                remaining_s = deadline - time.monotonic()
                if remaining_s <= 0:
                    raise TimeoutError(
                        "timed out waiting for a host admission slot "
                        f"in namespace {self.namespace!r} after "
                        f"{self.acquire_timeout_s:g}s"
                    )
                await asyncio.sleep(min(self.poll_interval_s, remaining_s))
            else:
                await asyncio.sleep(self.poll_interval_s)

    def release(self, lease: HostAdmissionLease) -> None:
        """Release *lease* if this process still owns its token."""
        try:
            with xflock(
                self._lock_path,
                timeout=_LOCK_OP_TIMEOUT_S,
                make_parents=False,
                on_foreign_entries="warn",
            ):
                slots = _read_slots_map(self._state_path)
                key = str(lease.slot_id)
                current = slots.get(key)
                if current is None:
                    return
                if current.get("token") != lease.token:
                    log.warning(
                        "Host admission slot token mismatch on release; leaving slot intact: %s",
                        lease.slot_dir,
                    )
                    return
                del slots[key]
                _write_slots_map(self._state_path, self.namespace, slots)
        except FileNotFoundError:
            return
        except XfLockError, OSError:
            log.warning("Failed to release host admission slot %s", lease.slot_dir, exc_info=True)

    async def arelease(self, lease: HostAdmissionLease) -> None:
        """Async wrapper around :meth:`release` that avoids blocking the event loop."""
        await asyncio.to_thread(self.release, lease)

    def record_child(
        self,
        lease: HostAdmissionLease,
        *,
        child_pid: int | None,
        external_id: str | None,
        backend: str,
    ) -> None:
        """Stamp the launched child identity onto an acquired lease."""
        try:
            with xflock(
                self._lock_path,
                timeout=_LOCK_OP_TIMEOUT_S,
                make_parents=False,
                on_foreign_entries="warn",
            ):
                slots = _read_slots_map(self._state_path)
                key = str(lease.slot_id)
                current = slots.get(key)
                if current is None or current.get("token") != lease.token:
                    return
                current["child_pid"] = child_pid
                current["child_create_time"] = process_create_time(child_pid)
                current["external_id"] = external_id
                current["backend"] = backend
                current["updated_at"] = _now()
                slots[key] = current
                _write_slots_map(self._state_path, self.namespace, slots)
        except FileNotFoundError:
            return
        except XfLockError, OSError:
            log.warning(
                "Failed to record child PID %s on host admission slot %s",
                child_pid,
                lease.slot_dir,
                exc_info=True,
            )

    async def arecord_child(
        self,
        lease: HostAdmissionLease,
        *,
        child_pid: int | None,
        external_id: str | None,
        backend: str,
    ) -> None:
        """Async wrapper around :meth:`record_child` that avoids blocking the event loop."""
        await asyncio.to_thread(
            self.record_child,
            lease,
            child_pid=child_pid,
            external_id=external_id,
            backend=backend,
        )

    def _try_acquire_any_slot(
        self,
        *,
        label: str,
        pool_id: str,
        metadata: dict[str, object],
        lock_timeout_s: float,
        cancelled: threading.Event | None = None,
    ) -> HostAdmissionLease | None:
        lease: HostAdmissionLease | None = None
        try:
            with xflock(
                self._lock_path,
                timeout=lock_timeout_s,
                make_parents=True,
                cancel_event=cancelled,
            ):
                if cancelled is not None and cancelled.is_set():
                    return None
                slots = _read_slots_map(self._state_path)
                now_epoch = time.time()
                for slot_id in range(self.limit):
                    key = str(slot_id)
                    existing = slots.get(key)
                    if existing is not None and not _is_slot_reclaimable(
                        existing, now_epoch=now_epoch
                    ):
                        continue
                    if cancelled is not None and cancelled.is_set():
                        return None
                    scope = current_owner_scope()
                    token = uuid.uuid4().hex
                    now_iso = _now()
                    slots[key] = {
                        "schema": SLOTS_SCHEMA,
                        "namespace": self.namespace,
                        "slot_id": slot_id,
                        "limit": self.limit,
                        "token": token,
                        "label": label,
                        "pool_id": pool_id,
                        "owner_host": scope.host,
                        "owner_boot_id": scope.boot_id,
                        "owner_pidns": scope.pidns,
                        "owner_pid": os.getpid(),
                        "owner_create_time": current_process_create_time(),
                        "child_pid": None,
                        "child_create_time": None,
                        "external_id": None,
                        "backend": None,
                        "acquired_at": now_iso,
                        "acquired_epoch": now_epoch,
                        "updated_at": now_iso,
                        "metadata": metadata,
                    }
                    _write_slots_map(self._state_path, self.namespace, slots)
                    lease = HostAdmissionLease(
                        namespace=self.namespace,
                        slot_id=slot_id,
                        slot_dir=self.namespace_dir / f"slot-{slot_id}",
                        token=token,
                        label=label,
                        limit=self.limit,
                        acquired_at=now_epoch,
                    )
                    break
            return lease
        except LockTimeoutError, LockCancelledError:
            return None
        except ForeignEntriesLeftoverError as exc:
            log.warning(
                "Host admission lock %s released with foreign entries remaining (%s); "
                "remove them before the next slot operation",
                self._lock_path,
                ", ".join(exc.entries),
            )
            return lease
        except (XfLockError, OSError) as exc:
            if lease is not None:
                # Best-effort token-bound rollback so fail-open callers do not leak a committed slot.
                self.release(lease)
            if isinstance(exc, XfLockError):
                kind = "lost" if isinstance(exc, LockLostError) else "error"
                msg = (
                    f"Host admission lock {kind} while acquiring slot in {self.namespace!r}: {exc}"
                )
                raise OSError(msg) from exc
            raise


def list_host_admission_slots(
    *,
    root_dir: Path | None = None,
    namespace: str = DEFAULT_HOST_ADMISSION_NAMESPACE,
) -> list[HostAdmissionSlotSnapshot]:
    """Return the current disk-backed host admission slot leases.

    This is intentionally read-only. Stale lease reclamation remains in the
    admission gate, so inspection cannot change launch behavior.
    """
    root = root_dir or default_host_admission_root()
    safe_namespace = _safe_segment(namespace)
    namespace_dir = root / safe_namespace
    state_path = namespace_dir / SLOTS_STATE_FILE
    if not state_path.exists():
        return []

    try:
        slots = _read_slots_map(state_path)
    except OSError as exc:
        log.warning("Failed to read host admission state %s: %s", state_path, exc)
        return []

    now_epoch = time.time()
    snapshots: list[HostAdmissionSlotSnapshot] = []
    for key in sorted(slots, key=lambda k: (_int_or_none(k) is None, _int_or_none(k) or 0, k)):
        payload = slots[key]
        slot_id = _int_or_none(payload.get("slot_id"))
        if slot_id is None:
            slot_id = _int_or_none(key)
        slot_id = slot_id if slot_id is not None else -1
        owner_pid = _int_or_none(payload.get("owner_pid"))
        child_pid = _int_or_none(payload.get("child_pid"))
        owner_state, child_state = _probe_slot_states(payload)
        acquired_epoch = _float_or_none(payload.get("acquired_epoch"))
        age_s = max(0.0, now_epoch - acquired_epoch) if acquired_epoch is not None else 0.0
        snapshots.append(
            HostAdmissionSlotSnapshot(
                namespace=str(payload.get("namespace") or safe_namespace),
                slot_id=slot_id,
                slot_dir=namespace_dir / f"slot-{slot_id}",
                label=str(payload.get("label") or ""),
                pool_id=str(payload.get("pool_id") or ""),
                limit=_int_or_none(payload.get("limit")),
                owner_pid=owner_pid,
                child_pid=child_pid,
                owner_alive=owner_state == "alive",
                child_alive=child_state == "alive",
                age_s=age_s,
                acquired_at=payload.get("acquired_at"),
                updated_at=payload.get("updated_at"),
                owner_state=owner_state,
                child_state=child_state,
            )
        )
    return snapshots


def _probe_slot_states(payload: Mapping[str, object]) -> tuple[LivenessState, LivenessState]:
    host = _str_or_none(payload.get("owner_host"))
    if host is None:
        return "unknown", "unknown"
    boot_id = _str_or_none(payload.get("owner_boot_id"))
    pidns = _str_or_none(payload.get("owner_pidns"))
    owner_pid = _int_or_none(payload.get("owner_pid"))
    owner_state: LivenessState = (
        "unknown"
        if owner_pid is None
        else probe_owner_liveness(
            host=host,
            pid=owner_pid,
            boot_id=boot_id,
            pidns=pidns,
            create_time=_float_or_none(payload.get("owner_create_time")),
            treat_prior_boot_as_dead=True,
        )
    )
    child_pid = _int_or_none(payload.get("child_pid"))
    if child_pid is None:
        child_state: LivenessState = "unknown" if owner_state == "unknown" else "dead"
    else:
        child_state = probe_owner_liveness(
            host=host,
            pid=child_pid,
            boot_id=boot_id,
            pidns=pidns,
            create_time=_float_or_none(payload.get("child_create_time")),
            treat_prior_boot_as_dead=True,
        )
    return owner_state, child_state


def _is_slot_reclaimable(payload: Mapping[str, object], *, now_epoch: float) -> bool:
    owner_state, child_state = _probe_slot_states(payload)
    if owner_state != "dead" or child_state != "dead":
        return False
    # If the owner died before record_child ran, wait UNRECORDED_LEASE_GRACE_S
    # so a child spawned right before the crash is not double-booked.
    if _int_or_none(payload.get("child_pid")) is None:
        acquired_epoch = _float_or_none(payload.get("acquired_epoch"))
        if acquired_epoch is None or (now_epoch - acquired_epoch) < UNRECORDED_LEASE_GRACE_S:
            return False
    return True


def _read_slots_map(state_path: Path) -> dict[str, dict[str, object]]:
    try:
        text = state_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        raw = cast(object, json.loads(text))
    except json.JSONDecodeError as exc:
        msg = f"Corrupt host admission state file: {state_path}"
        raise OSError(msg) from exc
    if not isinstance(raw, dict):
        msg = f"Invalid host admission state file shape: {state_path}"
        raise OSError(msg)
    raw_slots = cast("dict[object, object]", raw).get("slots")
    if not isinstance(raw_slots, dict):
        msg = f"Invalid host admission slots table: {state_path}"
        raise OSError(msg)
    out: dict[str, dict[str, object]] = {}
    for key, val in cast("dict[object, object]", raw_slots).items():
        if isinstance(val, dict):
            out[str(key)] = {str(k): v for k, v in cast("dict[object, object]", val).items()}
    return out


def _write_slots_map(
    state_path: Path, namespace: str, slots: Mapping[str, Mapping[str, object]]
) -> None:
    payload = {
        "schema": SLOTS_SCHEMA,
        "namespace": namespace,
        "slots": slots,
    }
    atomic_write_text(
        state_path,
        json.dumps(payload, indent=2, sort_keys=True),
        make_parents=True,
    )


def _int_or_none(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if not isinstance(value, str):
        return None
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def _float_or_none(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if not isinstance(value, str):
        return None
    try:
        return float(value)
    except TypeError, ValueError:
        return None


def _str_or_none(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _safe_segment(value: str) -> str:
    clean = "".join(c if c.isalnum() or c in "-_." else "-" for c in value.strip())
    clean = clean.strip(".-")
    return clean or DEFAULT_HOST_ADMISSION_NAMESPACE
