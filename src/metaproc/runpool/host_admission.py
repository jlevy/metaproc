"""Disk-backed host admission control for local RunPool launches.

Each RunPool owns its own per-run status, events, and process lifecycle; this
module gates local subprocess admission across independent RunPool parents on
the same host by publishing a populated flat staging directory
``.slot-<id>.stage-<token>/lease.json`` to ``slot-<id>`` in one atomic
``os.rename`` syscall.

Slot release and stale-slot quarantine use symlink-refusing, token-verified
atomic renames into ``.slot-<id>.stale-<token>`` (with immediate flat cleanup on
normal release and retained tombstones on quarantine) and non-recursive
flat-directory cleanup. :meth:`HostAdmissionGate.record_child`
pins updates to the existing slot directory descriptor so displaced holders can
neither overwrite a successor's lease nor resurrect a released slot.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import json
import logging
import math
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

from metaproc.io._lock_fs import (
    O_CLOEXEC,
    O_NOFOLLOW,
    PINNED_DIR_HANDLES,
    WIN_PERMISSION_RETRY_POLL_S,
    WIN_PERMISSION_RETRY_S,
    dir_handle_matches_live_path,
    is_symlink_or_reparse_point,
    open_dir_nofollow,
    probe_fs_now,
    prune_expired_flat_dirs,
    remove_flat_lock_dir,
    retry_windows_permission_error,
    serialize_in_process_release,
)
from metaproc.io.process_liveness import (
    ProcessIdentity,
    current_process_identity,
    parse_float,
    probe_process_liveness,
    process_create_time,
)

log = logging.getLogger(__name__)

DEFAULT_HOST_ADMISSION_NAMESPACE = "local-agents"
DEFAULT_HOST_ADMISSION_TIMEOUT_S = 300.0
UNRECORDED_LEASE_GRACE_S = 120.0
SLOT_QUARANTINE_RETENTION_S = 300.0
_CONTENTION_PRUNE_INTERVAL_S = 1.0

_LEASE_FILE_NAME = "lease.json"
_LEASE_TMP_PREFIX = f".{_LEASE_FILE_NAME}.tmp."
_LEASE_TMP_PREFIXES = (_LEASE_TMP_PREFIX,)
_MAX_LEASE_FILE_BYTES = 262_144
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SLOT_SIDECAR_RE = re.compile(r"^\.slot-\d+\.(?:stale|rel|released|stage)-")
_PINNED_DIR_HANDLES = PINNED_DIR_HANDLES


def _is_slot_sidecar_name(name: str) -> bool:
    return _SLOT_SIDECAR_RE.match(name) is not None


type _LeaseReadResult = tuple[Literal["ok", "missing", "error"], dict[str, object] | None, str]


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
    kind: Literal["absent", "valid", "unexpected"]
    dev: int = 0
    ino: int = 0
    mtime: float = 0.0
    payload: dict[str, object] | None = None
    detail: str = ""

    @property
    def safe_token(self) -> str | None:
        raw = self.payload.get("token") if self.payload is not None else None
        return raw if isinstance(raw, str) and _SAFE_TOKEN_RE.fullmatch(raw) else None


def _parse_json_mapping(raw: bytes) -> dict[str, object] | None:
    try:
        decoded = cast(object, json.loads(raw.decode("utf-8")))
    except UnicodeDecodeError, ValueError:
        return None
    if not isinstance(decoded, dict):
        return None
    return {str(key): value for key, value in cast("dict[object, object]", decoded).items()}


def _write_bytes_create_only(path: Path, encoded: bytes, *, dir_fd: int | None = None) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW | O_CLOEXEC
    fd = (
        os.open(path, flags, 0o644)
        if dir_fd is None
        else os.open(str(path), flags, 0o644, dir_fd=dir_fd)
    )
    try:
        view = memoryview(encoded)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write while staging host admission lease")
            written += n
    finally:
        os.close(fd)


def _touch_dir_nofollow(path: Path) -> None:
    with contextlib.suppress(OSError):
        if _PINNED_DIR_HANDLES and os.utime in os.supports_fd:
            fd = open_dir_nofollow(path)
            try:
                os.utime(fd, None)
            finally:
                os.close(fd)
        else:
            st = os.lstat(path)
            if not is_symlink_or_reparse_point(st) and stat.S_ISDIR(st.st_mode):
                os.utime(path, None)


def _read_lease_from_fd(dir_fd: int) -> _LeaseReadResult:
    """Read ``lease.json`` from pinned *dir_fd* without following symlinks."""
    try:
        fd = os.open(_LEASE_FILE_NAME, os.O_RDONLY | O_NOFOLLOW | O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        return "missing", None, f"slot directory is missing {_LEASE_FILE_NAME}"
    except OSError as exc:
        if exc.errno == errno.ESTALE:
            return "missing", None, f"stale file handle for {_LEASE_FILE_NAME}"
        return "error", None, f"cannot open {_LEASE_FILE_NAME!r}: {exc}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_LEASE_FILE_BYTES:
            return "error", None, f"invalid {_LEASE_FILE_NAME!r}"
        raw = bytearray()
        while len(raw) <= _MAX_LEASE_FILE_BYTES and (chunk := os.read(fd, 65_536)):
            raw.extend(chunk)
        if len(raw) > _MAX_LEASE_FILE_BYTES:
            return "error", None, f"{_LEASE_FILE_NAME!r} exceeds max size"
    except OSError as exc:
        if exc.errno == errno.ESTALE:
            return "missing", None, f"stale file handle reading {_LEASE_FILE_NAME}"
        return "error", None, f"cannot read {_LEASE_FILE_NAME!r}: {exc}"
    finally:
        os.close(fd)
    payload = _parse_json_mapping(bytes(raw))
    return (
        ("ok", payload, "")
        if payload is not None
        else ("error", None, f"invalid {_LEASE_FILE_NAME!r}")
    )


def _inspect_slot_dir(slot_dir: Path) -> _SlotInspection:
    if _PINNED_DIR_HANDLES:
        try:
            dir_fd = open_dir_nofollow(slot_dir)
        except FileNotFoundError:
            return _SlotInspection(kind="absent")
        except NotADirectoryError:
            return _SlotInspection(kind="unexpected", detail="slot path is not a directory")
        except OSError as exc:
            if exc.errno == errno.ESTALE:
                return _SlotInspection(kind="absent")
            detail = "slot path is a symlink" if exc.errno == errno.ELOOP else str(exc)
            return _SlotInspection(kind="unexpected", detail=detail)
        try:
            fst = os.fstat(dir_fd)
            status, payload, detail = _read_lease_from_fd(dir_fd)
            if not dir_handle_matches_live_path(slot_dir, dir_fd, fst):
                return _SlotInspection(kind="absent")
            if status != "ok" or payload is None:
                return _SlotInspection(
                    "unexpected", fst.st_dev, fst.st_ino, fst.st_mtime, detail=detail
                )
            return _SlotInspection("valid", fst.st_dev, fst.st_ino, fst.st_mtime, payload=payload)
        except FileNotFoundError:
            return _SlotInspection(kind="absent")
        except OSError as exc:
            if exc.errno == errno.ESTALE:
                return _SlotInspection(kind="absent")
            return _SlotInspection(kind="unexpected", detail=str(exc))
        finally:
            os.close(dir_fd)

    try:  # pragma: no cover -- Windows fallback
        st = os.lstat(slot_dir)
    except FileNotFoundError:
        return _SlotInspection(kind="absent")
    except OSError as exc:
        return _SlotInspection(kind="unexpected", detail=str(exc))
    if is_symlink_or_reparse_point(st):
        return _SlotInspection(kind="unexpected", detail="slot path is a symlink or reparse point")
    if not stat.S_ISDIR(st.st_mode):
        return _SlotInspection(kind="unexpected", detail="slot path is not a directory")

    def _still_matches() -> bool:
        try:
            live = os.lstat(slot_dir)
        except OSError:
            return False
        return (
            not is_symlink_or_reparse_point(live)
            and stat.S_ISDIR(live.st_mode)
            and (st.st_ino == 0 or (live.st_dev, live.st_ino) == (st.st_dev, st.st_ino))
        )

    lease_path = slot_dir / _LEASE_FILE_NAME
    try:
        lst = os.lstat(lease_path)
        if (
            is_symlink_or_reparse_point(lst)
            or not stat.S_ISREG(lst.st_mode)
            or lst.st_size > _MAX_LEASE_FILE_BYTES
        ):
            if not _still_matches():
                return _SlotInspection(kind="absent")
            return _SlotInspection(
                "unexpected",
                st.st_dev,
                st.st_ino,
                st.st_mtime,
                detail=f"invalid {_LEASE_FILE_NAME}",
            )
        with lease_path.open("rb") as f:
            raw = f.read(_MAX_LEASE_FILE_BYTES + 1)
    except FileNotFoundError:
        if not _still_matches():
            return _SlotInspection(kind="absent")
        return _SlotInspection(
            "unexpected",
            st.st_dev,
            st.st_ino,
            st.st_mtime,
            detail=f"slot directory is missing {_LEASE_FILE_NAME}",
        )
    except OSError as exc:
        if not _still_matches():
            return _SlotInspection(kind="absent")
        return _SlotInspection("unexpected", st.st_dev, st.st_ino, st.st_mtime, detail=str(exc))
    if not _still_matches():
        return _SlotInspection(kind="absent")
    if len(raw) > _MAX_LEASE_FILE_BYTES:
        return _SlotInspection(
            "unexpected",
            st.st_dev,
            st.st_ino,
            st.st_mtime,
            detail=f"{_LEASE_FILE_NAME} exceeds max size",
        )
    payload = _parse_json_mapping(raw)
    if payload is None:
        return _SlotInspection(
            "unexpected", st.st_dev, st.st_ino, st.st_mtime, detail=f"invalid {_LEASE_FILE_NAME}"
        )
    return _SlotInspection("valid", st.st_dev, st.st_ino, st.st_mtime, payload=payload)


def _write_lease_in_dir_fd(
    dir_fd: int,
    slot_dir: Path,
    expected_dev: int,
    expected_ino: int,
    payload: Mapping[str, object],
) -> bool:
    """Atomically replace ``lease.json`` inside a pinned slot directory handle."""
    encoded = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    tmp_name = f"{_LEASE_TMP_PREFIX}{secrets.token_hex(8)}"
    committed = False
    try:
        _write_bytes_create_only(Path(tmp_name), encoded, dir_fd=dir_fd)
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
        if not committed:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)


def _quarantine_slot_dir(
    slot_dir: Path, inspection: _SlotInspection, *, deadline: float | None = None
) -> bool:
    """Quarantine a proven-dead slot in one syscall to ``.slot-<id>.stale-<token>``."""
    token = inspection.safe_token
    if token is None:
        return False
    tombstone = slot_dir.parent / f".{slot_dir.name}.stale-{token}"
    effective_deadline = time.monotonic() + WIN_PERMISSION_RETRY_S if deadline is None else deadline
    while True:
        cur_insp = _inspect_slot_dir(slot_dir)
        if cur_insp.kind == "absent":
            return True
        if cur_insp.kind != "valid" or cur_insp.safe_token != token:
            return False
        if inspection.ino != 0 and (cur_insp.dev, cur_insp.ino) != (
            inspection.dev,
            inspection.ino,
        ):
            return False
        try:
            os.lstat(tombstone)
        except FileNotFoundError:
            pass
        except OSError:
            return False
        else:
            return False
        # Refresh mtime BEFORE rename so an old dead slot never arrives at
        # .stale-<token> with an already-expired mtime that a concurrent pruner
        # could delete immediately.
        _touch_dir_nofollow(slot_dir)
        try:
            os.rename(slot_dir, tombstone)
        except FileNotFoundError:
            return True
        except PermissionError as exc:
            if sys.platform != "win32" or (remaining := effective_deadline - time.monotonic()) <= 0:
                log.debug("Could not quarantine slot %s -> %s: %s", slot_dir, tombstone, exc)
                return False
            time.sleep(min(WIN_PERMISSION_RETRY_POLL_S, remaining))
            continue
        except FileExistsError:
            with contextlib.suppress(OSError):
                os.utime(slot_dir, (cur_insp.mtime, cur_insp.mtime))
            return False
        except OSError as exc:
            if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                with contextlib.suppress(OSError):
                    os.utime(slot_dir, (cur_insp.mtime, cur_insp.mtime))
            log.debug("Could not quarantine slot %s -> %s: %s", slot_dir, tombstone, exc)
            return False
        _touch_dir_nofollow(tombstone)
        return True


def _slot_process_liveness(
    payload: Mapping[str, object], *, pid_key: str, create_time_key: str
) -> bool | None:
    """Probe a slot's recorded owner or child process with host/boot/pidns scoping."""
    raw_pid = payload.get(pid_key)
    if raw_pid is None and pid_key == "child_pid":
        return False
    has_scope = "owner_host" in payload
    raw_host = payload.get("owner_host")
    raw_boot_id = payload.get("owner_boot_id")
    raw_pidns = payload.get("owner_pidns")
    pid: object = (
        None
        if raw_pid is None
        else (raw_pid if isinstance(raw_pid, bool) else _int_or_none(raw_pid))
    )
    return probe_process_liveness(
        pid=pid,
        host=raw_host if isinstance(raw_host, str) and raw_host else None,
        boot_id=raw_boot_id if isinstance(raw_boot_id, str) and raw_boot_id else None,
        pidns=raw_pidns if isinstance(raw_pidns, str) and raw_pidns else None,
        create_time=parse_float(payload.get(create_time_key)),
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
        """Wait until a host slot is available and return its lease."""
        self.namespace_dir.mkdir(parents=True, exist_ok=True)
        ident = current_process_identity()
        fs_clock: tuple[float, float] | None = None

        def _get_fs_now() -> float:
            nonlocal fs_clock
            if fs_clock is None:
                fs_clock = (probe_fs_now(self.namespace_dir), time.monotonic())
            return fs_clock[0] + (time.monotonic() - fs_clock[1])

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
                    ident=ident,
                    get_fs_now=_get_fs_now,
                    deadline=deadline,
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
        with serialize_in_process_release(lease.slot_dir):
            effective_deadline = time.monotonic() + WIN_PERMISSION_RETRY_S
            while True:
                inspection = _inspect_slot_dir(lease.slot_dir)
                if inspection.kind == "absent":
                    return
                if inspection.kind != "valid" or inspection.payload is None:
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
                if inspection.payload.get("token") != lease.token:
                    log.warning(
                        "Host admission slot token mismatch on release; leaving slot intact: %s",
                        lease.slot_dir,
                    )
                    return

                suffix = (
                    lease.token if _SAFE_TOKEN_RE.fullmatch(lease.token) else secrets.token_hex(8)
                )
                detached = lease.slot_dir.parent / f".{lease.slot_dir.name}.stale-{suffix}"
                try:
                    os.rename(lease.slot_dir, detached)
                except FileNotFoundError, FileExistsError:
                    return
                except PermissionError:
                    if (
                        sys.platform != "win32"
                        or (remaining := effective_deadline - time.monotonic()) <= 0
                    ):
                        log.warning(
                            "Failed to release host admission slot %s",
                            lease.slot_dir,
                            exc_info=True,
                        )
                        return
                    time.sleep(min(WIN_PERMISSION_RETRY_POLL_S, remaining))
                    continue
                except OSError as exc:
                    if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                        log.warning(
                            "Failed to release host admission slot %s",
                            lease.slot_dir,
                            exc_info=True,
                        )
                    return
                break
            try:
                remove_flat_lock_dir(
                    detached, _LEASE_FILE_NAME, extra_file_prefixes=_LEASE_TMP_PREFIXES
                )
            except OSError:
                log.warning(
                    "Failed to remove detached host admission slot %s", detached, exc_info=True
                )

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
                dir_fd = open_dir_nofollow(lease.slot_dir)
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
                status, current, _detail = _read_lease_from_fd(dir_fd)
                if status != "ok" or current is None or current.get("token") != lease.token:
                    return
                current["child_pid"] = child_pid
                current["child_create_time"] = process_create_time(child_pid)
                current["external_id"] = external_id
                current["backend"] = backend
                current["updated_at"] = _now()
                with contextlib.suppress(FileNotFoundError):
                    _write_lease_in_dir_fd(dir_fd, lease.slot_dir, fst.st_dev, fst.st_ino, current)
            finally:
                os.close(dir_fd)
            return

        inspection = _inspect_slot_dir(lease.slot_dir)  # pragma: no cover -- Windows fallback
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
        current["child_create_time"] = process_create_time(child_pid)
        current["external_id"] = external_id
        current["backend"] = backend
        current["updated_at"] = _now()
        encoded = json.dumps(current, indent=2, sort_keys=True).encode("utf-8")
        tmp_path = lease.slot_dir / f"{_LEASE_TMP_PREFIX}{secrets.token_hex(8)}"
        committed = False
        try:
            with contextlib.suppress(FileNotFoundError):
                _write_bytes_create_only(tmp_path, encoded)
                retry_windows_permission_error(
                    functools.partial(os.replace, tmp_path, lease.lease_file)
                )
                committed = True
        finally:
            if not committed:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()

    def _try_acquire_slot(
        self,
        slot_id: int,
        *,
        label: str,
        pool_id: str,
        metadata: dict[str, object],
        ident: ProcessIdentity | None = None,
        fs_now: float | None = None,
        get_fs_now: Callable[[], float] | None = None,
        deadline: float | None = None,
    ) -> HostAdmissionLease | None:
        slot_dir = self.namespace_dir / f"slot-{slot_id}"
        try:
            os.lstat(slot_dir)
        except FileNotFoundError:
            pass
        except OSError:
            return None
        else:
            if not self._reclaim_if_stale(
                slot_dir, fs_now=fs_now, get_fs_now=get_fs_now, deadline=deadline
            ):
                return None

        resolved_ident = current_process_identity() if ident is None else ident
        token = uuid.uuid4().hex
        now_iso = _now()
        encoded = json.dumps(
            {
                "schema": "metaproc.runpool.host-admission/v1",
                "namespace": self.namespace,
                "slot_id": slot_id,
                "limit": self.limit,
                "token": token,
                "label": label,
                "pool_id": pool_id,
                "owner_host": resolved_ident.host,
                "owner_boot_id": resolved_ident.boot_id,
                "owner_pidns": resolved_ident.pidns,
                "owner_pid": resolved_ident.pid,
                "owner_create_time": resolved_ident.create_time,
                "child_pid": None,
                "child_create_time": None,
                "external_id": None,
                "backend": None,
                "acquired_at": now_iso,
                "updated_at": now_iso,
                "metadata": metadata,
            },
            indent=2,
            sort_keys=True,
        ).encode("utf-8")
        stage_dir = self.namespace_dir / f".slot-{slot_id}.stage-{token}"
        stage_consumed = False
        os.mkdir(stage_dir)
        try:
            _write_bytes_create_only(stage_dir / _LEASE_FILE_NAME, encoded)
            stage_stat = os.lstat(stage_dir)

            def _commit() -> tuple[Literal["acquired", "occupied", "refused"], int, int]:
                nonlocal stage_consumed
                try:
                    retry_windows_permission_error(
                        functools.partial(os.rename, stage_dir, slot_dir), deadline=deadline
                    )
                except FileNotFoundError:
                    if stage_dir.exists():
                        raise
                    insp = _inspect_slot_dir(slot_dir)
                    if (
                        insp.kind == "valid"
                        and insp.payload is not None
                        and insp.payload.get("token") == token
                    ):
                        stage_consumed = True
                        return "acquired", insp.dev, insp.ino
                    return "refused", 0, 0
                except NotADirectoryError:
                    log.warning(
                        "Refusing to acquire non-directory host admission slot %s", slot_dir
                    )
                    return "refused", 0, 0
                except PermissionError:
                    if sys.platform == "win32":
                        return "refused", 0, 0
                    raise
                except OSError as exc:
                    if isinstance(exc, FileExistsError) or exc.errno in {
                        errno.ENOTEMPTY,
                        errno.EEXIST,
                    }:
                        return "occupied", 0, 0
                    raise
                stage_consumed = True
                return "acquired", stage_stat.st_dev, stage_stat.st_ino

            outcome, dev, ino = _commit()
            if outcome == "occupied" and self._reclaim_if_stale(
                slot_dir,
                fs_now=fs_now,
                get_fs_now=get_fs_now,
                exclude_names=frozenset({stage_dir.name}),
                deadline=deadline,
            ):
                outcome, dev, ino = _commit()
            if outcome != "acquired":
                return None
        finally:
            if not stage_consumed:
                with contextlib.suppress(OSError):
                    remove_flat_lock_dir(
                        stage_dir, _LEASE_FILE_NAME, extra_file_prefixes=_LEASE_TMP_PREFIXES
                    )

        lease = HostAdmissionLease(
            namespace=self.namespace,
            slot_id=slot_id,
            slot_dir=slot_dir,
            token=token,
            label=label,
            limit=self.limit,
            acquired_at=time.time(),
            dev=dev,
            ino=ino,
        )
        try:
            prune_expired_flat_dirs(
                self.namespace_dir,
                (".slot-",),
                _LEASE_FILE_NAME,
                self._quarantine_retention_s(),
                now_s=fs_now,
                extra_file_prefixes=_LEASE_TMP_PREFIXES,
                match_name=_is_slot_sidecar_name,
            )
        except BaseException:
            self.release(lease)
            raise
        return lease

    def _quarantine_or_prune_expired(
        self,
        slot_dir: Path,
        inspection: _SlotInspection,
        *,
        fs_now: float,
        exclude_names: frozenset[str] = frozenset(),
        deadline: float | None = None,
    ) -> bool:
        if _quarantine_slot_dir(slot_dir, inspection, deadline=deadline):
            return True
        now_mono = time.monotonic()
        if (
            self._last_contention_prune_mono is None
            or (now_mono - self._last_contention_prune_mono) >= _CONTENTION_PRUNE_INTERVAL_S
        ):
            prune_expired_flat_dirs(
                self.namespace_dir,
                (".slot-",),
                _LEASE_FILE_NAME,
                self._quarantine_retention_s(),
                now_s=fs_now,
                exclude_names=exclude_names,
                extra_file_prefixes=_LEASE_TMP_PREFIXES,
                match_name=_is_slot_sidecar_name,
            )
            self._last_contention_prune_mono = now_mono
            return _quarantine_slot_dir(slot_dir, inspection, deadline=deadline)
        return False

    def _reclaim_if_stale(
        self,
        slot_dir: Path,
        *,
        fs_now: float | None = None,
        get_fs_now: Callable[[], float] | None = None,
        exclude_names: frozenset[str] = frozenset(),
        deadline: float | None = None,
    ) -> bool:
        inspection = _inspect_slot_dir(slot_dir)
        if inspection.kind == "absent":
            return True
        if inspection.kind != "valid" or inspection.payload is None:
            log.warning(
                "Refusing to reclaim host admission slot %s (%s)", slot_dir, inspection.detail
            )
            return False

        payload = inspection.payload
        owner_liveness = _slot_process_liveness(
            payload, pid_key="owner_pid", create_time_key="owner_create_time"
        )
        child_liveness = _slot_process_liveness(
            payload, pid_key="child_pid", create_time_key="child_create_time"
        )
        # Fail closed on True (alive / AccessDenied) or None (remote/unknown scope).
        if owner_liveness is not False or child_liveness is not False:
            return False

        current_fs_now = (
            fs_now
            if fs_now is not None
            else (get_fs_now() if get_fs_now is not None else probe_fs_now(self.namespace_dir))
        )
        age_s = max(0.0, current_fs_now - inspection.mtime)
        if payload.get("child_pid") is None and age_s < UNRECORDED_LEASE_GRACE_S:
            return False
        return self._quarantine_or_prune_expired(
            slot_dir,
            inspection,
            fs_now=current_fs_now,
            exclude_names=exclude_names,
            deadline=deadline,
        )


def list_host_admission_slots(
    *,
    root_dir: Path | None = None,
    namespace: str = DEFAULT_HOST_ADMISSION_NAMESPACE,
) -> list[HostAdmissionSlotSnapshot]:
    """Return the current disk-backed host admission slot leases (read-only)."""
    root = root_dir or default_host_admission_root()
    safe_namespace = _safe_segment(namespace)
    namespace_dir = root / safe_namespace
    if not namespace_dir.exists():
        return []

    snapshots: list[HostAdmissionSlotSnapshot] = []
    for slot_dir in sorted(namespace_dir.glob("slot-*")):
        try:
            st = os.lstat(slot_dir)
        except OSError:
            continue
        if is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
            continue
        inspection = _inspect_slot_dir(slot_dir)
        if inspection.kind != "valid" or inspection.payload is None:
            continue
        payload = inspection.payload
        age_s = max(0.0, time.time() - inspection.mtime)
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
                owner_pid=_int_or_none(payload.get("owner_pid")),
                child_pid=_int_or_none(payload.get("child_pid")),
                owner_alive=owner_liveness is not False,
                child_alive=child_liveness is not False,
                age_s=age_s,
                acquired_at=payload.get("acquired_at"),
                updated_at=payload.get("updated_at"),
            )
        )
    return snapshots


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
        return int(value) if math.isfinite(value) else None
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
