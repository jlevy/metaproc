"""Disk-backed host admission control for local RunPool launches.

Each RunPool owns its own per-run status, events, and process lifecycle; this
module gates local subprocess admission across independent RunPool parents on
the same host by publishing a populated flat staging directory
``.slot-<id>.stage-<token>/lease.json`` to ``slot-<id>`` in one atomic
``os.rename`` syscall.

Slot release and stale-slot quarantine use unified guarded, symlink-refusing,
token-verified atomic renames into ``.slot-<id>.stale-<token>`` protected by
``.slot-<id>.guard-<24hex>`` hazard-pointer guards, removing the tombstone
immediately via ``.slot-<id>.clean-<24hex>`` only when a post-rename guard scan
confirms zero other guards targeting that token. All four sidecars
(``.stage-``, ``.stale-``, ``.clean-``, ``.guard-``) share an equal 32-byte
basename overhead. :meth:`HostAdmissionGate.record_child`
pins updates to the existing slot directory descriptor so displaced holders can
neither overwrite a successor's lease nor resurrect a released slot.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import errno
import functools
import hashlib
import json
import logging
import math
import os
import re
import secrets
import stat
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from metaproc.io._lock_fs import (
    O_CLOEXEC,
    O_NOFOLLOW,
    O_NONBLOCK,
    PINNED_DIR_HANDLES,
    WIN_PERMISSION_RETRY_POLL_S,
    WIN_PERMISSION_RETRY_S,
    atomic_publish_regular_file,
    dir_handle_matches_live_path,
    is_symlink_or_reparse_point,
    open_dir_nofollow,
    open_parent_dir,
    probe_fs_now,
    read_regular_file_nofollow,
    remove_flat_lock_dir,
    retry_windows_permission_error,
    serialize_in_process_release,
    write_bytes_create_only,
)
from metaproc.io.process_liveness import (
    ProcessIdentity,
    current_process_identity,
    parse_float,
    parse_pid,
    probe_process_liveness,
    process_create_time,
    process_start_ticks,
)

log = logging.getLogger(__name__)

# Set while acquire() retries the same pending releases before each scan, so a fault that
# outlasts the wait is logged once per acquisition rather than on every poll.
_QUIET_RELEASE_RETRY: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "metaproc_quiet_release_retry", default=False
)


def _release_warning(msg: str, *args: object, exc_info: bool = False) -> None:
    """Log a release problem: a warning, or a debug record during a repeated quiet retry."""
    level = logging.DEBUG if _QUIET_RELEASE_RETRY.get() else logging.WARNING
    log.log(level, msg, *args, exc_info=exc_info, stacklevel=2)


DEFAULT_HOST_ADMISSION_NAMESPACE = "local-agents"
DEFAULT_HOST_ADMISSION_TIMEOUT_S = 300.0
UNRECORDED_LEASE_GRACE_S = 120.0
SLOT_QUARANTINE_RETENTION_S = 300.0
# A slot directory that is empty, holds only unfinished lease temp files, or whose
# lease.json is zero-length, not a JSON object, or has no valid token, is reclaimed once
# it is this old. This version never publishes such a record (a slot appears with its
# lease in one rename), so one comes from a writer that died: power loss before the data
# reached disk, or a released-version launcher killed mid-acquire, before or after it
# created its temp file. An unreadable record (an I/O or permission error) is never
# reclaimed.
BAD_LEASE_RECORD_GRACE_S = 600.0
_CONTENTION_PRUNE_INTERVAL_S = 1.0

_LEASE_SCHEMA = "metaproc.runpool.host-admission/v1"
_LEASE_FILE_NAME = "lease.json"
_LEASE_TMP_PREFIX = f".{_LEASE_FILE_NAME}.tmp."
_LEASE_TMP_FILE_RE = re.compile(r"^\.lease\.json\.tmp\.[0-9a-f]{16}$")
# The temp file of metaproc v0.7.0's writer (strif's atomic_output_file): lease.json, a
# base36 uid, and ".partial".
_RELEASED_LEASE_TMP_FILE_RE = re.compile(r"^lease\.json[0-9a-z]{1,32}\.partial$")
_MAX_LEASE_FILE_BYTES = 262_144
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# Equal 7-byte tags across all four sidecars (.{slot}{tag}{24hex} = len(slot) + 32 bytes).
_STAGE_TAG = ".stage-"
_STALE_TAG = ".stale-"
_CLEAN_TAG = ".clean-"
_GUARD_TAG = ".guard-"
_STAGE_SIDECAR_RE = re.compile(r"^\.(slot-\d+)\.stage-([0-9a-f]{24})$")
_STALE_SIDECAR_RE = re.compile(r"^\.(slot-\d+)\.stale-([0-9a-f]{24})$")
_CLEAN_SIDECAR_RE = re.compile(r"^\.(slot-\d+)\.clean-([0-9a-f]{24})$")
_ANY_GUARD_RE = re.compile(r"^\..+\.guard-[0-9a-f]{24}$")
_PINNED_DIR_HANDLES = PINNED_DIR_HANDLES
_RECONCILE_ATTEMPTS = 3
_RECONCILE_POLL_S = 0.01


def _is_allowed_slot_extra_file(name: str) -> bool:
    """Return whether *name* is a lease temp file of this version or of v0.7.0."""
    return (
        _LEASE_TMP_FILE_RE.fullmatch(name) is not None
        or _RELEASED_LEASE_TMP_FILE_RE.fullmatch(name) is not None
    )


def _is_allowed_slot_entry(name: str) -> bool:
    return name == _LEASE_FILE_NAME or _is_allowed_slot_extra_file(name)


def _anchor_path_nofollow(path: Path) -> Path:
    if path.is_absolute():
        return path
    if path.drive:
        return Path(os.path.abspath(path))
    return Path(os.getcwd()) / path


type _LeaseReadResult = tuple[
    Literal["ok", "missing", "malformed", "error"], dict[str, object] | None, str
]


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
class _PendingRelease:
    """A lease a gate still has to release, and what to run once it is released."""

    lease: HostAdmissionLease
    on_released: Callable[[HostAdmissionLease], None] | None = None


class PendingReleases:
    """A set of leases still to be released, which the gates of one namespace can share.

    It holds each lease that an admission could not release, or may have committed
    without confirming it, keyed by (slot path, token), with the callback to run once
    the lease is released. A gate is bound to one set when it is created
    (``HostAdmissionGate(..., pending_releases=...)``) and keeps it for its whole life,
    so every gate created with the same set retries all of it before each scan of its
    ``acquire()``, and :meth:`HostAdmissionGate.defer_release` on any of them adds to it.
    ``release()`` reads only the lease and checks token and inode, so any gate may retry
    any entry and a retry never touches a successor.
    """

    def __init__(self, namespace_dir: Path) -> None:
        self.namespace_dir = namespace_dir
        """The namespace directory of every gate that shares this set."""
        self.entries: dict[tuple[str, str], _PendingRelease] = {}
        self.lock = threading.Lock()
        """Guards :attr:`entries`."""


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
        - ``unreadable``: the slot's record cannot be read safely. The gate reclaims
          it only when the record is torn (an empty slot directory, only unfinished
          lease temp files, or a ``lease.json`` that is empty, not a JSON object, or
          without a token) and older than ``BAD_LEASE_RECORD_GRACE_S``; any other
          unreadable slot stays until an operator removes it.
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
    kind: Literal["absent", "valid", "unexpected"]
    dev: int = 0
    ino: int = 0
    mtime: float = 0.0
    payload: dict[str, object] | None = None
    detail: str = ""
    # Set for a slot directory that is empty or whose lease.json is malformed (see
    # BAD_LEASE_RECORD_GRACE_S); None for valid, absent, and unreadable slots.
    bad_record: Literal["empty", "malformed"] | None = None

    @property
    def safe_token(self) -> str | None:
        """Return the record's token, or the inode-derived stand-in for a malformed record."""
        if self.bad_record == "malformed":
            return _bad_record_token(self.ino) if self.ino != 0 else None
        raw = self.payload.get("token") if self.payload is not None else None
        return raw if isinstance(raw, str) and _SAFE_TOKEN_RE.fullmatch(raw) else None


def _bad_record_token(ino: int) -> str:
    """Return the stand-in token that names a slot directory holding a malformed lease.

    A malformed ``lease.json`` has no usable token, so its reclaim guard and tombstone
    are named after the directory's inode, which ``rename`` preserves. Every reclaimer
    derives the same name, so a late reclaimer's rename collides with the first one's
    tombstone, as for valid records, and a pruner can check a tombstone against its
    own inode.
    """
    return hashlib.sha256(f"bad-record:{ino}".encode()).hexdigest()[:24]


def _malformed_record_matches(
    dir_fd: int, *, expected_token: str | None, allow_empty: bool
) -> bool:
    """Return whether a sidecar holding a malformed lease may be treated as verified.

    Expired stages and detached cleanup directories (``allow_empty``) are private to
    this module, so a torn record there is garbage. A tombstone must carry the
    stand-in token of its own inode.
    """
    if allow_empty:
        return True
    return (
        expected_token is not None and _bad_record_token(os.fstat(dir_fd).st_ino) == expected_token
    )


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _parse_json_mapping(raw: bytes) -> dict[str, object] | None:
    try:
        decoded = cast(object, json.loads(raw.decode("utf-8")))
    except UnicodeDecodeError, ValueError, RecursionError:
        # RecursionError: deeply nested JSON within the size cap is a corrupt record,
        # not a crash; callers only expect OSError.
        return None
    if not isinstance(decoded, dict):
        return None
    return {str(key): value for key, value in cast("dict[object, object]", decoded).items()}


