"""Disk-backed host admission control for local RunPool launches.

Each RunPool still owns its own per-run status, events, and process lifecycle.
This module only gates local subprocess admission across independent RunPool
parents on the same host. The lock primitive is directory creation: ``mkdir`` is
atomic across processes on normal local filesystems, so no daemon or RPC service
is needed.

Slot release and stale-slot reclamation use symlink-refusing, token-verified
atomic renames into deterministic ``.slot-<id>.stale-<token>`` tombstones so
concurrent reclaimers or evicted holders can never delete a successor's slot,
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
import os
import re
import secrets
import stat
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from strif import atomic_output_file

from metaproc.io.process_liveness import (
    current_process_identity,
    parse_float,
    probe_process_liveness,
    process_create_time,
)

log = logging.getLogger(__name__)

DEFAULT_HOST_ADMISSION_NAMESPACE = "local-agents"
DEFAULT_HOST_ADMISSION_TIMEOUT_S = 300.0
EMPTY_SLOT_GRACE_S = 30.0
UNRECORDED_LEASE_GRACE_S = 120.0
SLOT_QUARANTINE_RETENTION_S = 300.0
PROCESS_CREATE_TIME_TOLERANCE_S = 1.0

_LEASE_FILE_NAME = "lease.json"
_QUARANTINED_SENTINEL = ".quarantined"
_MAX_LEASE_FILE_BYTES = 262_144
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_PINNED_DIR_HANDLES = bool(
    _O_DIRECTORY
    and _O_NOFOLLOW
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.replace in os.supports_dir_fd
    and os.scandir in os.supports_fd
)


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
    owner_alive: bool
    child_alive: bool
    age_s: float
    acquired_at: object
    updated_at: object

    @property
    def status(self) -> str:
        """Return ``alive`` when an owner or child process still holds the slot."""
        return "alive" if self.owner_alive or self.child_alive else "stale"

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


def _read_lease_from_fd(dir_fd: int) -> dict[str, object] | None:
    try:
        fd = os.open(_LEASE_FILE_NAME, os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_LEASE_FILE_BYTES:
            return None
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
            return None
        return _parse_json_mapping(raw)
    except OSError:
        return None
    finally:
        os.close(fd)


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
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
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

        os.replace(tmp_name, _LEASE_FILE_NAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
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
        return _SlotInspection(kind="unexpected", detail=str(exc))

    if stat.S_ISLNK(st.st_mode):
        return _SlotInspection(kind="symlink", detail="slot path is a symlink")
    if not stat.S_ISDIR(st.st_mode):
        return _SlotInspection(kind="non_dir", detail="slot path is not a directory")

    if not _PINNED_DIR_HANDLES:  # pragma: no cover - Windows fallback
        return _inspect_slot_dir_by_path(slot_dir, st)

    try:
        dir_fd = os.open(slot_dir, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    except FileNotFoundError:
        return _SlotInspection(kind="absent")
    except NotADirectoryError:
        return _SlotInspection(kind="non_dir", detail="slot path is not a directory")
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return _SlotInspection(kind="symlink", detail="slot path is a symlink")
        return _SlotInspection(kind="unexpected", detail=str(exc))

    try:
        fst = os.fstat(dir_fd)
        for entry in os.scandir(dir_fd):
            try:
                child_st = os.stat(entry.name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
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
        payload = _read_lease_from_fd(dir_fd)
        return _SlotInspection(
            kind="valid",
            dev=fst.st_dev,
            ino=fst.st_ino,
            mtime=fst.st_mtime,
            mtime_ns=fst.st_mtime_ns,
            payload=payload,
        )
    except OSError as exc:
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
    if not _PINNED_DIR_HANDLES:  # pragma: no cover - Windows fallback
        if detached.is_symlink() or not detached.is_dir():
            return
        with os.scandir(detached) as entries:
            for entry in entries:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    msg = f"refusing to remove unexpected entry {entry.name!r} in {detached}"
                    raise OSError(msg)
                with contextlib.suppress(FileNotFoundError):
                    Path(entry.path).unlink()
        with contextlib.suppress(FileNotFoundError):
            detached.rmdir()
        return

    try:
        dir_fd = os.open(detached, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    except FileNotFoundError:
        return
    try:
        for entry in os.scandir(dir_fd):
            try:
                child_st = os.stat(entry.name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(child_st.st_mode) or not stat.S_ISREG(child_st.st_mode):
                msg = f"refusing to remove unexpected entry {entry.name!r} in {detached}"
                raise OSError(msg)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(entry.name, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)

    with contextlib.suppress(FileNotFoundError):
        os.rmdir(detached)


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
    """Best-effort prune expired ``.slot-*.stale-*`` tombstones without following symlinks."""
    current = time.time() if now is None else now
    try:
        with os.scandir(namespace_dir) as entries:
            for entry in entries:
                if not entry.name.startswith(".slot-") or ".stale-" not in entry.name:
                    continue
                if entry.is_symlink():
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if (current - st.st_mtime) > retention_s:
                    with contextlib.suppress(OSError):
                        _remove_detached_slot_dir(Path(entry.path))
    except OSError:
        log.debug("Could not scan %s for expired slot tombstones", namespace_dir, exc_info=True)


def _quarantine_slot_dir(slot_dir: Path, inspection: _SlotInspection) -> bool:
    """Atomically quarantine a stale slot directory to a deterministic non-empty tombstone."""
    quarantine_path = _slot_quarantine_path(slot_dir, inspection)
    expected_token = inspection.safe_token

    try:
        os.lstat(quarantine_path)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    else:
        return False

    try:
        os.rename(slot_dir, quarantine_path)
    except FileNotFoundError:
        return True
    except FileExistsError:
        return False
    except OSError as exc:
        log.debug(
            "Could not quarantine stale host slot %s -> %s: %s", slot_dir, quarantine_path, exc
        )
        return False

    quarantined = _inspect_slot_dir(quarantine_path)
    actual_token = quarantined.safe_token
    inode_mismatch = (
        quarantined.kind == "valid"
        and inspection.ino != 0
        and quarantined.ino != 0
        and (quarantined.dev, quarantined.ino) != (inspection.dev, inspection.ino)
    )
    token_mismatch = expected_token is not None and actual_token != expected_token
    if inode_mismatch or token_mismatch:
        log.warning(
            "Quarantined host slot %s identity mismatch (token %s vs %s); attempting restore",
            slot_dir,
            actual_token,
            expected_token,
        )
        with contextlib.suppress(OSError):
            os.rename(quarantine_path, slot_dir)
        return False

    if not (quarantine_path / _LEASE_FILE_NAME).exists():
        with contextlib.suppress(OSError):
            with (quarantine_path / _QUARANTINED_SENTINEL).open("x", encoding="utf-8") as fh:
                fh.write("quarantined\n")

    with contextlib.suppress(OSError):
        os.utime(quarantine_path, None)
    return True


def _slot_process_liveness(
    payload: Mapping[str, object],
    *,
    pid_key: str,
    create_time_key: str,
) -> bool | None:
    """Probe a slot's recorded owner or child process with host/boot/pidns scoping.

    Returns ``False`` when no PID is recorded or the process is proven dead in
    local scope, ``True`` when proven alive (or ``AccessDenied``), and ``None``
    when the slot belongs to a different host, boot session, or PID namespace.
    """
    raw_pid = payload.get(pid_key)
    if raw_pid is None:
        return False
    pid: object = raw_pid if isinstance(raw_pid, bool) else _int_or_none(raw_pid)
    if pid is None:
        return False

    raw_host = payload.get("owner_host")
    owner_host = raw_host if isinstance(raw_host, str) and raw_host else None
    raw_boot_id = payload.get("owner_boot_id")
    owner_boot_id = raw_boot_id if isinstance(raw_boot_id, str) and raw_boot_id else None
    raw_pidns = payload.get("owner_pidns")
    owner_pidns = raw_pidns if isinstance(raw_pidns, str) and raw_pidns else None

    return probe_process_liveness(
        pid=pid,
        host=owner_host,
        boot_id=owner_boot_id,
        pidns=owner_pidns,
        create_time=parse_float(payload.get(create_time_key)),
        require_host=False,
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
            for slot_id in range(self.limit):
                lease = self._try_acquire_slot(
                    slot_id,
                    label=label,
                    pool_id=pool_id,
                    metadata=metadata or {},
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

        if _SAFE_TOKEN_RE.fullmatch(lease.token):
            detached = lease.slot_dir.parent / f".{lease.slot_dir.name}.stale-{lease.token}"
        else:
            detached = (
                lease.slot_dir.parent / f".{lease.slot_dir.name}.released-{secrets.token_hex(8)}"
            )

        try:
            os.rename(lease.slot_dir, detached)
        except FileNotFoundError:
            return
        except FileExistsError:
            return
        except OSError as exc:
            if exc.errno in {errno.ENOTEMPTY, errno.EEXIST} or (
                sys.platform == "win32" and isinstance(exc, PermissionError)
            ):
                return
            log.warning("Failed to release host admission slot %s", lease.slot_dir, exc_info=True)
            return

        try:
            _remove_detached_slot_dir(detached)
        except OSError:
            log.warning("Failed to remove detached host admission slot %s", detached, exc_info=True)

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
                    os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                )
            except FileNotFoundError, NotADirectoryError:
                return
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    log.warning(
                        "Refusing to record child on symlinked host slot %s", lease.slot_dir
                    )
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
                current = _read_lease_from_fd(dir_fd)
                if current is None or current.get("token") != lease.token:
                    return
                current["child_pid"] = child_pid
                current["child_create_time"] = _process_create_time(child_pid)
                current["external_id"] = external_id
                current["backend"] = backend
                current["updated_at"] = _now()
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
    ) -> HostAdmissionLease | None:
        slot_dir = self.namespace_dir / f"slot-{slot_id}"
        try:
            os.mkdir(slot_dir)
        except FileExistsError:
            if not self._reclaim_if_stale(slot_dir):
                return None
            try:
                os.mkdir(slot_dir)
            except FileExistsError:
                return None

        slot_stat = os.lstat(slot_dir)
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
            "owner_boot_id": ident.boot_id,
            "owner_pidns": ident.pidns,
            "owner_pid": ident.pid,
            "owner_create_time": ident.create_time,
            "child_pid": None,
            "child_create_time": None,
            "external_id": None,
            "backend": None,
            "acquired_at": _now(),
            "updated_at": _now(),
            "metadata": metadata,
        }
        try:
            self._write_lease_pinned(slot_dir, slot_stat.st_dev, slot_stat.st_ino, payload)
        except Exception:
            self._cleanup_failed_slot_init(slot_dir, slot_stat.st_dev, slot_stat.st_ino)
            raise
        _prune_expired_slot_quarantines(self.namespace_dir)
        return lease

    def _cleanup_failed_slot_init(self, slot_dir: Path, dev: int, ino: int) -> None:
        inspection = _inspect_slot_dir(slot_dir)
        if inspection.kind != "valid" or (inspection.dev, inspection.ino) != (dev, ino):
            return
        detached = slot_dir.parent / f".{slot_dir.name}.released-{secrets.token_hex(8)}"
        with contextlib.suppress(OSError):
            os.rename(slot_dir, detached)
            _remove_detached_slot_dir(detached)

    def _write_lease_pinned(
        self,
        slot_dir: Path,
        expected_dev: int,
        expected_ino: int,
        payload: Mapping[str, object],
    ) -> None:
        if _PINNED_DIR_HANDLES:
            dir_fd = os.open(slot_dir, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
            try:
                fst = os.fstat(dir_fd)
                if (fst.st_dev, fst.st_ino) != (expected_dev, expected_ino):
                    raise FileExistsError(
                        f"host admission slot {slot_dir} was replaced during init"
                    )
                if not _write_lease_in_dir_fd(
                    dir_fd, slot_dir, expected_dev, expected_ino, payload
                ):
                    raise FileNotFoundError(
                        f"host admission slot {slot_dir} disappeared during init"
                    )
            finally:
                os.close(dir_fd)
            return
        self._write_lease(slot_dir / _LEASE_FILE_NAME, payload)

    def _reclaim_if_stale(self, slot_dir: Path) -> bool:
        inspection = _inspect_slot_dir(slot_dir)
        if inspection.kind == "absent":
            return True
        if inspection.kind != "valid":
            log.warning(
                "Refusing to reclaim host admission slot %s (%s)",
                slot_dir,
                inspection.detail,
            )
            return False

        age_s = max(0.0, time.time() - inspection.mtime)
        payload = inspection.payload
        if payload is None:
            if age_s < EMPTY_SLOT_GRACE_S:
                return False
            return _quarantine_slot_dir(slot_dir, inspection)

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
        return _quarantine_slot_dir(slot_dir, inspection)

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
    ``.slot-*`` quarantine tombstones and symlinks are ignored.
    """
    root = root_dir or default_host_admission_root()
    safe_namespace = _safe_segment(namespace)
    namespace_dir = root / safe_namespace
    if not namespace_dir.exists():
        return []

    snapshots: list[HostAdmissionSlotSnapshot] = []
    for slot_dir in sorted(namespace_dir.glob("slot-*")):
        if slot_dir.is_symlink() or not slot_dir.is_dir():
            continue
        inspection = _inspect_slot_dir(slot_dir)
        if inspection.kind != "valid":
            continue
        payload = inspection.payload
        age_s = max(0.0, time.time() - inspection.mtime)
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
                owner_alive=owner_liveness is not False,
                child_alive=child_liveness is not False,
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
        return int(value)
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
