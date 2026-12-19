"""Disk-backed host admission control for local RunPool launches.

Each RunPool still owns its own per-run status, events, and process lifecycle.
This module only gates local subprocess admission across independent RunPool
parents on the same host. The lock primitive is directory creation: ``mkdir`` is
atomic across processes on normal local filesystems, so no daemon or RPC service
is needed.

Slot release and stale-slot reclamation use symlink-refusing, token-verified
atomic renames and single-reclaimer ``.slot-<id>.stale-<token>/dir`` tombstones
so concurrent reclaimers or evicted holders can never delete a successor's slot,
and :meth:`HostAdmissionGate.record_child` pins updates to the existing slot
directory descriptor so displaced holders can neither overwrite a successor's
lease nor resurrect a released slot.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import math
import os
import re
import secrets
import stat
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from strif import atomic_output_file

from metaproc.io._lock_fs import (
    O_CLOEXEC,
    O_DIRECTORY,
    O_NOFOLLOW,
    PINNED_DIR_HANDLES,
    QUARANTINE_PAYLOAD_DIR,
    WIN_PERMISSION_RETRY_POLL_S,
    WIN_PERMISSION_RETRY_S,
    is_transient_win_permission_error,
    probe_fs_now,
    prune_expired_sidecars,
    quarantine_dir_atomically,
    remove_dir_tree_safely,
    retry_on_win_permission,
)
from metaproc.io.process_liveness import (
    current_process_identity,
    parse_float,
    parse_pid,
    probe_process_liveness,
    process_create_time,
    process_start_ticks,
)

log = logging.getLogger(__name__)

DEFAULT_HOST_ADMISSION_NAMESPACE = "local-agents"
DEFAULT_HOST_ADMISSION_TIMEOUT_S = 300.0
EMPTY_SLOT_GRACE_S = 30.0
UNRECORDED_LEASE_GRACE_S = 120.0
SLOT_QUARANTINE_RETENTION_S = 300.0
_CONTENTION_PRUNE_INTERVAL_S = 1.0

_LEASE_FILE_NAME = "lease.json"
_LEASE_INIT_SENTINEL = ".lease.init"
_MAX_LEASE_FILE_BYTES = 262_144
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DETACHED_SLOT_ALLOWED_SUBDIRS: frozenset[str] = frozenset()
_SIDECAR_SLOT_ALLOWED_SUBDIRS = frozenset({QUARANTINE_PAYLOAD_DIR})

_PINNED_DIR_HANDLES = PINNED_DIR_HANDLES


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
    dev: int | None = None
    ino: int | None = None

    @property
    def lease_file(self) -> Path:
        return self.slot_dir / _LEASE_FILE_NAME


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
    owner_alive: bool | None
    child_alive: bool | None
    age_s: float
    acquired_at: object
    updated_at: object
    unreadable_detail: str | None = None

    @property
    def status(self) -> str:
        """Return the slot's state as the admission gate sees it.

        - ``alive``: the owner or the recorded child is running.
        - ``unknown``: neither is proven alive, but at least one cannot be proven
          dead (another host or machine, another PID or time namespace, an earlier
          boot that cannot be proven, a foreign ``/proc``, or a malformed PID). The
          gate never reclaims such a slot.
        - ``unreadable``: the slot's record cannot be read safely. The gate never
          reclaims such a slot either.
        - ``stale``: both are proven dead; the next acquisition reclaims the slot.
        """
        if self.unreadable_detail is not None:
            return "unreadable"
        if self.owner_alive is True or self.child_alive is True:
            return "alive"
        if self.owner_alive is None or self.child_alive is None:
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
            "unreadable_detail": self.unreadable_detail,
            "age_s": self.age_s,
            "acquired_at": self.acquired_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class _SlotInspection:
    """Non-symlink-following inspection of a host admission slot directory."""

    kind: Literal["absent", "valid", "symlink", "non_dir", "unexpected"]
    dev: int = 0
    ino: int = 0
    mtime: float = 0.0
    mtime_ns: int = 0
    payload: dict[str, object] | None = None
    detail: str = ""

    @property
    def safe_token(self) -> str | None:
        if self.payload is None:
            return None
        raw = self.payload.get("token")
        if isinstance(raw, str) and _SAFE_TOKEN_RE.fullmatch(raw):
            return raw
        return None


def _parse_json_mapping(raw: bytes) -> dict[str, object] | None:
    try:
        decoded = cast(object, json.loads(raw.decode("utf-8")))
    except UnicodeDecodeError, json.JSONDecodeError:
        return None
    if not isinstance(decoded, dict):
        return None
    return {str(key): value for key, value in cast("dict[object, object]", decoded).items()}


def _read_lease_from_fd(dir_fd: int) -> tuple[bool, dict[str, object] | None, bool, str]:
    """Read ``lease.json`` from a pinned slot handle.

    Returns ``(ok, payload, vanished, detail)``. ``ok=False`` indicates an
    unreadable, symlinked (``ELOOP``), or non-regular lease file that must fail
    closed as ``unexpected`` rather than appearing empty; ``vanished=True``
    means the file was absent or became stale (``ESTALE``) while reading.
    """
    try:
        fd = os.open(_LEASE_FILE_NAME, os.O_RDONLY | O_NOFOLLOW | O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        return True, None, True, ""
    except OSError as exc:
        if exc.errno == errno.ESTALE:
            return True, None, True, ""
        return False, None, False, f"cannot open {_LEASE_FILE_NAME!r}: {exc}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False, None, False, f"{_LEASE_FILE_NAME!r} is not a regular file"
        if st.st_size > _MAX_LEASE_FILE_BYTES:
            return False, None, False, f"{_LEASE_FILE_NAME!r} exceeds max size"
        chunks: list[bytes] = []
        remaining = _MAX_LEASE_FILE_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > _MAX_LEASE_FILE_BYTES:
            return False, None, False, f"{_LEASE_FILE_NAME!r} exceeds max size"
        return True, _parse_json_mapping(raw), False, ""
    except OSError as exc:
        if exc.errno == errno.ESTALE:
            return True, None, True, ""
        return False, None, False, f"cannot read {_LEASE_FILE_NAME!r}: {exc}"
    finally:
        os.close(fd)


def _dir_handle_matches_live_slot(slot_dir: Path, dir_fd: int, fst: os.stat_result) -> bool:
    """Return True only if *dir_fd* is still linked and *slot_dir* still names its inode."""
    try:
        post_fst = os.fstat(dir_fd)
    except OSError:
        return False
    if post_fst.st_nlink == 0:
        return False
    try:
        live_st = os.lstat(slot_dir)
    except OSError:
        return False
    return stat.S_ISDIR(live_st.st_mode) and (live_st.st_dev, live_st.st_ino) == (
        fst.st_dev,
        fst.st_ino,
    )


def _write_lease_in_dir_fd(
    dir_fd: int,
    slot_dir: Path,
    expected_dev: int,
    expected_ino: int,
    payload: Mapping[str, object],
) -> bool:
    """Atomically replace ``lease.json`` inside a pinned slot directory handle.

    Returns ``True`` when the replacement committed while ``slot_dir`` still
    pointed at ``(expected_dev, expected_ino)``, or ``False`` if the slot was
    detached/replaced before commit.
    """
    encoded = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    tmp_name = f".{_LEASE_FILE_NAME}.tmp.{secrets.token_hex(8)}"
    tmp_fd = os.open(
        tmp_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW | O_CLOEXEC,
        0o644,
        dir_fd=dir_fd,
    )
    committed = False
    try:
        view = memoryview(encoded)
        written = 0
        while written < len(view):
            n = os.write(tmp_fd, view[written:])
            if n <= 0:
                raise OSError("short write while staging host admission lease")
            written += n
        os.close(tmp_fd)
        tmp_fd = -1

        try:
            current_st = os.lstat(slot_dir)
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(current_st.st_mode) or (current_st.st_dev, current_st.st_ino) != (
            expected_dev,
            expected_ino,
        ):
            return False

        os.rename(tmp_name, _LEASE_FILE_NAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        committed = True
        return True
    finally:
        if tmp_fd >= 0:
            os.close(tmp_fd)
        if not committed:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)


def _inspect_slot_dir(slot_dir: Path) -> _SlotInspection:
    try:
        st = os.lstat(slot_dir)
    except FileNotFoundError:
        return _SlotInspection(kind="absent")
    except OSError as exc:
        if exc.errno == errno.ESTALE:
            return _SlotInspection(kind="absent")
        return _SlotInspection(kind="unexpected", detail=str(exc))

    if stat.S_ISLNK(st.st_mode):
        return _SlotInspection(kind="symlink", detail="slot path is a symlink")
    if not stat.S_ISDIR(st.st_mode):
        return _SlotInspection(kind="non_dir", detail="slot path is not a directory")

    if not _PINNED_DIR_HANDLES:  # pragma: no cover - Windows fallback
        return _inspect_slot_dir_by_path(slot_dir, st)

    try:
        dir_fd = os.open(slot_dir, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
    except FileNotFoundError:
        return _SlotInspection(kind="absent")
    except NotADirectoryError:
        return _SlotInspection(kind="non_dir", detail="slot path is not a directory")
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return _SlotInspection(kind="symlink", detail="slot path is a symlink")
        if exc.errno == errno.ESTALE:
            return _SlotInspection(kind="absent")
        return _SlotInspection(kind="unexpected", detail=str(exc))

    mutated = False
    saw_lease_file = False
    try:
        fst = os.fstat(dir_fd)
        with os.scandir(dir_fd) as entries:
            for entry in entries:
                try:
                    child_st = os.stat(entry.name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    mutated = True
                    continue
                if stat.S_ISLNK(child_st.st_mode) or not stat.S_ISREG(child_st.st_mode):
                    return _SlotInspection(
                        kind="unexpected",
                        dev=fst.st_dev,
                        ino=fst.st_ino,
                        mtime=fst.st_mtime,
                        mtime_ns=fst.st_mtime_ns,
                        detail=f"slot directory contains unexpected entry {entry.name!r}",
                    )
                if entry.name == _LEASE_FILE_NAME:
                    saw_lease_file = True

        ok, payload, lease_vanished, detail = _read_lease_from_fd(dir_fd)
        if not ok:
            return _SlotInspection(
                kind="unexpected",
                dev=fst.st_dev,
                ino=fst.st_ino,
                mtime=fst.st_mtime,
                mtime_ns=fst.st_mtime_ns,
                detail=detail,
            )
        if saw_lease_file and lease_vanished:
            mutated = True

        # Reject snapshots from a detached, unlinked, or replaced slot handle.
        if not _dir_handle_matches_live_slot(slot_dir, dir_fd, fst):
            return _SlotInspection(kind="absent")
        if mutated and payload is None:
            return _SlotInspection(kind="absent")

        return _SlotInspection(
            kind="valid",
            dev=fst.st_dev,
            ino=fst.st_ino,
            mtime=fst.st_mtime,
            mtime_ns=fst.st_mtime_ns,
            payload=payload,
        )
    except FileNotFoundError:
        return _SlotInspection(kind="absent")
    except OSError as exc:
        if exc.errno == errno.ESTALE:
            return _SlotInspection(kind="absent")
        return _SlotInspection(kind="unexpected", detail=str(exc))
    finally:
        os.close(dir_fd)


def _inspect_slot_dir_by_path(  # pragma: no cover - Windows fallback
    slot_dir: Path, st: os.stat_result
) -> _SlotInspection:
    try:
        with os.scandir(slot_dir) as entries:
            for entry in entries:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    return _SlotInspection(
                        kind="unexpected",
                        dev=st.st_dev,
                        ino=st.st_ino,
                        mtime=st.st_mtime,
                        mtime_ns=st.st_mtime_ns,
                        detail=f"slot directory contains unexpected entry {entry.name!r}",
                    )
        payload = _read_lease_file(slot_dir / _LEASE_FILE_NAME)
        live_st = os.lstat(slot_dir)
        if not stat.S_ISDIR(live_st.st_mode):
            return _SlotInspection(kind="absent")
        if st.st_ino != 0 and (live_st.st_dev, live_st.st_ino) != (st.st_dev, st.st_ino):
            return _SlotInspection(kind="absent")
        return _SlotInspection(
            kind="valid",
            dev=st.st_dev,
            ino=st.st_ino,
            mtime=st.st_mtime,
            mtime_ns=st.st_mtime_ns,
            payload=payload,
        )
    except FileNotFoundError:
        return _SlotInspection(kind="absent")
    except OSError as exc:
        return _SlotInspection(kind="unexpected", detail=str(exc))


def _remove_detached_slot_dir(detached: Path) -> None:
    """Safely remove a detached slot directory containing only direct regular files."""
    remove_dir_tree_safely(detached, allowed_subdirs=_DETACHED_SLOT_ALLOWED_SUBDIRS)


def _slot_quarantine_path(slot_dir: Path, inspection: _SlotInspection) -> Path:
    token = inspection.safe_token
    if token is not None:
        return slot_dir.parent / f".{slot_dir.name}.stale-{token}"
    return slot_dir.parent / (
        f".{slot_dir.name}.stale-legacy-{inspection.dev}-{inspection.ino}-{inspection.mtime_ns}"
    )


def _prune_expired_slot_quarantines(
    namespace_dir: Path,
    *,
    now: float | None = None,
    retention_s: float = SLOT_QUARANTINE_RETENTION_S,
) -> None:
    """Best-effort prune expired ``.slot-*.stale-*`` and ``.slot-*.released-*`` sidecars."""
    fs_now = probe_fs_now(namespace_dir) if now is None else now
    prune_expired_sidecars(
        namespace_dir,
        match_name=lambda name: (
            name.startswith(".slot-") and (".stale-" in name or ".released-" in name)
        ),
        fs_now=fs_now,
        retention_s=retention_s,
        allowed_subdirs=_SIDECAR_SLOT_ALLOWED_SUBDIRS,
    )


def _quarantine_slot_dir(slot_dir: Path, inspection: _SlotInspection) -> bool:
    """Atomically quarantine a stale slot directory using single-reclaimer ``mkdir`` election."""
    quarantine_wrapper = _slot_quarantine_path(slot_dir, inspection)
    return quarantine_dir_atomically(
        slot_dir,
        quarantine_wrapper,
        expected_dev=inspection.dev,
        expected_ino=inspection.ino,
    )


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _slot_process_liveness(
    payload: Mapping[str, object],
    *,
    pid_key: str,
    create_time_key: str,
) -> bool | None:
    """Probe a slot's recorded owner or child process with the scoped liveness rule.

    Current slot leases (which carry ``owner_host``) require the strict scope of
    :func:`~metaproc.io.process_liveness.owner_scope` (host, machine id, boot id,
    Linux PID and time namespaces) so missing scope metadata fails closed, except
    that a lease from an earlier boot of this machine is proven dead. The child is
    judged in its owner's scope, since the owner spawns it in its own namespaces.
    Legacy pre-scoping v1 payloads without ``owner_host`` (metaproc v0.7.0) retain
    lenient local probing for backward compatibility.

    Unlike the orchestrator lease, a slot has no heartbeat, so the earlier-boot
    verdict cannot be cross-checked against fresh evidence of life: the record is
    written only at acquisition and when a child is recorded, so a slot held for hours
    by a live owner is as old as one left by a dead boot. Slots therefore rely on the
    rule's assumption that machines sharing a slot directory do not share both a host
    name and a machine id.

    A PID that is not a positive integer is unknown (``None``), never dead, in
    every scope. A missing ``child_pid`` means no child has been recorded yet.
    """
    raw_pid = payload.get(pid_key)
    if raw_pid is None and pid_key == "child_pid":
        return False

    has_scope = "owner_host" in payload
    start_ticks_key = f"{pid_key.removesuffix('_pid')}_start_ticks"
    return probe_process_liveness(
        pid=parse_pid(raw_pid) if isinstance(raw_pid, int) else None,
        host=_text_or_none(payload.get("owner_host")),
        machine_id=_text_or_none(payload.get("owner_machine_id")),
        boot_id=_text_or_none(payload.get("owner_boot_id")),
        pidns=_text_or_none(payload.get("owner_pidns")),
        timens=_text_or_none(payload.get("owner_timens")),
        create_time=parse_float(payload.get(create_time_key)),
        start_ticks=payload.get(start_ticks_key),
        require_host=has_scope,
        require_boot_id=has_scope,
        require_pidns=has_scope,
    )


class HostAdmissionGate:
    """A tiny disk-backed semaphore shared by local RunPool processes."""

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
        self._last_contention_prune_mono: float | None = None

    def _quarantine_retention_s(self) -> float:
        timeout_s = max(
            0.0,
            self.acquire_timeout_s
            if self.acquire_timeout_s is not None
            else DEFAULT_HOST_ADMISSION_TIMEOUT_S,
        )
        return max(SLOT_QUARANTINE_RETENTION_S, timeout_s + SLOT_QUARANTINE_RETENTION_S)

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
        probe_fs_time = probe_fs_now(self.namespace_dir)
        probe_mono = time.monotonic()
        deadline = None if self.acquire_timeout_s is None else probe_mono + self.acquire_timeout_s
        reported_wait = False
        # Each slot that cannot be reclaimed safely is logged once per acquisition,
        # not on every poll.
        refusals_logged: set[Path] = set()
        while True:
            fs_now = probe_fs_time + (time.monotonic() - probe_mono)
            for slot_id in range(self.limit):
                lease = self._try_acquire_slot(
                    slot_id,
                    label=label,
                    pool_id=pool_id,
                    metadata=metadata or {},
                    fs_now=fs_now,
                    deadline=deadline,
                    refusals_logged=refusals_logged,
                )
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
        """Release *lease* by token-verified atomic rename if still owned."""
        win_deadline = time.monotonic() + WIN_PERMISSION_RETRY_S
        while True:
            inspection = _inspect_slot_dir(lease.slot_dir)
            if inspection.kind == "absent":
                return
            if inspection.kind != "valid":
                log.warning(
                    "Refusing to release host admission slot %s (%s)",
                    lease.slot_dir,
                    inspection.detail,
                )
                return
            if (
                lease.dev is not None
                and lease.ino is not None
                and (inspection.dev, inspection.ino) != (lease.dev, lease.ino)
            ):
                log.warning(
                    "Host admission slot inode changed on release; leaving slot intact: %s",
                    lease.slot_dir,
                )
                return
            if inspection.payload is None or inspection.payload.get("token") != lease.token:
                log.warning(
                    "Host admission slot token mismatch on release; leaving slot intact: %s",
                    lease.slot_dir,
                )
                return

            suffix = lease.token if _SAFE_TOKEN_RE.fullmatch(lease.token) else secrets.token_hex(8)
            detached = lease.slot_dir.parent / f".{lease.slot_dir.name}.released-{suffix}"

            try:
                os.rename(lease.slot_dir, detached)
            except FileNotFoundError, FileExistsError:
                return
            except PermissionError as exc:
                if is_transient_win_permission_error(exc):
                    remaining = win_deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(WIN_PERMISSION_RETRY_POLL_S, remaining))
                        continue
                log.warning(
                    "Failed to release host admission slot %s", lease.slot_dir, exc_info=True
                )
                return
            except OSError as exc:
                if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                    return
                log.warning(
                    "Failed to release host admission slot %s", lease.slot_dir, exc_info=True
                )
                return

            try:
                _remove_detached_slot_dir(detached)
            except OSError:
                log.warning(
                    "Failed to remove detached host admission slot %s", detached, exc_info=True
                )
            return

    def record_child(
        self,
        lease: HostAdmissionLease,
        *,
        child_pid: int | None,
        external_id: str | None,
        backend: str,
    ) -> None:
        """Stamp the launched child identity onto an existing owned slot without resurrecting it."""
        if _PINNED_DIR_HANDLES:
            try:
                dir_fd = os.open(
                    lease.slot_dir,
                    os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC,
                )
            except FileNotFoundError, NotADirectoryError:
                return
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    log.warning(
                        "Refusing to record child on symlinked host slot %s", lease.slot_dir
                    )
                    return
                if exc.errno == errno.ESTALE:
                    return
                raise
            try:
                fst = os.fstat(dir_fd)
                if (
                    lease.dev is not None
                    and lease.ino is not None
                    and (fst.st_dev, fst.st_ino) != (lease.dev, lease.ino)
                ):
                    return
                ok, current, _vanished, _detail = _read_lease_from_fd(dir_fd)
                if not ok or current is None or current.get("token") != lease.token:
                    return
                current["child_pid"] = child_pid
                current["child_create_time"] = _process_create_time(child_pid)
                current["child_start_ticks"] = process_start_ticks(child_pid)
                current["external_id"] = external_id
                current["backend"] = backend
                current["updated_at"] = _now()
                with contextlib.suppress(FileNotFoundError):
                    _write_lease_in_dir_fd(dir_fd, lease.slot_dir, fst.st_dev, fst.st_ino, current)
            finally:
                os.close(dir_fd)
            return

        # Platform fallback without dir_fd support (Windows).
        inspection = _inspect_slot_dir(lease.slot_dir)
        if inspection.kind != "valid" or inspection.payload is None:
            return
        if (
            lease.dev is not None
            and lease.ino is not None
            and (inspection.dev, inspection.ino) != (lease.dev, lease.ino)
        ):
            return
        if inspection.payload.get("token") != lease.token:
            return
        current = dict(inspection.payload)
        current["child_pid"] = child_pid
        current["child_create_time"] = _process_create_time(child_pid)
        current["child_start_ticks"] = process_start_ticks(child_pid)
        current["external_id"] = external_id
        current["backend"] = backend
        current["updated_at"] = _now()
        with contextlib.suppress(FileNotFoundError):
            self._write_lease(lease.lease_file, current)

    def _try_acquire_slot(
        self,
        slot_id: int,
        *,
        label: str,
        pool_id: str,
        metadata: dict[str, object],
        fs_now: float | None = None,
        deadline: float | None = None,
        refusals_logged: set[Path] | None = None,
    ) -> HostAdmissionLease | None:
        slot_dir = self.namespace_dir / f"slot-{slot_id}"
        try:
            retry_on_win_permission(lambda: os.mkdir(slot_dir), deadline=deadline)
        except FileExistsError:
            current_fs_now = probe_fs_now(self.namespace_dir) if fs_now is None else fs_now
            if not self._reclaim_if_stale(
                slot_dir, fs_now=current_fs_now, refusals_logged=refusals_logged
            ):
                return None
            try:
                retry_on_win_permission(lambda: os.mkdir(slot_dir), deadline=deadline)
            except FileExistsError:
                return None
            except PermissionError as exc:
                if is_transient_win_permission_error(exc):
                    return None
                raise
        except PermissionError as exc:
            if is_transient_win_permission_error(exc):
                return None
            raise

        dir_fd = -1
        slot_stat: os.stat_result | None = None
        claimed_init = False
        try:
            if _PINNED_DIR_HANDLES:
                try:
                    dir_fd = os.open(
                        slot_dir,
                        os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC,
                    )
                except FileNotFoundError, NotADirectoryError:
                    return None
                except OSError as exc:
                    if exc.errno in {errno.ELOOP, errno.ESTALE}:
                        return None
                    raise
                slot_stat = os.fstat(dir_fd)
                # Exclusive create-only init sentinel guarantees at most one
                # creator can initialize this slot inode even if a stalled
                # creator shares slot_dir with a successor.
                try:
                    init_fd = os.open(
                        _LEASE_INIT_SENTINEL,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW | O_CLOEXEC,
                        0o600,
                        dir_fd=dir_fd,
                    )
                except FileExistsError, FileNotFoundError:
                    return None
                except OSError as exc:
                    if exc.errno == errno.ESTALE:
                        return None
                    raise
                os.close(init_fd)
                claimed_init = True
            else:
                try:
                    slot_stat = os.lstat(slot_dir)
                except FileNotFoundError:
                    return None
                if not stat.S_ISDIR(slot_stat.st_mode):
                    return None
                try:
                    with (slot_dir / _LEASE_INIT_SENTINEL).open("x", encoding="utf-8"):
                        pass
                except FileExistsError, FileNotFoundError:
                    return None
                claimed_init = True

            token = uuid.uuid4().hex
            ident = current_process_identity()
            lease = HostAdmissionLease(
                namespace=self.namespace,
                slot_id=slot_id,
                slot_dir=slot_dir,
                token=token,
                label=label,
                limit=self.limit,
                acquired_at=time.time(),
                dev=slot_stat.st_dev,
                ino=slot_stat.st_ino,
            )
            payload: dict[str, object] = {
                "schema": "metaproc.runpool.host-admission/v1",
                "namespace": self.namespace,
                "slot_id": slot_id,
                "limit": self.limit,
                "token": token,
                "label": label,
                "pool_id": pool_id,
                "owner_host": ident.host,
                "owner_machine_id": ident.machine_id,
                "owner_boot_id": ident.boot_id,
                "owner_pidns": ident.pidns,
                "owner_pid": ident.pid,
                "owner_create_time": ident.create_time,
                "owner_start_ticks": ident.start_ticks,
                "owner_timens": ident.timens,
                "child_pid": None,
                "child_create_time": None,
                "child_start_ticks": None,
                "external_id": None,
                "backend": None,
                "acquired_at": _now(),
                "updated_at": _now(),
                "metadata": metadata,
            }

            if _PINNED_DIR_HANDLES:
                try:
                    committed = _write_lease_in_dir_fd(
                        dir_fd, slot_dir, slot_stat.st_dev, slot_stat.st_ino, payload
                    )
                except FileNotFoundError:
                    return None
                if not committed or not _dir_handle_matches_live_slot(slot_dir, dir_fd, slot_stat):
                    return None
            else:
                self._write_lease(slot_dir / _LEASE_FILE_NAME, payload)
                try:
                    live_st = os.lstat(slot_dir)
                except FileNotFoundError:
                    return None
                if not stat.S_ISDIR(live_st.st_mode) or (
                    slot_stat.st_ino != 0
                    and (live_st.st_dev, live_st.st_ino) != (slot_stat.st_dev, slot_stat.st_ino)
                ):
                    return None
        except BaseException:
            if slot_stat is not None and claimed_init:
                self._cleanup_failed_slot_init(slot_dir, slot_stat.st_dev, slot_stat.st_ino)
            elif not claimed_init:
                with contextlib.suppress(OSError):
                    if (
                        not slot_dir.is_symlink()
                        and not (slot_dir / _LEASE_INIT_SENTINEL).exists()
                        and not (slot_dir / _LEASE_FILE_NAME).exists()
                    ):
                        os.rmdir(slot_dir)
            raise
        finally:
            if dir_fd >= 0:
                os.close(dir_fd)

        prune_fs_now = slot_stat.st_mtime if fs_now is None else fs_now
        _prune_expired_slot_quarantines(
            self.namespace_dir,
            now=prune_fs_now,
            retention_s=self._quarantine_retention_s(),
        )
        return lease

    def _cleanup_failed_slot_init(self, slot_dir: Path, dev: int, ino: int) -> None:
        inspection = _inspect_slot_dir(slot_dir)
        if inspection.kind != "valid" or (inspection.dev, inspection.ino) != (dev, ino):
            return
        detached = slot_dir.parent / f".{slot_dir.name}.released-{secrets.token_hex(8)}"
        with contextlib.suppress(OSError):
            retry_on_win_permission(lambda: os.rename(slot_dir, detached))
            _remove_detached_slot_dir(detached)

    def _quarantine_or_prune_expired(
        self,
        slot_dir: Path,
        inspection: _SlotInspection,
        *,
        fs_now: float,
    ) -> bool:
        if _quarantine_slot_dir(slot_dir, inspection):
            return True
        now_mono = time.monotonic()
        if (
            self._last_contention_prune_mono is None
            or (now_mono - self._last_contention_prune_mono) >= _CONTENTION_PRUNE_INTERVAL_S
        ):
            _prune_expired_slot_quarantines(
                self.namespace_dir,
                now=fs_now,
                retention_s=self._quarantine_retention_s(),
            )
            self._last_contention_prune_mono = now_mono
            return _quarantine_slot_dir(slot_dir, inspection)
        return False

    def _reclaim_if_stale(
        self,
        slot_dir: Path,
        *,
        fs_now: float | None = None,
        refusals_logged: set[Path] | None = None,
    ) -> bool:
        inspection = _inspect_slot_dir(slot_dir)
        if inspection.kind == "absent":
            return True
        if inspection.kind != "valid":
            if refusals_logged is None or slot_dir not in refusals_logged:
                log.warning(
                    "Refusing to reclaim host admission slot %s (%s); "
                    "`metaproc pool host-slots` lists it as unreadable",
                    slot_dir,
                    inspection.detail,
                )
                if refusals_logged is not None:
                    refusals_logged.add(slot_dir)
            return False

        current_fs_now = probe_fs_now(self.namespace_dir) if fs_now is None else fs_now
        age_s = max(0.0, current_fs_now - inspection.mtime)
        payload = inspection.payload
        if payload is None:
            if age_s < EMPTY_SLOT_GRACE_S:
                return False
            return self._quarantine_or_prune_expired(slot_dir, inspection, fs_now=current_fs_now)

        if payload.get("child_pid") is None and age_s < UNRECORDED_LEASE_GRACE_S:
            return False

        owner_liveness = _slot_process_liveness(
            payload, pid_key="owner_pid", create_time_key="owner_create_time"
        )
        child_liveness = _slot_process_liveness(
            payload, pid_key="child_pid", create_time_key="child_create_time"
        )
        # Fail closed on True (alive / AccessDenied) or None (remote/unknown scope).
        if owner_liveness is not False or child_liveness is not False:
            return False
        return self._quarantine_or_prune_expired(slot_dir, inspection, fs_now=current_fs_now)

    def _read_lease(self, lease_file: Path) -> dict[str, object] | None:
        return _read_lease_file(lease_file)

    def _write_lease(self, lease_file: Path, payload: Mapping[str, object]) -> None:
        with atomic_output_file(lease_file, make_parents=False) as tmp:
            _ = Path(tmp).write_text(
                json.dumps(payload, indent=2, sort_keys=True),
                encoding="utf-8",
            )


def _process_create_time(pid: int | None) -> float | None:
    return process_create_time(pid)


def list_host_admission_slots(
    *,
    root_dir: Path | None = None,
    namespace: str = DEFAULT_HOST_ADMISSION_NAMESPACE,
) -> list[HostAdmissionSlotSnapshot]:
    """Return the current disk-backed host admission slot leases.

    This is intentionally read-only. Stale lease reclamation remains in the
    admission gate, so inspection cannot change launch behavior. Hidden
    ``.slot-*`` quarantine tombstones are ignored. A ``slot-*`` entry the gate
    cannot read safely (a symlink, a non-directory, an unexpected entry, or an
    unreadable lease) is listed with status ``unreadable``, because it blocks
    its slot until an operator removes it.
    """
    root = root_dir or default_host_admission_root()
    safe_namespace = _safe_segment(namespace)
    namespace_dir = root / safe_namespace
    if not namespace_dir.exists():
        return []

    snapshots: list[HostAdmissionSlotSnapshot] = []
    for slot_dir in sorted(namespace_dir.glob("slot-*")):
        inspection = _inspect_slot_dir(slot_dir)
        if inspection.kind == "absent":
            continue
        age_s = max(0.0, time.time() - inspection.mtime) if inspection.mtime else 0.0
        if inspection.kind != "valid":
            snapshots.append(
                HostAdmissionSlotSnapshot(
                    namespace=safe_namespace,
                    slot_id=_slot_id_from_dir(slot_dir),
                    slot_dir=slot_dir,
                    label="",
                    pool_id="",
                    limit=None,
                    owner_pid=None,
                    child_pid=None,
                    owner_alive=None,
                    child_alive=None,
                    age_s=age_s,
                    acquired_at=None,
                    updated_at=None,
                    unreadable_detail=inspection.detail or inspection.kind,
                )
            )
            continue
        payload = inspection.payload
        if payload is None:
            slot_id = _slot_id_from_dir(slot_dir)
            snapshots.append(
                HostAdmissionSlotSnapshot(
                    namespace=safe_namespace,
                    slot_id=slot_id,
                    slot_dir=slot_dir,
                    label="",
                    pool_id="",
                    limit=None,
                    owner_pid=None,
                    child_pid=None,
                    owner_alive=False,
                    child_alive=False,
                    age_s=age_s,
                    acquired_at=None,
                    updated_at=None,
                )
            )
            continue

        owner_pid = _int_or_none(payload.get("owner_pid"))
        child_pid = _int_or_none(payload.get("child_pid"))
        owner_liveness = _slot_process_liveness(
            payload, pid_key="owner_pid", create_time_key="owner_create_time"
        )
        child_liveness = _slot_process_liveness(
            payload, pid_key="child_pid", create_time_key="child_create_time"
        )
        slot_id = _int_or_none(payload.get("slot_id"))
        snapshots.append(
            HostAdmissionSlotSnapshot(
                namespace=str(payload.get("namespace") or safe_namespace),
                slot_id=slot_id if slot_id is not None else _slot_id_from_dir(slot_dir),
                slot_dir=slot_dir,
                label=str(payload.get("label") or ""),
                pool_id=str(payload.get("pool_id") or ""),
                limit=_int_or_none(payload.get("limit")),
                owner_pid=owner_pid,
                child_pid=child_pid,
                owner_alive=owner_liveness,
                child_alive=child_liveness,
                age_s=age_s,
                acquired_at=payload.get("acquired_at"),
                updated_at=payload.get("updated_at"),
            )
        )
    return snapshots


def _read_lease_file(lease_file: Path) -> dict[str, object] | None:
    try:
        if lease_file.is_symlink():
            return None
        raw = cast(object, json.loads(lease_file.read_text(encoding="utf-8")))
    except FileNotFoundError, json.JSONDecodeError, OSError:
        return None
    if not isinstance(raw, dict):
        return None
    return {str(key): value for key, value in cast("dict[object, object]", raw).items()}


def _slot_id_from_dir(slot_dir: Path) -> int:
    name = slot_dir.name
    if name.startswith("slot-"):
        parsed = _int_or_none(name.removeprefix("slot-"))
        if parsed is not None:
            return parsed
    return -1


def _int_or_none(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    if not isinstance(value, str):
        return None
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _safe_segment(value: str) -> str:
    clean = "".join(c if c.isalnum() or c in "-_." else "-" for c in value.strip())
    clean = clean.strip(".-")
    return clean or DEFAULT_HOST_ADMISSION_NAMESPACE