def _write_bytes_create_only(path: Path, encoded: bytes, *, dir_fd: int | None = None) -> None:
    write_bytes_create_only(path, encoded, dir_fd=dir_fd)


def _touch_dir_nofollow(path: Path, *, deadline: float | None = None) -> None:
    with contextlib.suppress(OSError):
        if _PINNED_DIR_HANDLES and os.utime in os.supports_fd:
            fd = open_dir_nofollow(path)
            try:
                retry_windows_permission_error(
                    functools.partial(os.utime, fd, None), deadline=deadline
                )
            finally:
                os.close(fd)
        else:
            st = os.lstat(path)
            if not is_symlink_or_reparse_point(st) and stat.S_ISDIR(st.st_mode):
                if os.utime in os.supports_follow_symlinks:
                    retry_windows_permission_error(
                        functools.partial(os.utime, path, None, follow_symlinks=False),
                        deadline=deadline,
                    )
                else:
                    retry_windows_permission_error(
                        functools.partial(os.utime, path, None), deadline=deadline
                    )


def _restore_dir_mtime_if_same_inode(
    path: Path,
    expected_dev: int,
    expected_ino: int,
    mtime: float,
    *,
    deadline: float | None = None,
) -> None:
    with contextlib.suppress(OSError):
        if _PINNED_DIR_HANDLES and os.utime in os.supports_fd:
            fd = open_dir_nofollow(path)
            try:
                fst = os.fstat(fd)
                if expected_ino == 0 or (fst.st_dev, fst.st_ino) == (expected_dev, expected_ino):
                    retry_windows_permission_error(
                        functools.partial(os.utime, fd, (mtime, mtime)), deadline=deadline
                    )
            finally:
                os.close(fd)
        else:
            st = os.lstat(path)
            if (
                not is_symlink_or_reparse_point(st)
                and stat.S_ISDIR(st.st_mode)
                and (expected_ino == 0 or (st.st_dev, st.st_ino) == (expected_dev, expected_ino))
            ):
                retry_windows_permission_error(
                    functools.partial(os.utime, path, (mtime, mtime)), deadline=deadline
                )


def _read_lease_from_fd(dir_fd: int, *, strict: bool = False) -> _LeaseReadResult:
    """Read ``lease.json`` from pinned *dir_fd* without following symlinks or blocking on FIFOs.

    Returns ``"missing"`` when there is no ``lease.json``, ``"malformed"`` when it is a
    readable regular file that is empty or not a JSON object, and ``"error"`` when it
    cannot be read safely. With *strict*, open and read errors other than ``ENOENT``
    raise instead of returning ``"error"``.
    """
    try:
        fd = os.open(
            _LEASE_FILE_NAME, os.O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK, dir_fd=dir_fd
        )
    except FileNotFoundError:
        return "missing", None, f"slot directory is missing {_LEASE_FILE_NAME}"
    except OSError as exc:
        if strict:
            raise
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
        if strict:
            raise
        return "error", None, f"cannot read {_LEASE_FILE_NAME!r}: {exc}"
    finally:
        os.close(fd)
    payload = _parse_json_mapping(bytes(raw))
    if payload is not None:
        tok = payload.get("token")
        if isinstance(tok, str) and _SAFE_TOKEN_RE.fullmatch(tok):
            return "ok", payload, ""
        # Every writer records a token, so a record without one is torn or foreign.
        return "malformed", None, f"{_LEASE_FILE_NAME!r} has no valid token"
    if not raw:
        return "malformed", None, f"{_LEASE_FILE_NAME!r} is empty"
    return "malformed", None, f"invalid {_LEASE_FILE_NAME!r}"


