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

DEFAULT_HOST_ADMISSION_NAMESPACE = "local-agents"
DEFAULT_HOST_ADMISSION_TIMEOUT_S = 300.0
UNRECORDED_LEASE_GRACE_S = 120.0
SLOT_QUARANTINE_RETENTION_S = 300.0
_CONTENTION_PRUNE_INTERVAL_S = 1.0

_LEASE_SCHEMA = "metaproc.runpool.host-admission/v1"
_LEASE_FILE_NAME = "lease.json"
_LEASE_TMP_PREFIX = f".{_LEASE_FILE_NAME}.tmp."
_LEASE_TMP_FILE_RE = re.compile(r"^\.lease\.json\.tmp\.[0-9a-f]{16}$")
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


def _is_allowed_slot_extra_file(name: str) -> bool:
    return _LEASE_TMP_FILE_RE.fullmatch(name) is not None


def _is_allowed_slot_entry(name: str) -> bool:
    return name == _LEASE_FILE_NAME or _is_allowed_slot_extra_file(name)


def _anchor_path_nofollow(path: Path) -> Path:
    if path.is_absolute():
        return path
    if path.drive:
        return Path(os.path.abspath(path))
    return Path(os.getcwd()) / path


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
          dead (another host, another PID namespace of this boot, or a malformed
          PID). The gate never reclaims such a slot.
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


def _read_lease_from_fd(dir_fd: int) -> _LeaseReadResult:
    """Read ``lease.json`` from pinned *dir_fd* without following symlinks or blocking on FIFOs."""
    try:
        fd = os.open(
            _LEASE_FILE_NAME, os.O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK, dir_fd=dir_fd
        )
    except FileNotFoundError:
        return "missing", None, f"slot directory is missing {_LEASE_FILE_NAME}"
    except OSError as exc:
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
        return "error", None, f"cannot read {_LEASE_FILE_NAME!r}: {exc}"
    finally:
        os.close(fd)
    payload = _parse_json_mapping(bytes(raw))
    return (
        ("ok", payload, "")
        if payload is not None
        else ("error", None, f"invalid {_LEASE_FILE_NAME!r}")
    )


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