def _only_lease_temp_files(names: list[str], dir_fd: int) -> bool:
    """Return whether *names* are regular lease temp files only (a torn, unpublished lease)."""
    if not names:
        return False
    for name in names:
        if not _is_allowed_slot_extra_file(name):
            return False
        if not stat.S_ISREG(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
            return False
    return True


def _win_slot_path_still_matches(
    slot_dir: Path, st: os.stat_result, *, raise_on_error: bool = False
) -> bool:
    try:
        live = os.lstat(slot_dir)
    except FileNotFoundError:
        return False
    except OSError:
        if raise_on_error:
            raise
        return False
    return (
        not is_symlink_or_reparse_point(live)
        and stat.S_ISDIR(live.st_mode)
        and (st.st_ino == 0 or (live.st_dev, live.st_ino) == (st.st_dev, st.st_ino))
    )


def _inspect_slot_dir(
    slot_dir: Path, *, raise_on_error: bool = False, strict_lease: bool = False
) -> _SlotInspection:
    """Inspect *slot_dir* through a pinned handle without following symlinks.

    *raise_on_error* raises on I/O errors while opening the directory; *strict_lease*
    also raises on errors opening or reading its ``lease.json``.
    """
    if _PINNED_DIR_HANDLES:
        try:
            dir_fd = open_dir_nofollow(slot_dir)
        except FileNotFoundError:
            return _SlotInspection(kind="absent")
        except NotADirectoryError:
            detail = "slot path is not a directory"
            with contextlib.suppress(OSError):
                if stat.S_ISLNK(os.lstat(slot_dir).st_mode):
                    detail = "slot path is a symlink"
            return _SlotInspection(kind="unexpected", detail=detail)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return _SlotInspection(kind="unexpected", detail="slot path is a symlink")
            if raise_on_error:
                raise
            return _SlotInspection(kind="unexpected", detail=str(exc))
        try:
            fst = os.fstat(dir_fd)
            status, payload, detail = _read_lease_from_fd(dir_fd, strict=strict_lease)
            if not dir_handle_matches_live_path(slot_dir, dir_fd, fst, raise_on_error=True):
                return _SlotInspection(kind="absent")
            if status != "ok" or payload is None:
                bad_record: Literal["empty", "malformed"] | None = None
                if status == "malformed":
                    bad_record = "malformed"
                elif status == "missing":
                    names = os.listdir(dir_fd)
                    if not names:
                        bad_record = "empty"
                        detail = "slot directory is empty"
                    elif _only_lease_temp_files(names, dir_fd):
                        bad_record = "malformed"
                        detail = f"slot directory holds only an unfinished {_LEASE_FILE_NAME}"
                return _SlotInspection(
                    "unexpected",
                    fst.st_dev,
                    fst.st_ino,
                    fst.st_mtime,
                    detail=detail,
                    bad_record=bad_record,
                )
            return _SlotInspection("valid", fst.st_dev, fst.st_ino, fst.st_mtime, payload=payload)
        except FileNotFoundError:
            return _SlotInspection(kind="absent")
        except OSError as exc:
            if raise_on_error:
                raise
            return _SlotInspection(kind="unexpected", detail=str(exc))
        finally:
            os.close(dir_fd)

    try:  # pragma: no cover -- Windows fallback
        st = os.lstat(slot_dir)
    except FileNotFoundError:
        return _SlotInspection(kind="absent")
    except OSError as exc:
        if raise_on_error:
            raise
        return _SlotInspection(kind="unexpected", detail=str(exc))
    if is_symlink_or_reparse_point(st):
        return _SlotInspection(kind="unexpected", detail="slot path is a symlink or reparse point")
    if not stat.S_ISDIR(st.st_mode):
        return _SlotInspection(kind="unexpected", detail="slot path is not a directory")

    def _still_matches() -> bool:
        return _win_slot_path_still_matches(slot_dir, st, raise_on_error=True)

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
            fst = os.fstat(f.fileno())
            if not stat.S_ISREG(fst.st_mode):
                if not _still_matches():
                    return _SlotInspection(kind="absent")
                return _SlotInspection(
                    "unexpected",
                    st.st_dev,
                    st.st_ino,
                    st.st_mtime,
                    detail=f"invalid {_LEASE_FILE_NAME}",
                )
            raw = f.read(_MAX_LEASE_FILE_BYTES + 1)
    except FileNotFoundError:
        try:
            matched = _still_matches()
        except OSError as exc:
            if raise_on_error:
                raise
            return _SlotInspection("unexpected", st.st_dev, st.st_ino, st.st_mtime, detail=str(exc))
        if not matched:
            return _SlotInspection(kind="absent")
        return _SlotInspection(
            "unexpected",
            st.st_dev,
            st.st_ino,
            st.st_mtime,
            detail=f"slot directory is missing {_LEASE_FILE_NAME}",
        )
    except OSError as exc:
        try:
            matched = _still_matches()
        except OSError as lstat_exc:
            if raise_on_error:
                raise
            return _SlotInspection(
                "unexpected", st.st_dev, st.st_ino, st.st_mtime, detail=str(lstat_exc)
            )
        if not matched:
            return _SlotInspection(kind="absent")
        if raise_on_error:
            raise
        return _SlotInspection("unexpected", st.st_dev, st.st_ino, st.st_mtime, detail=str(exc))
    try:
        matched = _still_matches()
    except OSError as exc:
        if raise_on_error:
            raise
        return _SlotInspection("unexpected", st.st_dev, st.st_ino, st.st_mtime, detail=str(exc))
    if not matched:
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


def _refresh_verified_slot_dir_mtime(
    slot_dir: Path,
    *,
    expected_dev: int,
    expected_ino: int,
    expected_token: str,
    deadline: float | None = None,
    raise_on_error: bool = False,
) -> Literal["ok", "absent", "changed", "failed"]:
    """Refresh *slot_dir*'s mtime only while it still names the verified inode and token.

    Only ``FileNotFoundError`` returns ``"absent"``; ``ESTALE`` and all other
    I/O errors return ``"failed"`` (or propagate when *raise_on_error* is True).
    """
    if _PINNED_DIR_HANDLES and os.utime in os.supports_fd:
        try:
            dir_fd = open_dir_nofollow(slot_dir)
        except FileNotFoundError:
            return "absent"
        except NotADirectoryError:
            if raise_on_error:
                raise
            return "changed"
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                if raise_on_error:
                    raise
                return "changed"
            if raise_on_error:
                raise
            return "failed"
        try:
            fst = os.fstat(dir_fd)
            if expected_ino != 0 and (fst.st_dev, fst.st_ino) != (expected_dev, expected_ino):
                return "changed"
            status, payload, detail = _read_lease_from_fd(dir_fd)
            if status == "missing" and _only_lease_temp_files(os.listdir(dir_fd), dir_fd):
                status = "malformed"
            if not dir_handle_matches_live_path(slot_dir, dir_fd, fst, raise_on_error=True):
                return "changed"
            if status == "malformed":
                if _bad_record_token(fst.st_ino) != expected_token:
                    return "changed"
            elif status != "ok" or payload is None:
                if raise_on_error:
                    raise OSError(f"refusing to refresh slot path {slot_dir}: {detail}")
                return "failed"
            elif payload.get("token") != expected_token:
                return "changed"
            retry_windows_permission_error(
                functools.partial(os.utime, dir_fd, None), deadline=deadline
            )
            return "ok"
        except FileNotFoundError:
            return "absent"
        except OSError:
            if raise_on_error:
                raise
            return "failed"
        finally:
            os.close(dir_fd)

    try:  # pragma: no cover -- Windows fallback
        st = os.lstat(slot_dir)
    except FileNotFoundError:
        return "absent"
    except OSError:
        if raise_on_error:
            raise
        return "failed"
    if is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
        if raise_on_error:
            raise NotADirectoryError(f"refusing to refresh non-directory slot path {slot_dir}")
        return "changed"
    if expected_ino != 0 and (st.st_dev, st.st_ino) != (expected_dev, expected_ino):
        return "changed"
    status, raw, detail = read_regular_file_nofollow(
        slot_dir / _LEASE_FILE_NAME, max_bytes=_MAX_LEASE_FILE_BYTES
    )
    try:
        still_matches = _win_slot_path_still_matches(slot_dir, st, raise_on_error=True)
    except OSError:
        if raise_on_error:
            raise
        return "failed"
    if not still_matches:
        return "changed"
    if status != "ok" or raw is None:
        if raise_on_error:
            raise OSError(f"refusing to refresh slot path {slot_dir}: {detail}")
        return "failed"
    payload = _parse_json_mapping(raw)
    if payload is None:
        if raise_on_error:
            raise OSError(f"refusing to refresh slot path {slot_dir}: invalid {_LEASE_FILE_NAME}")
        return "failed"
    if payload.get("token") != expected_token:
        return "changed"
    try:
        if os.utime in os.supports_follow_symlinks:
            retry_windows_permission_error(
                functools.partial(os.utime, slot_dir, None, follow_symlinks=False),
                deadline=deadline,
            )
        else:
            retry_windows_permission_error(
                functools.partial(os.utime, slot_dir, None), deadline=deadline
            )
        return "ok"
    except FileNotFoundError:
        return "absent"
    except OSError:
        if raise_on_error:
            raise
        return "failed"


# --- Sidecar verification & reclaim hazard-pointer guards ---


def _is_valid_sidecar_lease(
    payload: Mapping[str, object],
    *,
    slot_name: str,
    expected_token: str | None,
) -> bool:
    if payload.get("schema") != _LEASE_SCHEMA:
        return False
    slot_id = payload.get("slot_id")
    if isinstance(slot_id, bool) or not isinstance(slot_id, int) or f"slot-{slot_id}" != slot_name:
        return False
    tok = payload.get("token")
    if not isinstance(tok, str) or not _SAFE_TOKEN_RE.fullmatch(tok):
        return False
    if expected_token is not None and tok != expected_token:
        return False
    raw_slot_name = payload.get("slot_name")
    return isinstance(raw_slot_name, str) and raw_slot_name == slot_name


def _parse_slot_reclaim_guard(
    raw: bytes, *, expected_slot_name: str | None = None
) -> dict[str, object] | None:
    guard = _parse_json_mapping(raw)
    if guard is None:
        return None
    version = guard.get("version")
    if isinstance(version, bool) or version != 2:
        return None
    if guard.get("kind") != "reclaim_guard":
        return None
    raw_slot_name = guard.get("slot_name")
    if not isinstance(raw_slot_name, str) or not raw_slot_name:
        return None
    if expected_slot_name is not None and raw_slot_name != expected_slot_name:
        return None
    target_token = guard.get("target_token")
    if not isinstance(target_token, str) or not _SAFE_TOKEN_RE.fullmatch(target_token):
        return None
    host = guard.get("host")
    if not isinstance(host, str) or not host:
        return None
    pid = guard.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    return guard


def _read_slot_reclaim_guard_file(
    name: Path | str, *, parent_fd: int | None = None
) -> tuple[Literal["ok", "absent", "unreadable"], bytes | None]:
    """Read a guard file fail-closed: only ``FileNotFoundError`` returns ``"absent"``."""
    status, raw, _detail = read_regular_file_nofollow(
        name, max_bytes=_MAX_LEASE_FILE_BYTES, dir_fd=parent_fd
    )
    if status == "missing":
        return "absent", None
    if status != "ok" or raw is None:
        return "unreadable", None
    return "ok", raw


def _probe_slot_reclaim_guard_liveness(guard: Mapping[str, object]) -> bool | None:
    """Judge a guard's writer by the scoped liveness rule, like a slot's owner."""
    return probe_process_liveness(
        pid=guard.get("pid"),
        host=_text_or_none(guard.get("host")),
        machine_id=_text_or_none(guard.get("machine_id")),
        boot_id=_text_or_none(guard.get("boot_id")),
        pidns=_text_or_none(guard.get("pidns")),
        timens=_text_or_none(guard.get("timens")),
        instance_id=_text_or_none(guard.get("instance_id")),
        create_time=parse_float(guard.get("create_time")),
        start_ticks=guard.get("start_ticks"),
        require_host=True,
        require_boot_id=True,
        require_pidns=True,
    )


def _inspect_slot_sidecar_dir(
    sidecar_path: Path,
    *,
    slot_name: str,
    expected_token: str | None,
    allow_empty: bool,
) -> Literal["verified", "empty", "skip"]:
    """Inspect a candidate slot sidecar directory without modifying anything."""
    if _PINNED_DIR_HANDLES:
        try:
            dir_fd = open_dir_nofollow(sidecar_path)
        except OSError:
            return "skip"
        try:
            entries = os.listdir(dir_fd)
            if not entries:
                return "empty" if allow_empty else "skip"
            if any(not _is_allowed_slot_entry(name) for name in entries):
                return "skip"
            for name in entries:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    return "skip"
            status, payload, _detail = _read_lease_from_fd(dir_fd)
            if status == "missing":
                # Only lease temp files: a torn record, judged like a malformed lease.
                status = "malformed"
            if status == "malformed":
                return (
                    "verified"
                    if _malformed_record_matches(
                        dir_fd, expected_token=expected_token, allow_empty=allow_empty
                    )
                    else "skip"
                )
            if status != "ok" or payload is None:
                return "skip"
            return (
                "verified"
                if _is_valid_sidecar_lease(
                    payload,
                    slot_name=slot_name,
                    expected_token=expected_token,
                )
                else "skip"
            )
        except OSError:
            return "skip"
        finally:
            os.close(dir_fd)

    try:  # pragma: no cover -- Windows fallback
        st = os.lstat(sidecar_path)
    except OSError:
        return "skip"
    if is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
        return "skip"
    try:
        with os.scandir(sidecar_path) as it:
            entries = [e.name for e in it]
    except OSError:
        return "skip"
    if not _win_slot_path_still_matches(sidecar_path, st):
        return "skip"
    if not entries:
        return "empty" if allow_empty else "skip"
    if any(not _is_allowed_slot_entry(name) for name in entries):
        return "skip"
    if _LEASE_FILE_NAME not in entries:
        return "skip"
    for name in entries:
        try:
            fst = os.lstat(sidecar_path / name)
        except OSError:
            return "skip"
        if is_symlink_or_reparse_point(fst) or not stat.S_ISREG(fst.st_mode):
            return "skip"
    status, raw, _detail = read_regular_file_nofollow(
        sidecar_path / _LEASE_FILE_NAME, max_bytes=_MAX_LEASE_FILE_BYTES
    )
    if not _win_slot_path_still_matches(sidecar_path, st) or status != "ok" or raw is None:
        return "skip"
    payload = _parse_json_mapping(raw)
    if payload is None:
        return "skip"
    return (
        "verified"
        if _is_valid_sidecar_lease(
            payload,
            slot_name=slot_name,
            expected_token=expected_token,
        )
        else "skip"
    )


def _remove_verified_slot_cleanup_dir(
    cleanup_path: Path,
    *,
    slot_name: str,
    expected_token: str | None,
    allow_empty: bool,
) -> bool:
    """Re-verify strict ownership invariants on a detached ``.clean-*`` slot dir and remove it."""
    if _PINNED_DIR_HANDLES:
        try:
            dir_fd = open_dir_nofollow(cleanup_path)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        try:
            entries = os.listdir(dir_fd)
            if not entries:
                if not allow_empty:
                    return False
            else:
                if any(not _is_allowed_slot_entry(name) for name in entries):
                    return False
                for name in entries:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                    if not stat.S_ISREG(st.st_mode):
                        return False
                status, payload, _detail = _read_lease_from_fd(dir_fd)
                if status == "missing":
                    # Only lease temp files: a torn record, judged like a malformed lease.
                    status = "malformed"
                if status == "malformed":
                    if not _malformed_record_matches(
                        dir_fd, expected_token=expected_token, allow_empty=allow_empty
                    ):
                        return False
                elif (
                    status != "ok"
                    or payload is None
                    or not _is_valid_sidecar_lease(
                        payload,
                        slot_name=slot_name,
                        expected_token=expected_token,
                    )
                ):
                    return False
                for name in entries:
                    with contextlib.suppress(FileNotFoundError):
                        retry_windows_permission_error(
                            functools.partial(os.unlink, name, dir_fd=dir_fd)
                        )
        except OSError:
            return False
        finally:
            os.close(dir_fd)
    else:  # pragma: no cover -- Windows fallback
        state = _inspect_slot_sidecar_dir(
            cleanup_path,
            slot_name=slot_name,
            expected_token=expected_token,
            allow_empty=allow_empty,
        )
        if state == "skip":
            return False
        if state == "verified":
            remove_flat_lock_dir(
                cleanup_path,
                _LEASE_FILE_NAME,
                is_allowed_extra_file=_is_allowed_slot_extra_file,
            )
            return True
    with contextlib.suppress(FileNotFoundError):
        retry_windows_permission_error(functools.partial(os.rmdir, cleanup_path))
    return True


def _prune_verified_slot_sidecar_dir(
    sidecar_path: Path,
    *,
    namespace_dir: Path,
    slot_name: str,
    expected_token: str | None,
    allow_empty: bool,
) -> None:
    """Verify strict ownership invariants, atomically detach to ``.clean-<24hex>``, then remove."""
    state = _inspect_slot_sidecar_dir(
        sidecar_path,
        slot_name=slot_name,
        expected_token=expected_token,
        allow_empty=allow_empty,
    )
    if state == "skip":
        return
    cleanup_path = namespace_dir / f".{slot_name}{_CLEAN_TAG}{secrets.token_hex(12)}"
    try:
        retry_windows_permission_error(functools.partial(os.rename, sidecar_path, cleanup_path))
    except FileNotFoundError:
        return
    except OSError:
        return
    _remove_verified_slot_cleanup_dir(
        cleanup_path,
        slot_name=slot_name,
        expected_token=expected_token,
        allow_empty=allow_empty,
    )


def _publish_slot_reclaim_guard(
    slot_dir: Path, target_token: str, *, deadline: float | None = None
) -> Path:
    ident = current_process_identity()
    encoded = json.dumps(
        {
            "version": 2,
            "kind": "reclaim_guard",
            "slot_name": slot_dir.name,
            "target_token": target_token,
            "host": ident.host,
            "machine_id": ident.machine_id,
            "boot_id": ident.boot_id,
            "pidns": ident.pidns,
            "timens": ident.timens,
            "instance_id": ident.instance_id,
            "pid": ident.pid,
            "create_time": ident.create_time,
            "start_ticks": ident.start_ticks,
        },
        sort_keys=True,
    ).encode("utf-8")
    tmp_path = slot_dir.parent / f".{slot_dir.name}{_CLEAN_TAG}{secrets.token_hex(12)}"
    guard_path = slot_dir.parent / f".{slot_dir.name}{_GUARD_TAG}{secrets.token_hex(12)}"
    atomic_publish_regular_file(tmp_path, guard_path, encoded, deadline=deadline)
    return guard_path


def _unlink_reclaim_guard(guard_path: Path) -> None:
    with contextlib.suppress(FileNotFoundError, OSError):
        retry_windows_permission_error(functools.partial(os.unlink, guard_path))


_warned_guard_paths: set[str] = set()


_UNRECOGNIZED_GUARD_MESSAGE = (
    "Slot reclaim guard in an unrecognized format blocks tombstone pruning; "
    "delete it if no launcher is running"
)


def _warn_guard_once(guard_path: Path, message: str) -> None:
    """Log *message* about *guard_path* once per process."""
    key = str(guard_path)
    if key in _warned_guard_paths:
        return
    _warned_guard_paths.add(key)
    log.warning("%s: %s", message, guard_path)


def _guard_is_older_than(
    name: Path | str, cutoff_s: float | None, *, parent_fd: int | None = None
) -> bool:
    """Return whether a regular-file guard's mtime is before *cutoff_s* (server clock)."""
    if cutoff_s is None:
        return False
    try:
        st = (
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if parent_fd is not None
            else os.lstat(name)
        )
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff_s


def _scan_slot_reclaim_guards(
    namespace_dir: Path,
    *,
    exclude_names: frozenset[str] = frozenset(),
    invalid_cutoff_s: float | None = None,
) -> tuple[set[str], bool]:
    """Freshly scan *namespace_dir* for ANY ``.<any>.guard-<24hex>`` hazard pointers by token.

    Matches across all basename spellings/casings so mixed-case aliases on
    case-insensitive volumes cannot hide an active guard. Returns
    ``(blocked_tokens, block_all)``. Proven-dead local guards are unlinked;
    live, remote, unknown, symlink, or unreadable guards (including ``ESTALE``)
    fail closed and are left intact, with one warning per guard per process.

    A guard that is empty, not JSON, or not a JSON object is torn: guards are
    published by renaming a complete file, so only a writer that died before its data
    reached disk leaves one. It fails closed while young; once its mtime is before
    *invalid_cutoff_s* (the pruner passes its retention cutoff) it is unlinked, so one
    torn guard cannot stop tombstone pruning for the whole namespace for good. A JSON
    object that is not a guard this version reads (another format version, say) may
    protect a live actor, so it keeps blocking, with one warning.
    """
    blocked_tokens: set[str] = set()
    block_all = False

    def _invalid_guard(name: Path | str, guard_path: Path, parent_fd: int | None) -> bool:
        """Handle a guard that is not a valid record; return True if it still blocks."""
        if _guard_is_older_than(name, invalid_cutoff_s, parent_fd=parent_fd):
            try:
                if parent_fd is not None:
                    os.unlink(name, dir_fd=parent_fd)
                else:  # pragma: no cover -- Windows fallback
                    retry_windows_permission_error(functools.partial(os.unlink, guard_path))
            except FileNotFoundError:
                return False
            except OSError:
                _warn_guard_once(guard_path, "Cannot remove expired malformed slot reclaim guard")
                return True
            log.warning("Removed expired malformed slot reclaim guard %s", guard_path)
            return False
        _warn_guard_once(
            guard_path,
            "Malformed slot reclaim guard blocks tombstone pruning until it expires",
        )
        return True

    if _PINNED_DIR_HANDLES:
        try:
            parent_fd = open_parent_dir(namespace_dir)
        except OSError:
            return set(), True
        try:
            try:
                guard_names = [
                    name
                    for name in os.listdir(parent_fd)
                    if name not in exclude_names and _ANY_GUARD_RE.fullmatch(name) is not None
                ]
            except OSError:
                return set(), True
            for name in guard_names:
                guard_path = namespace_dir / name
                status, raw = _read_slot_reclaim_guard_file(name, parent_fd=parent_fd)
                if status == "absent":
                    continue
                if status != "ok" or raw is None:
                    _warn_guard_once(
                        guard_path,
                        "Unreadable slot reclaim guard blocks tombstone pruning; "
                        "delete it if no launcher is running",
                    )
                    block_all = True
                    continue
                guard = _parse_slot_reclaim_guard(raw)
                if guard is None:
                    if _parse_json_mapping(raw) is not None:
                        # A JSON object, just not a guard this version reads (another
                        # version, say): it may protect a live actor, so it keeps blocking.
                        _warn_guard_once(guard_path, _UNRECOGNIZED_GUARD_MESSAGE)
                        block_all = True
                    elif _invalid_guard(name, guard_path, parent_fd):
                        block_all = True
                    continue
                target_token = cast(str, guard["target_token"])
                if _probe_slot_reclaim_guard_liveness(guard) is False:
                    try:
                        retry_windows_permission_error(
                            functools.partial(os.unlink, name, dir_fd=parent_fd)
                        )
                    except FileNotFoundError:
                        pass
                    except OSError:
                        blocked_tokens.add(target_token)
                else:
                    blocked_tokens.add(target_token)
        finally:
            os.close(parent_fd)
        return blocked_tokens, block_all

    try:  # pragma: no cover -- Windows fallback
        with os.scandir(namespace_dir) as entries:
            guard_paths = [
                Path(e.path)
                for e in entries
                if e.name not in exclude_names and _ANY_GUARD_RE.fullmatch(e.name) is not None
            ]
    except OSError:
        return set(), True
    for guard_path in guard_paths:  # pragma: no cover -- Windows fallback
        status, raw = _read_slot_reclaim_guard_file(guard_path)
        if status == "absent":
            continue
        if status != "ok" or raw is None:
            _warn_guard_once(
                guard_path,
                "Unreadable slot reclaim guard blocks tombstone pruning; "
                "delete it if no launcher is running",
            )
            block_all = True
            continue
        guard = _parse_slot_reclaim_guard(raw)
        if guard is None:
            if _parse_json_mapping(raw) is not None:
                _warn_guard_once(guard_path, _UNRECOGNIZED_GUARD_MESSAGE)
                block_all = True
                continue
            try:
                st = os.lstat(guard_path)
            except OSError:
                block_all = True
                continue
            if is_symlink_or_reparse_point(st) or _invalid_guard(guard_path, guard_path, None):
                block_all = True
            continue
        target_token = cast(str, guard["target_token"])
        if _probe_slot_reclaim_guard_liveness(guard) is False:
            try:
                st = os.lstat(guard_path)
                if is_symlink_or_reparse_point(st) or not stat.S_ISREG(st.st_mode):
                    block_all = True
                    continue
                retry_windows_permission_error(functools.partial(os.unlink, guard_path))
            except FileNotFoundError:
                pass
            except OSError:
                blocked_tokens.add(target_token)
        else:
            blocked_tokens.add(target_token)
    return blocked_tokens, block_all


def _prune_expired_cleanup_guard_files(
    namespace_dir: Path, cleanup_files: list[tuple[Path, str]]
) -> None:
    """Unlink expired ``.slot-N.clean-<24hex>`` regular files, whatever they hold.

    These are guard temp files: a guard is written there and renamed to its
    ``.guard-`` name, and nothing reads the temp name. One older than the retention
    period was left by a writer that died before its rename, possibly before its data
    reached disk, so its content does not matter.
    """
    if _PINNED_DIR_HANDLES:
        try:
            parent_fd = open_parent_dir(namespace_dir)
        except OSError:
            return
        try:
            for file_path, _slot_name in cleanup_files:
                with contextlib.suppress(FileNotFoundError, OSError):
                    st = os.stat(file_path.name, dir_fd=parent_fd, follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode):
                        retry_windows_permission_error(
                            functools.partial(os.unlink, file_path.name, dir_fd=parent_fd)
                        )
        finally:
            os.close(parent_fd)
        return

    for file_path, _slot_name in cleanup_files:  # pragma: no cover -- Windows fallback
        with contextlib.suppress(FileNotFoundError, OSError):
            st = os.lstat(file_path)
            if not is_symlink_or_reparse_point(st) and stat.S_ISREG(st.st_mode):
                retry_windows_permission_error(functools.partial(os.unlink, file_path))


def _prune_expired_slot_sidecars(
    namespace_dir: Path,
    retention_s: float,
    *,
    now_s: float | None = None,
    exclude_names: frozenset[str] = frozenset(),
) -> None:
    """Safely prune expired verified slot sidecars in *namespace_dir*."""
    resolved_now = now_s
    expired_stages: list[tuple[Path, str, str]] = []
    expired_stales: list[tuple[Path, str, str]] = []
    expired_cleanup_dirs: list[tuple[Path, str]] = []
    expired_cleanup_files: list[tuple[Path, str]] = []
    saw_guard = False

    try:
        with os.scandir(namespace_dir) as entries:
            for entry in entries:
                name = entry.name
                if name in exclude_names:
                    continue
                if _ANY_GUARD_RE.fullmatch(name) is not None:
                    saw_guard = True
                    continue
                stage_m = _STAGE_SIDECAR_RE.fullmatch(name)
                stale_m = None if stage_m else _STALE_SIDECAR_RE.fullmatch(name)
                clean_m = None if (stage_m or stale_m) else _CLEAN_SIDECAR_RE.fullmatch(name)
                if stage_m is None and stale_m is None and clean_m is None:
                    continue
                if entry.is_symlink():
                    continue
                with contextlib.suppress(OSError):
                    entry_st = entry.stat(follow_symlinks=False)
                    if is_symlink_or_reparse_point(entry_st):
                        continue
                    if stat.S_ISDIR(entry_st.st_mode):
                        if resolved_now is None:
                            resolved_now = probe_fs_now(namespace_dir)
                        if (resolved_now - entry_st.st_mtime) <= retention_s:
                            continue
                        entry_path = Path(entry.path)
                        if stage_m is not None:
                            expired_stages.append((entry_path, stage_m.group(1), stage_m.group(2)))
                        elif stale_m is not None:
                            expired_stales.append((entry_path, stale_m.group(1), stale_m.group(2)))
                        elif clean_m is not None:
                            expired_cleanup_dirs.append((entry_path, clean_m.group(1)))
                    elif clean_m is not None and stat.S_ISREG(entry_st.st_mode):
                        if resolved_now is None:
                            resolved_now = probe_fs_now(namespace_dir)
                        if (resolved_now - entry_st.st_mtime) > retention_s:
                            expired_cleanup_files.append((Path(entry.path), clean_m.group(1)))
    except OSError:
        log.debug("Could not scan %s for expired slot sidecars", namespace_dir, exc_info=True)
        return

    blocked_tokens: set[str] = set()
    block_all = False
    invalid_cutoff_s: float | None = None
    if expired_stales or saw_guard:
        if resolved_now is None:
            with contextlib.suppress(OSError):
                resolved_now = probe_fs_now(namespace_dir)
        invalid_cutoff_s = None if resolved_now is None else resolved_now - retention_s
        blocked_tokens, block_all = _scan_slot_reclaim_guards(
            namespace_dir, invalid_cutoff_s=invalid_cutoff_s
        )

    for stage_path, slot_name, suffix_token in expired_stages:
        with contextlib.suppress(OSError):
            _prune_verified_slot_sidecar_dir(
                stage_path,
                namespace_dir=namespace_dir,
                slot_name=slot_name,
                expected_token=suffix_token,
                allow_empty=True,
            )

    for cleanup_dir, slot_name in expired_cleanup_dirs:
        with contextlib.suppress(OSError):
            _remove_verified_slot_cleanup_dir(
                cleanup_dir,
                slot_name=slot_name,
                expected_token=None,
                allow_empty=True,
            )

    if expired_cleanup_files:
        _prune_expired_cleanup_guard_files(namespace_dir, expired_cleanup_files)

    if not block_all:
        for stale_path, slot_name, suffix_token in expired_stales:
            if suffix_token in blocked_tokens:
                continue
            try:
                prune_guard = _publish_slot_reclaim_guard(namespace_dir / slot_name, suffix_token)
            except OSError:
                continue
            try:
                re_blocked, re_block_all = _scan_slot_reclaim_guards(
                    namespace_dir,
                    exclude_names=frozenset({prune_guard.name}),
                    invalid_cutoff_s=invalid_cutoff_s,
                )
                if re_block_all or suffix_token in re_blocked:
                    continue
                with contextlib.suppress(OSError):
                    _prune_verified_slot_sidecar_dir(
                        stale_path,
                        namespace_dir=namespace_dir,
                        slot_name=slot_name,
                        expected_token=suffix_token,
                        allow_empty=False,
                    )
            finally:
                _unlink_reclaim_guard(prune_guard)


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
    """Quarantine a proven-dead slot under a reclaim guard to ``.slot-<id>.stale-<token>``.

    A slot with a malformed lease is quarantined under its inode-derived stand-in token.
    """
    token = inspection.safe_token
    if token is None:
        return False
    tombstone = slot_dir.parent / f".{slot_dir.name}{_STALE_TAG}{token}"
    effective_deadline = time.monotonic() + WIN_PERMISSION_RETRY_S if deadline is None else deadline
    try:
        guard_path = _publish_slot_reclaim_guard(slot_dir, token, deadline=effective_deadline)
    except OSError as exc:
        log.debug("Could not publish reclaim guard for slot %s: %s", slot_dir, exc)
        return False
    try:
        while True:
            cur_insp = _inspect_slot_dir(slot_dir)
            if cur_insp.kind == "absent":
                return True
            if cur_insp.safe_token != token:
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
            refresh = _refresh_verified_slot_dir_mtime(
                slot_dir,
                expected_dev=cur_insp.dev,
                expected_ino=cur_insp.ino,
                expected_token=token,
                deadline=effective_deadline,
                raise_on_error=False,
            )
            if refresh == "absent":
                return True
            if refresh != "ok":
                return False
            try:
                os.rename(slot_dir, tombstone)
            except FileNotFoundError:
                return True
            except PermissionError as exc:
                if (
                    sys.platform != "win32"
                    or (remaining := effective_deadline - time.monotonic()) <= 0
                ):
                    log.debug("Could not quarantine slot %s -> %s: %s", slot_dir, tombstone, exc)
                    return False
                time.sleep(min(WIN_PERMISSION_RETRY_POLL_S, remaining))
                continue
            except FileExistsError:
                _restore_dir_mtime_if_same_inode(
                    slot_dir,
                    cur_insp.dev,
                    cur_insp.ino,
                    cur_insp.mtime,
                    deadline=effective_deadline,
                )
                return False
            except OSError as exc:
                if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                    _restore_dir_mtime_if_same_inode(
                        slot_dir,
                        cur_insp.dev,
                        cur_insp.ino,
                        cur_insp.mtime,
                        deadline=effective_deadline,
                    )
                log.debug("Could not quarantine slot %s -> %s: %s", slot_dir, tombstone, exc)
                return False
            _touch_dir_nofollow(tombstone, deadline=effective_deadline)
            return True
    finally:
        _unlink_reclaim_guard(guard_path)


def _reconcile_lost_slot_rename(
    slot_dir: Path, token: str, stage_stat: os.stat_result
) -> _SlotInspection | None:
    """Decide whether a commit rename that reported ``ENOENT`` published our stage.

    Called after ``os.rename(stage, slot)`` raised ``FileNotFoundError`` and the stage
    is gone, as after a lost NFS rename reply. Returns the inspection of our committed
    slot, or ``None`` when the slot holds another lease. The staged inode decides: a
    slot that is absent, or that holds our inode with an inconclusive record, is
    inspected again a bounded number of times. If it still holds our inode without a
    readable record, this raises ``OSError`` so the caller releases by
    ``(token, dev, ino)`` instead of leaving a slot that names this live process.
    Lease read errors (``EIO``, ``ESTALE``) propagate for the same reason.
    """
    insp = _SlotInspection(kind="absent")
    for attempt in range(_RECONCILE_ATTEMPTS):
        insp = _inspect_slot_dir(slot_dir, raise_on_error=True, strict_lease=True)
        same_inode = (
            stage_stat.st_ino != 0
            and insp.ino != 0
            and (insp.dev, insp.ino) == (stage_stat.st_dev, stage_stat.st_ino)
        )
        if insp.kind == "valid":
            ours = insp.payload is not None and insp.payload.get("token") == token
            return insp if ours and (stage_stat.st_ino == 0 or same_inode) else None
        if insp.kind == "unexpected" and not same_inode:
            return None
        if attempt + 1 < _RECONCILE_ATTEMPTS:
            time.sleep(_RECONCILE_POLL_S)
    if insp.kind == "absent":
        return None
    raise OSError(
        f"could not confirm whether host admission slot {slot_dir} was acquired: it holds "
        f"the staged directory, but {insp.detail or 'its lease is unreadable'}"
    )


def _earlier_stage_at_slot(
    slot_dir: Path, earlier_stages: Mapping[str, tuple[int, int]]
) -> tuple[str, int, int] | None:
    """Return ``(token, dev, ino)`` if *slot_dir* holds one of this call's earlier stages."""
    insp = _inspect_slot_dir(slot_dir)
    if insp.kind != "valid" or insp.payload is None:
        return None
    raw_token = insp.payload.get("token")
    if not isinstance(raw_token, str) or raw_token not in earlier_stages:
        return None
    dev, ino = earlier_stages[raw_token]
    if ino != 0 and (insp.dev, insp.ino) != (dev, ino):
        return None
    return raw_token, insp.dev, insp.ino


def _slot_process_liveness(
    payload: Mapping[str, object], *, pid_key: str, create_time_key: str
) -> bool | None:
    """Probe a slot's recorded owner or child process with the scoped liveness rule.

    Current slot leases (which carry ``owner_host``) require the strict scope of
    :func:`~metaproc.io.process_liveness.owner_scope` (host, machine id, boot id,
    Linux PID and time namespaces, or the reader's own instance id in place of host and
    machine id) so missing scope metadata fails closed, except that a lease from an
    earlier boot of this machine, or from an earlier run of this process's instance
    (``owner_instance_id``), is proven dead. The child is judged in its owner's scope,
    since the owner spawns it in its own namespaces.
    Legacy pre-scoping v1 payloads without ``owner_host`` (metaproc v0.7.0) retain
    lenient local probing for backward compatibility.

    Unlike the orchestrator lease, a slot has no heartbeat, so the earlier-boot
    verdict cannot be cross-checked against fresh evidence of life: the record is
    written only at acquisition and when a child is recorded, so a slot held for hours
    by a live owner is as old as one left by a dead boot. Slots therefore rely on the
    rule's assumption that machines sharing a slot directory do not share both a host
    name and a machine id, and on the instance-id contract: at most one live run per id.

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
        instance_id=_text_or_none(payload.get("owner_instance_id")) if has_scope else None,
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
        pending_releases: PendingReleases | None = None,
    ) -> None:
        """Create a gate; *pending_releases* is the set it shares with other gates.

        Without *pending_releases* the gate gets a set of its own. A shared set must
        belong to this gate's namespace directory (see :meth:`namespace_dir_for`).
        """
        if limit <= 0:
            raise ValueError("host admission limit must be > 0")
        if poll_interval_s <= 0:
            raise ValueError("host admission poll interval must be > 0")
        if acquire_timeout_s is not None and acquire_timeout_s <= 0:
            raise ValueError("host admission timeout must be > 0 or None")
        raw_root = root_dir or default_host_admission_root()
        self.root_dir: Path = _anchor_path_nofollow(raw_root)
        self.namespace: str = _safe_segment(namespace)
        self.limit: int = limit
        self.poll_interval_s: float = poll_interval_s
        self.acquire_timeout_s: float | None = acquire_timeout_s
        self.namespace_dir: Path = self.root_dir / self.namespace
        self._last_contention_prune_mono: float | None = None
        if pending_releases is None:
            pending_releases = PendingReleases(self.namespace_dir)
        elif pending_releases.namespace_dir != self.namespace_dir:
            raise ValueError("gates can share pending releases only within one namespace")
        # The set of leases still to be released that this gate shares (see
        # PendingReleases). Retried before every scan of acquire() and by
        # retry_pending_releases(). Bound here, never rebound, so a release that any gate
        # sharing the set defers is never lost.
        self.pending_releases: PendingReleases = pending_releases
        self._pending_releases = pending_releases.entries
        self._pending_releases_lock = pending_releases.lock

    @staticmethod
    def namespace_dir_for(root_dir: Path | None, namespace: str) -> Path:
        """Return the namespace directory a gate with *root_dir* and *namespace* uses."""
        raw_root = root_dir or default_host_admission_root()
        return _anchor_path_nofollow(raw_root) / _safe_segment(namespace)

    def _quarantine_retention_s(self) -> float:
        timeout_s = max(
            0.0,
            self.acquire_timeout_s
            if self.acquire_timeout_s is not None
            else DEFAULT_HOST_ADMISSION_TIMEOUT_S,
        )
        return max(SLOT_QUARANTINE_RETENTION_S, timeout_s + SLOT_QUARANTINE_RETENTION_S)

    @property
    def pending_release_count(self) -> int:
        """Return how many leases this gate's set still holds to release.

        The set may be shared with other gates (see :class:`PendingReleases`), and the
        count is then theirs too.
        """
        with self._pending_releases_lock:
            return len(self._pending_releases)

    def defer_release(
        self,
        lease: HostAdmissionLease,
        *,
        on_released: Callable[[HostAdmissionLease], None] | None = None,
    ) -> None:
        """Keep *lease* in this gate's set for a later release attempt.

        Every gate that shares the set retries it (see :meth:`retry_pending_releases`).

        *on_released* runs once a retry finds that the slot no longer holds the lease.
        """
        with self._pending_releases_lock:
            self._pending_releases[(str(lease.slot_dir), lease.token)] = _PendingRelease(
                lease, on_released
            )

    def retry_pending_releases(self) -> bool:
        """Retry the releases in this gate's set; return whether none remain.

        A lease lands in the set when the cleanup of a failed acquisition, on this gate
        or on another gate that shares the set, could not release a slot it may have
        committed, for example when an I/O error outlasts the commit, or when a caller's
        own release failed. Each retry is :meth:`release`, which verifies token and
        inode.
        """
        with self._pending_releases_lock:
            pending = list(self._pending_releases.items())
            self._pending_releases.clear()
        failed: list[tuple[tuple[str, str], _PendingRelease]] = []
        for key, entry in pending:
            released = False
            try:
                released = self.release(entry.lease)
            except OSError:
                _release_warning(
                    "Retrying release of host admission slot %s failed",
                    entry.lease.slot_dir,
                    exc_info=True,
                )
            if not released:
                failed.append((key, entry))
                continue
            # release() is True once the slot no longer holds the lease: released now,
            # already gone, or since taken over by another lease.
            log.info(
                "Retried release of host admission slot %s: it no longer holds this lease",
                entry.lease.slot_dir,
            )
            if entry.on_released is not None:
                try:
                    entry.on_released(entry.lease)
                except Exception:  # noqa: BLE001 -- a callback must not strand other leases
                    log.exception(
                        "Callback after releasing host admission slot %s failed",
                        entry.lease.slot_dir,
                    )
        with self._pending_releases_lock:
            for key, entry in failed:
                self._pending_releases.setdefault(key, entry)
            return not self._pending_releases

    async def acquire(
        self,
        *,
        label: str,
        pool_id: str,
        metadata: dict[str, object] | None = None,
        on_wait: Callable[[], None] | None = None,
    ) -> HostAdmissionLease:
        """Wait until a host slot is available and return its lease.

        Releases in this gate's set, which other gates may share, are retried before
        every scan. Raises ``ValueError`` before anything is written if
        ``STRIF_LOCK_INSTANCE_ID`` holds an invalid instance id.
        """
        ident = current_process_identity()
        self.namespace_dir.mkdir(parents=True, exist_ok=True)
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
        # Each slot that cannot be reclaimed safely is logged once per acquisition,
        # not on every poll.
        refusals_logged: set[Path] = set()
        pending_retry_failed = False
        while True:
            # A slot held only by a lease in this gate's set reads as alive, so retry
            # those releases before every scan: a fault that clears while this call waits
            # frees the slot at the next poll, not after the timeout. A retry that keeps
            # failing is logged once per acquisition.
            if self.pending_release_count:
                quiet = _QUIET_RELEASE_RETRY.set(pending_retry_failed)
                try:
                    if not self.retry_pending_releases():
                        pending_retry_failed = True
                finally:
                    _QUIET_RELEASE_RETRY.reset(quiet)
            for slot_id in range(self.limit):
                lease = self._try_acquire_slot(
                    slot_id,
                    label=label,
                    pool_id=pool_id,
                    metadata=metadata or {},
                    ident=ident,
                    get_fs_now=_get_fs_now,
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

    def release(self, lease: HostAdmissionLease) -> bool:
        """Release *lease* via unified guarded, token-verified atomic rename.

        Returns ``True`` once the slot no longer holds *lease* (released now, already
        gone, or taken over by another lease), and ``False`` when an error left the slot
        possibly still held by *lease*. Every ``False`` is logged; the caller may retry.
        """
        with serialize_in_process_release(lease.slot_dir):
            effective_deadline = time.monotonic() + WIN_PERMISSION_RETRY_S
            try:
                inspection = _inspect_slot_dir(lease.slot_dir, raise_on_error=True)
            except OSError:
                _release_warning(
                    "Failed to inspect host admission slot %s during release",
                    lease.slot_dir,
                    exc_info=True,
                )
                return False
            if inspection.kind == "absent":
                return True
            if inspection.kind != "valid" or inspection.payload is None:
                _release_warning(
                    "Refusing to release host admission slot %s (%s)",
                    lease.slot_dir,
                    inspection.detail,
                )
                return False
            if (
                lease.dev is not None
                and lease.ino is not None
                and (inspection.dev, inspection.ino) != (lease.dev, lease.ino)
            ):
                _release_warning(
                    "Host admission slot inode changed on release; leaving slot intact: %s",
                    lease.slot_dir,
                )
                return True
            if inspection.payload.get("token") != lease.token:
                _release_warning(
                    "Host admission slot token mismatch on release; leaving slot intact: %s",
                    lease.slot_dir,
                )
                return True

            suffix = lease.token if _SAFE_TOKEN_RE.fullmatch(lease.token) else inspection.safe_token
            if suffix is None:
                _release_warning(
                    "Refusing to release host admission slot %s (invalid token)",
                    lease.slot_dir,
                )
                return False
            slot_name = lease.slot_dir.name
            tombstone = lease.slot_dir.parent / f".{slot_name}{_STALE_TAG}{suffix}"
            target_dev = (
                lease.dev
                if (lease.dev is not None and lease.ino is not None)
                else (inspection.dev if inspection.ino != 0 else None)
            )
            target_ino = (
                lease.ino
                if (lease.dev is not None and lease.ino is not None)
                else (inspection.ino if inspection.ino != 0 else None)
            )

            # Unified guarded transition for EVERY release (both self and cross-process):
            # publish guard BEFORE final identity verification.
            try:
                guard_path = _publish_slot_reclaim_guard(
                    lease.slot_dir, suffix, deadline=effective_deadline
                )
            except OSError:
                _release_warning(
                    "Failed to publish reclaim guard for host admission slot %s",
                    lease.slot_dir,
                    exc_info=True,
                )
                return False
            try:
                while True:
                    try:
                        cur_insp = _inspect_slot_dir(lease.slot_dir, raise_on_error=True)
                    except OSError:
                        _release_warning(
                            "Failed to verify host admission slot %s during release",
                            lease.slot_dir,
                            exc_info=True,
                        )
                        return False
                    if cur_insp.kind == "absent":
                        return True
                    if cur_insp.kind != "valid" or cur_insp.payload is None:
                        _release_warning(
                            "Refusing to release host admission slot %s (%s)",
                            lease.slot_dir,
                            cur_insp.detail,
                        )
                        return False
                    if cur_insp.safe_token != suffix:
                        return True
                    if (
                        target_dev is not None
                        and target_ino is not None
                        and (cur_insp.dev, cur_insp.ino) != (target_dev, target_ino)
                    ):
                        return True
                    try:
                        os.lstat(tombstone)
                    except FileNotFoundError:
                        pass
                    except OSError:
                        _release_warning(
                            "Failed to stat tombstone %s during slot release",
                            tombstone,
                            exc_info=True,
                        )
                        return False
                    else:
                        _release_warning(
                            "Cannot release host admission slot %s: tombstone %s already exists",
                            lease.slot_dir,
                            tombstone,
                        )
                        return False
                    try:
                        refresh = _refresh_verified_slot_dir_mtime(
                            lease.slot_dir,
                            expected_dev=cur_insp.dev,
                            expected_ino=cur_insp.ino,
                            expected_token=suffix,
                            deadline=effective_deadline,
                            raise_on_error=True,
                        )
                    except OSError:
                        _release_warning(
                            "Failed to refresh host admission slot %s during release",
                            lease.slot_dir,
                            exc_info=True,
                        )
                        return False
                    if refresh in {"absent", "changed"}:
                        return True
                    if refresh != "ok":
                        _release_warning(
                            "Failed to refresh host admission slot %s during release",
                            lease.slot_dir,
                        )
                        return False
                    try:
                        os.rename(lease.slot_dir, tombstone)
                    except FileNotFoundError:
                        return True
                    except PermissionError:
                        if (
                            sys.platform != "win32"
                            or (remaining := effective_deadline - time.monotonic()) <= 0
                        ):
                            _release_warning(
                                "Failed to release host admission slot %s",
                                lease.slot_dir,
                                exc_info=True,
                            )
                            return False
                        time.sleep(min(WIN_PERMISSION_RETRY_POLL_S, remaining))
                        continue
                    except OSError:
                        # Includes FileExistsError, ENOTEMPTY and EEXIST: the tombstone
                        # appeared after the check above.
                        _release_warning(
                            "Failed to release host admission slot %s",
                            lease.slot_dir,
                            exc_info=True,
                        )
                        return False

                    # Post-rename guard scan (excluding our own guard): only remove
                    # .stale-<suffix> immediately when zero other guards target suffix
                    # and no guard was unreadable/malformed.
                    blocked_tokens, block_all = _scan_slot_reclaim_guards(
                        lease.slot_dir.parent,
                        exclude_names=frozenset({guard_path.name}),
                    )
                    if block_all or suffix in blocked_tokens:
                        _touch_dir_nofollow(tombstone, deadline=effective_deadline)
                        return True

                    cleanup_path = (
                        lease.slot_dir.parent / f".{slot_name}{_CLEAN_TAG}{secrets.token_hex(12)}"
                    )
                    try:
                        retry_windows_permission_error(
                            functools.partial(os.rename, tombstone, cleanup_path),
                            deadline=effective_deadline,
                        )
                    except FileNotFoundError:
                        return True
                    except OSError:
                        _release_warning(
                            "Failed to detach released host admission slot %s",
                            tombstone,
                            exc_info=True,
                        )
                        return True
                    try:
                        _remove_verified_slot_cleanup_dir(
                            cleanup_path,
                            slot_name=slot_name,
                            expected_token=suffix,
                            allow_empty=False,
                        )
                    except OSError:
                        _release_warning(
                            "Failed to remove detached host admission slot %s",
                            cleanup_path,
                            exc_info=True,
                        )
                    return True
            finally:
                _unlink_reclaim_guard(guard_path)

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
                current["child_start_ticks"] = process_start_ticks(child_pid)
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
        current["child_start_ticks"] = process_start_ticks(child_pid)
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

    def _prepare_slot_stage(
        self,
        slot_id: int,
        slot_dir: Path,
        *,
        label: str,
        pool_id: str,
        metadata: dict[str, object],
        ident: ProcessIdentity,
    ) -> tuple[str, Path, os.stat_result]:
        token = secrets.token_hex(12)
        now_iso = _now()
        encoded = json.dumps(
            {
                "schema": _LEASE_SCHEMA,
                "namespace": self.namespace,
                "slot_id": slot_id,
                "slot_name": slot_dir.name,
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
                "owner_instance_id": ident.instance_id,
                "child_pid": None,
                "child_create_time": None,
                "child_start_ticks": None,
                "external_id": None,
                "backend": None,
                "acquired_at": now_iso,
                "updated_at": now_iso,
                "metadata": metadata,
            },
            indent=2,
            sort_keys=True,
        ).encode("utf-8")
        stage_dir = self.namespace_dir / f".{slot_dir.name}{_STAGE_TAG}{token}"
        os.mkdir(stage_dir)
        try:
            _write_bytes_create_only(stage_dir / _LEASE_FILE_NAME, encoded)
            return token, stage_dir, os.lstat(stage_dir)
        except BaseException:
            with contextlib.suppress(OSError):
                remove_flat_lock_dir(
                    stage_dir,
                    _LEASE_FILE_NAME,
                    is_allowed_extra_file=_is_allowed_slot_extra_file,
                )
            raise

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
        refusals_logged: set[Path] | None = None,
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
                slot_dir,
                fs_now=fs_now,
                get_fs_now=get_fs_now,
                deadline=deadline,
                refusals_logged=refusals_logged,
            ):
                return None

        resolved_ident = current_process_identity() if ident is None else ident
        # Stages of this call whose rename reported ENOENT but could not be confirmed:
        # if one of them shows up at slot_dir later, that slot is ours.
        earlier_stages: dict[str, tuple[int, int]] = {}
        try:
            return self._commit_slot_stages(
                slot_id,
                slot_dir,
                label=label,
                pool_id=pool_id,
                metadata=metadata,
                ident=resolved_ident,
                fs_now=fs_now,
                get_fs_now=get_fs_now,
                deadline=deadline,
                refusals_logged=refusals_logged,
                earlier_stages=earlier_stages,
            )
        finally:
            # A stage whose commit could not be confirmed may still appear at the slot
            # (a lost rename reply). Unless this call adopted it, release it later.
            for stage_token, (dev, ino) in earlier_stages.items():
                self.defer_release(
                    HostAdmissionLease(
                        namespace=self.namespace,
                        slot_id=slot_id,
                        slot_dir=slot_dir,
                        token=stage_token,
                        label=label,
                        limit=self.limit,
                        acquired_at=time.time(),
                        dev=dev if ino != 0 else None,
                        ino=ino if ino != 0 else None,
                    )
                )

    def _stage_lease(
        self,
        slot_id: int,
        slot_dir: Path,
        token: str,
        label: str,
        stage_stat: os.stat_result,
    ) -> HostAdmissionLease:
        """Return a lease naming a stage this call may have committed to *slot_dir*."""
        return HostAdmissionLease(
            namespace=self.namespace,
            slot_id=slot_id,
            slot_dir=slot_dir,
            token=token,
            label=label,
            limit=self.limit,
            acquired_at=time.time(),
            dev=stage_stat.st_dev if stage_stat.st_ino != 0 else None,
            ino=stage_stat.st_ino if stage_stat.st_ino != 0 else None,
        )

    def _commit_slot_stages(
        self,
        slot_id: int,
        slot_dir: Path,
        *,
        label: str,
        pool_id: str,
        metadata: dict[str, object],
        ident: ProcessIdentity,
        fs_now: float | None,
        get_fs_now: Callable[[], float] | None,
        deadline: float | None,
        refusals_logged: set[Path] | None,
        earlier_stages: dict[str, tuple[int, int]],
    ) -> HostAdmissionLease | None:
        """Stage and commit a lease at *slot_dir*, rebuilding once after a lost stage."""
        resolved_ident = ident
        rebuilds_remaining = 1
        while True:
            token, stage_dir, stage_stat = self._prepare_slot_stage(
                slot_id,
                slot_dir,
                label=label,
                pool_id=pool_id,
                metadata=metadata,
                ident=resolved_ident,
            )
            stage_consumed = False
            rename_attempted = False
            committed_lease: HostAdmissionLease | None = None

            def _commit(
                cur_stage_dir: Path, cur_token: str, cur_stage_stat: os.stat_result
            ) -> tuple[Literal["acquired", "occupied", "refused", "stage_missing"], int, int]:
                nonlocal stage_consumed, rename_attempted
                rename_attempted = True
                try:
                    retry_windows_permission_error(
                        functools.partial(os.rename, cur_stage_dir, slot_dir), deadline=deadline
                    )
                except FileNotFoundError:
                    if cur_stage_dir.exists():
                        rename_attempted = False
                        raise
                    # Lost rename reply (NFS) or pruned stage: did our rename commit?
                    # An inconclusive answer raises with rename_attempted still set, so
                    # the cleanup below releases by (token, dev, ino).
                    committed = _reconcile_lost_slot_rename(slot_dir, cur_token, cur_stage_stat)
                    if committed is not None:
                        stage_consumed = True
                        return "acquired", committed.dev, committed.ino
                    rename_attempted = False
                    earlier_stages[cur_token] = (cur_stage_stat.st_dev, cur_stage_stat.st_ino)
                    return "stage_missing", 0, 0
                except NotADirectoryError:
                    rename_attempted = False
                    log.warning(
                        "Refusing to acquire non-directory host admission slot %s", slot_dir
                    )
                    return "refused", 0, 0
                except PermissionError:
                    if sys.platform == "win32":
                        rename_attempted = False
                        return "refused", 0, 0
                    raise
                except OSError as exc:
                    if isinstance(exc, FileExistsError) or exc.errno in {
                        errno.ENOTEMPTY,
                        errno.EEXIST,
                    }:
                        rename_attempted = False
                        return "occupied", 0, 0
                    raise
                stage_consumed = True
                return "acquired", cur_stage_stat.st_dev, cur_stage_stat.st_ino

            lease_token = token
            try:
                outcome, dev, ino = _commit(stage_dir, token, stage_stat)
                if outcome == "occupied" and earlier_stages:
                    earlier = _earlier_stage_at_slot(slot_dir, earlier_stages)
                    if earlier is not None:
                        lease_token, dev, ino = earlier
                        del earlier_stages[lease_token]
                        outcome = "acquired"
                if outcome == "occupied" and self._reclaim_if_stale(
                    slot_dir,
                    fs_now=fs_now,
                    get_fs_now=get_fs_now,
                    exclude_names=frozenset({stage_dir.name}),
                    deadline=deadline,
                    refusals_logged=refusals_logged,
                ):
                    outcome, dev, ino = _commit(stage_dir, token, stage_stat)
                if outcome == "acquired":
                    committed_lease = HostAdmissionLease(
                        namespace=self.namespace,
                        slot_id=slot_id,
                        slot_dir=slot_dir,
                        token=lease_token,
                        label=label,
                        limit=self.limit,
                        acquired_at=time.time(),
                        dev=dev,
                        ino=ino,
                    )
                    _touch_dir_nofollow(slot_dir)
                    _prune_expired_slot_sidecars(
                        self.namespace_dir,
                        self._quarantine_retention_s(),
                        now_s=fs_now,
                    )
                    # No earlier stage of this call can still reach the slot: a rename onto
                    # a non-empty slot fails, so none was there when this commit
                    # succeeded, and a stage that vanished is gone. Deferring one would
                    # only make a later retry warn about this live lease.
                    earlier_stages.clear()
                    return committed_lease
            except BaseException:
                # The caller never receives a lease for a slot this call may hold, so a
                # release that fails here is kept on the gate and retried later.
                orphan = committed_lease
                if orphan is None and rename_attempted:
                    orphan = self._stage_lease(slot_id, slot_dir, token, label, stage_stat)
                if orphan is not None:
                    released = False
                    with contextlib.suppress(OSError):
                        released = self.release(orphan)
                    if not released:
                        self.defer_release(orphan)
                raise
            finally:
                if not stage_consumed:
                    with contextlib.suppress(OSError):
                        _remove_verified_slot_cleanup_dir(
                            stage_dir,
                            slot_name=slot_dir.name,
                            expected_token=token,
                            allow_empty=True,
                        )

            if (
                outcome == "stage_missing"
                and rebuilds_remaining > 0
                and (deadline is None or time.monotonic() < deadline)
            ):
                rebuilds_remaining -= 1
                continue
            return None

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
            _prune_expired_slot_sidecars(
                self.namespace_dir,
                self._quarantine_retention_s(),
                now_s=fs_now,
                exclude_names=exclude_names,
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
        refusals_logged: set[Path] | None = None,
    ) -> bool:
        inspection = _inspect_slot_dir(slot_dir)
        if inspection.kind == "absent":
            return True

        def _fs_now() -> float:
            if fs_now is not None:
                return fs_now
            return get_fs_now() if get_fs_now is not None else probe_fs_now(self.namespace_dir)

        if inspection.kind != "valid" or inspection.payload is None:
            if (
                inspection.bad_record is not None
                and _PINNED_DIR_HANDLES
                and max(0.0, _fs_now() - inspection.mtime) >= BAD_LEASE_RECORD_GRACE_S
            ):
                if inspection.bad_record == "empty":
                    # The commit rename replaces an empty directory atomically, and a
                    # concurrent contender's rename then fails with ENOTEMPTY.
                    return True
                return self._quarantine_or_prune_expired(
                    slot_dir,
                    inspection,
                    fs_now=_fs_now(),
                    exclude_names=exclude_names,
                    deadline=deadline,
                )
            if refusals_logged is None or slot_dir not in refusals_logged:
                log.warning(
                    "Refusing to reclaim host admission slot %s (%s); "
                    "`metaproc pool host-slots` lists it as unreadable%s",
                    slot_dir,
                    inspection.detail,
                    (
                        f" until it is {BAD_LEASE_RECORD_GRACE_S:g}s old"
                        if inspection.bad_record is not None and _PINNED_DIR_HANDLES
                        else ""
                    ),
                )
                if refusals_logged is not None:
                    refusals_logged.add(slot_dir)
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

        current_fs_now = _fs_now()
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
    """Return the current disk-backed host admission slot leases.

    This is intentionally read-only. Stale lease reclamation remains in the
    admission gate, so inspection cannot change launch behavior. Hidden
    ``.slot-*`` quarantine tombstones are ignored. A ``slot-*`` entry the gate
    cannot read safely (a symlink, a non-directory, an unexpected entry, or an
    unreadable or torn lease) is listed with status ``unreadable``: it blocks its
    slot until an operator removes it or, for a torn record, until the gate
    reclaims it after ``BAD_LEASE_RECORD_GRACE_S``.
    """
    root = _anchor_path_nofollow(root_dir or default_host_admission_root())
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
        payload = inspection.payload
        if inspection.kind != "valid" or payload is None:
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
                owner_alive=owner_liveness,
                child_alive=child_liveness,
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