def _inspect_slot_dir(slot_dir: Path, *, raise_on_error: bool = False) -> _SlotInspection:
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
            status, payload, detail = _read_lease_from_fd(dir_fd)
            if not dir_handle_matches_live_path(slot_dir, dir_fd, fst, raise_on_error=True):
                return _SlotInspection(kind="absent")
            if status != "ok" or payload is None:
                return _SlotInspection(
                    "unexpected", fst.st_dev, fst.st_ino, fst.st_mtime, detail=detail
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
            if not dir_handle_matches_live_path(slot_dir, dir_fd, fst, raise_on_error=True):
                return "changed"
            if status != "ok" or payload is None:
                if raise_on_error:
                    raise OSError(f"refusing to refresh slot path {slot_dir}: {detail}")
                return "failed"
            if payload.get("token") != expected_token:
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


# --- Sidecar C1/C2/C3 verification & reclaim hazard-pointer guards ---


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
    raw_host = guard.get("host")
    raw_boot = guard.get("boot_id")
    raw_pidns = guard.get("pidns")
    return probe_process_liveness(
        pid=guard.get("pid"),
        host=raw_host if isinstance(raw_host, str) and raw_host else None,
        boot_id=raw_boot if isinstance(raw_boot, str) and raw_boot else None,
        pidns=raw_pidns if isinstance(raw_pidns, str) and raw_pidns else None,
        create_time=parse_float(guard.get("create_time")),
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
            if _LEASE_FILE_NAME not in entries:
                return "skip"
            for name in entries:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    return "skip"
            status, payload, _detail = _read_lease_from_fd(dir_fd)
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
                if _LEASE_FILE_NAME not in entries:
                    return False
                for name in entries:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                    if not stat.S_ISREG(st.st_mode):
                        return False
                status, payload, _detail = _read_lease_from_fd(dir_fd)
                if (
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


def _remove_released_legacy_slot_cleanup_dir(
    cleanup_path: Path,
    *,
    slot_name: str,
    expected_token: str,
) -> bool:
    """Remove a freshly released legacy slot detached into ``.clean-<24hex>`` without ``slot_name``."""
    if _PINNED_DIR_HANDLES:
        try:
            dir_fd = open_dir_nofollow(cleanup_path)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        try:
            entries = os.listdir(dir_fd)
            if not entries or any(not _is_allowed_slot_entry(name) for name in entries):
                return False
            if _LEASE_FILE_NAME not in entries:
                return False
            for name in entries:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    return False
            status, payload, _detail = _read_lease_from_fd(dir_fd)
            if status != "ok" or payload is None or payload.get("token") != expected_token:
                return False
            raw_slot_name = payload.get("slot_name")
            if raw_slot_name is not None and (
                not isinstance(raw_slot_name, str) or raw_slot_name != slot_name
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
        try:
            st = os.lstat(cleanup_path)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
            return False
        with os.scandir(cleanup_path) as it:
            entries = [e.name for e in it]
        if not entries or any(not _is_allowed_slot_entry(name) for name in entries):
            return False
        if _LEASE_FILE_NAME not in entries:
            return False
        status, raw, _detail = read_regular_file_nofollow(
            cleanup_path / _LEASE_FILE_NAME, max_bytes=_MAX_LEASE_FILE_BYTES
        )
        if status != "ok" or raw is None:
            return False
        payload = _parse_json_mapping(raw)
        if payload is None or payload.get("token") != expected_token:
            return False
        raw_slot_name = payload.get("slot_name")
        if raw_slot_name is not None and (
            not isinstance(raw_slot_name, str) or raw_slot_name != slot_name
        ):
            return False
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
            "boot_id": ident.boot_id,
            "pidns": ident.pidns,
            "pid": ident.pid,
            "create_time": ident.create_time,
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


def _scan_slot_reclaim_guards(
    namespace_dir: Path,
    *,
    exclude_names: frozenset[str] = frozenset(),
) -> tuple[set[str], bool]:
    """Freshly scan *namespace_dir* for ANY ``.<any>.guard-<24hex>`` hazard pointers by token.

    Matches across all basename spellings/casings so mixed-case aliases on
    case-insensitive volumes cannot hide an active guard. Returns
    ``(blocked_tokens, block_all)``. Proven-dead local guards are unlinked;
    live, remote, unknown, malformed, symlink, or unreadable guards (including
    ``ESTALE``) fail closed and are left intact.
    """
    blocked_tokens: set[str] = set()
    block_all = False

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
                status, raw = _read_slot_reclaim_guard_file(name, parent_fd=parent_fd)
                if status == "absent":
                    continue
                if status != "ok" or raw is None:
                    block_all = True
                    continue
                guard = _parse_slot_reclaim_guard(raw)
                if guard is None:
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
    for guard_path in guard_paths:
        status, raw = _read_slot_reclaim_guard_file(guard_path)
        if status == "absent":
            continue
        if status != "ok" or raw is None:
            block_all = True
            continue
        guard = _parse_slot_reclaim_guard(raw)
        if guard is None:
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
    if _PINNED_DIR_HANDLES:
        try:
            parent_fd = open_parent_dir(namespace_dir)
        except OSError:
            return
        try:
            for file_path, slot_name in cleanup_files:
                status, raw, _detail = read_regular_file_nofollow(
                    file_path.name, max_bytes=_MAX_LEASE_FILE_BYTES, dir_fd=parent_fd
                )
                if (
                    status == "ok"
                    and raw is not None
                    and _parse_slot_reclaim_guard(raw, expected_slot_name=slot_name) is not None
                ):
                    with contextlib.suppress(FileNotFoundError, OSError):
                        retry_windows_permission_error(
                            functools.partial(os.unlink, file_path.name, dir_fd=parent_fd)
                        )
        finally:
            os.close(parent_fd)
        return

    for file_path, slot_name in cleanup_files:  # pragma: no cover -- Windows fallback
        status, raw, _detail = read_regular_file_nofollow(
            file_path, max_bytes=_MAX_LEASE_FILE_BYTES
        )
        if (
            status == "ok"
            and raw is not None
            and _parse_slot_reclaim_guard(raw, expected_slot_name=slot_name) is not None
        ):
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
    if expired_stales or saw_guard:
        blocked_tokens, block_all = _scan_slot_reclaim_guards(namespace_dir)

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
                    namespace_dir, exclude_names=frozenset({prune_guard.name})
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
    """Quarantine a proven-dead slot under a reclaim guard to ``.slot-<id>.stale-<token>``."""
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


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _slot_process_liveness(
    payload: Mapping[str, object], *, pid_key: str, create_time_key: str
) -> bool | None:
    """Probe a slot's recorded owner or child process with host/boot/pidns scoping.

    Current slot leases (which carry ``owner_host``) require strict host,
    ``boot_id``, and ``pidns`` scope matching so missing scope metadata fails
    closed, except that a lease from an earlier boot of this machine is proven
    dead. Legacy pre-scoping v1 payloads without ``owner_host`` retain lenient
    local probing for backward compatibility.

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
        raw_root = root_dir or default_host_admission_root()
        self.root_dir: Path = _anchor_path_nofollow(raw_root)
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
        # Each slot that cannot be reclaimed safely is logged once per acquisition,
        # not on every poll.
        refusals_logged: set[Path] = set()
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
        """Release *lease* via unified guarded, token-verified atomic rename."""
        with serialize_in_process_release(lease.slot_dir):
            effective_deadline = time.monotonic() + WIN_PERMISSION_RETRY_S
            try:
                inspection = _inspect_slot_dir(lease.slot_dir, raise_on_error=True)
            except OSError:
                log.warning(
                    "Failed to inspect host admission slot %s during release",
                    lease.slot_dir,
                    exc_info=True,
                )
                return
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

            suffix = lease.token if _SAFE_TOKEN_RE.fullmatch(lease.token) else inspection.safe_token
            if suffix is None:
                log.warning(
                    "Refusing to release host admission slot %s (invalid token)",
                    lease.slot_dir,
                )
                return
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
                log.warning(
                    "Failed to publish reclaim guard for host admission slot %s",
                    lease.slot_dir,
                    exc_info=True,
                )
                return
            try:
                while True:
                    try:
                        cur_insp = _inspect_slot_dir(lease.slot_dir, raise_on_error=True)
                    except OSError:
                        log.warning(
                            "Failed to verify host admission slot %s during release",
                            lease.slot_dir,
                            exc_info=True,
                        )
                        return
                    if cur_insp.kind == "absent":
                        return
                    if cur_insp.kind != "valid" or cur_insp.payload is None:
                        return
                    if cur_insp.safe_token != suffix:
                        return
                    if (
                        target_dev is not None
                        and target_ino is not None
                        and (cur_insp.dev, cur_insp.ino) != (target_dev, target_ino)
                    ):
                        return
                    try:
                        os.lstat(tombstone)
                    except FileNotFoundError:
                        pass
                    except OSError:
                        log.warning(
                            "Failed to stat tombstone %s during slot release",
                            tombstone,
                            exc_info=True,
                        )
                        return
                    else:
                        return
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
                        log.warning(
                            "Failed to refresh host admission slot %s during release",
                            lease.slot_dir,
                            exc_info=True,
                        )
                        return
                    if refresh != "ok":
                        return
                    try:
                        os.rename(lease.slot_dir, tombstone)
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

                    # Post-rename guard scan (excluding our own guard): only remove
                    # .stale-<suffix> immediately when zero other guards target suffix
                    # and no guard was unreadable/malformed.
                    blocked_tokens, block_all = _scan_slot_reclaim_guards(
                        lease.slot_dir.parent,
                        exclude_names=frozenset({guard_path.name}),
                    )
                    if block_all or suffix in blocked_tokens:
                        _touch_dir_nofollow(tombstone, deadline=effective_deadline)
                        return

                    cleanup_path = (
                        lease.slot_dir.parent / f".{slot_name}{_CLEAN_TAG}{secrets.token_hex(12)}"
                    )
                    try:
                        retry_windows_permission_error(
                            functools.partial(os.rename, tombstone, cleanup_path),
                            deadline=effective_deadline,
                        )
                    except FileNotFoundError:
                        return
                    except OSError:
                        log.warning(
                            "Failed to detach released host admission slot %s",
                            tombstone,
                            exc_info=True,
                        )
                        return
                    try:
                        if cur_insp.payload.get("slot_name") == slot_name:
                            _remove_verified_slot_cleanup_dir(
                                cleanup_path,
                                slot_name=slot_name,
                                expected_token=suffix,
                                allow_empty=False,
                            )
                        else:
                            _remove_released_legacy_slot_cleanup_dir(
                                cleanup_path,
                                slot_name=slot_name,
                                expected_token=suffix,
                            )
                    except OSError:
                        log.warning(
                            "Failed to remove detached host admission slot %s",
                            cleanup_path,
                            exc_info=True,
                        )
                    return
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
                    insp = _inspect_slot_dir(slot_dir)
                    if (
                        insp.kind == "valid"
                        and insp.payload is not None
                        and insp.payload.get("token") == cur_token
                    ):
                        stage_consumed = True
                        return "acquired", insp.dev, insp.ino
                    rename_attempted = False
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

            try:
                outcome, dev, ino = _commit(stage_dir, token, stage_stat)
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
                        token=token,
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
                    return committed_lease
            except BaseException:
                if committed_lease is not None:
                    self.release(committed_lease)
                elif rename_attempted:
                    with contextlib.suppress(OSError):
                        self.release(
                            HostAdmissionLease(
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
                        )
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
        if inspection.kind != "valid" or inspection.payload is None:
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
    """Return the current disk-backed host admission slot leases.

    This is intentionally read-only. Stale lease reclamation remains in the
    admission gate, so inspection cannot change launch behavior. Hidden
    ``.slot-*`` quarantine tombstones are ignored. A ``slot-*`` entry the gate
    cannot read safely (a symlink, a non-directory, an unexpected entry, or an
    unreadable lease) is listed with status ``unreadable``, because it blocks
    its slot until an operator removes it.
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
