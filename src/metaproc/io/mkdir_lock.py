"""NFS-safe advisory file lock using ``mkdir(2)`` with owner-generation directories.

This module provides cross-process and cross-host advisory mutual exclusion on
shared filesystems (NFS, Filestore, SMB, local disk) using atomic directory
creation, non-empty owner-generation directories, release-by-rename, and
deterministic stale-lock quarantine.

# Why mkdir?

``mkdir(2)`` is atomic on every common filesystem, including NFSv3, NFSv4, SMB,
and local filesystems: the kernel guarantees either the directory is created and
returns success, or it already exists and returns ``EEXIST``.

Contrast with the alternatives:

- ``flock(2)``, ``fcntl.flock``, and ``fcntl.lockf``: kernel-held locks whose
  shared-filesystem semantics vary by mount options and server support (on
  Linux NFSv3, ``flock(2)`` is emulated over NLM byte-range locks or degrades to
  local-only locks under ``local_lock=all`` or broken ``rpc.lockd``; SMB and
  cloud filestores vary similarly). **Do not use fcntl for cross-host mutual
  exclusion on shared filesystems.**
- ``filelock`` and ``portalocker``: wrappers around kernel file-locking
  primitives that inherit the same mount- and crash-recovery limitations.
- ``O_CREAT | O_EXCL`` on a file: also atomic, but cannot atomically house a
  non-empty owner-generation subdirectory for ABA-safe quarantine.
- Symlink tricks: atomic, but many tools (tar, rsync) handle symlinks
  surprisingly, and ``readlink`` races with ``unlink``.

# Protocol

1. **Pre-build owner metadata**: before contending, create a private sibling
   directory ``.<name>.owner-<token>/`` containing ``record.json`` (written via
   exclusive ``"x"`` create) with ``host``, ``boot_id``, ``pidns``, ``pid``,
   ``create_time``, ``token``, and ``acquired_at``. Disk-full or permission
   errors fail cleanly before touching ``lock_path``.
2. **Elect via ``mkdir(2)``**: call ``os.mkdir(lock_path)`` (never rename onto
   ``lock_path``), fingerprint ``(st_dev, st_ino)``, and atomically move the
   prepared non-empty owner directory into ``<lock>/.owner``. Because
   ``.owner/`` is a non-empty directory, a delayed installer can never overwrite
   a successor's ``.owner/`` on POSIX or Windows. Caller-written direct regular
   files inside ``<lock>`` (such as an external ``<lock>/owner`` marker) never
   collide with ``.owner/`` and are cleanly removed on release or reclaim.
3. **Symlink & non-directory refusal**: inspect ``lock_path`` via ``os.lstat``
   and (on POSIX) ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW``. Symlinks, non-dirs,
   and locks containing unexpected subdirectories or symlinks are refused
   without deleting external targets and without busy-spinning.
4. **Release-by-rename**: verify ``(st_dev, st_ino)`` and ``.owner/record.json``
   token, rename ``lock_path`` to ``.<name>.stale-<token>`` (failing atomically
   if already evicted/quarantined), and synchronously remove the detached dir so
   normal release leaves zero sidecar clutter.
5. **Deterministic stale quarantine**: when a lock is provably dead on the
   local scope (matching ``host``, ``boot_id``, and ``pidns``) or exceeds
   ``stale_after`` (measured via filesystem server timestamps immune to
   cross-host wall-clock skew), rename ``lock_path`` to deterministic
   ``.<name>.stale-<token>`` and retain it non-empty for
   :data:`QUARANTINE_RETENTION_S` so concurrent reclaimers and evicted holders
   fail atomically instead of deleting a successor's lock.

# Tuning

- **Without a heartbeat**, set ``stale_after`` strictly greater than the
  worst-case critical-section hold time, or pass ``stale_after=None`` to rely
  solely on scoped dead-PID recovery (never evicting live local holders by age).
- **With a heartbeat**, set ``stale_after >= 3 * heartbeat_interval + max_pause``.
- **For crash recovery by waiting contenders**, set ``timeout > stale_after`` so
  contenders wait long enough to reclaim a remote/unknown-scope crashed holder.
  (Same-host, same-boot, same-PID-namespace dead holders are reclaimed
  immediately without waiting for ``stale_after``.)
- ``poll_interval`` trades CPU/syscall overhead against wakeup latency. 50ms
  is a reasonable default for lock holds on the order of seconds.

# Usage

    from pathlib import Path
    from metaproc.io.mkdir_lock import mkdir_lock

    with mkdir_lock(Path("/shared/critical/.lock")):
        # exclusive section — only one process at a time
        ...

The caller owns the lock path. Choose a stable location on the shared
filesystem (NFS, Filestore, SMB, local disk). The parent directory is
created if it does not exist.
"""

from __future__ import annotations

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
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from metaproc.io.process_liveness import (
    current_process_identity,
    parse_float,
    probe_process_liveness,
)

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 30.0
DEFAULT_POLL_INTERVAL_S = 0.05
DEFAULT_STALE_AFTER_S = 60.0
EMPTY_LOCK_GRACE_S = 5.0
QUARANTINE_RETENTION_S = 300.0

OWNER_DIR_NAME = ".owner"
OWNER_RECORD_NAME = "record.json"
_QUARANTINED_SENTINEL = ".quarantined"
_MAX_OWNER_RECORD_BYTES = 65_536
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
    and os.scandir in os.supports_fd
)


class MkdirLockTimeoutError(RuntimeError):
    """Raised when a mkdir lock cannot be acquired within the timeout."""


@dataclass(frozen=True)
class MkdirLockLease:
    """Explicit lease for split acquire/release mkdir-lock flows."""

    lock_path: Path
    token: str | None = None
    dev: int | None = None
    ino: int | None = None

    def release(self) -> bool:
        """Release this lease if it is still owned by this holder."""
        return release_mkdir_lock(
            self.lock_path,
            token=self.token,
            expected_dev=self.dev,
            expected_ino=self.ino,
        )


@dataclass(frozen=True)
class _LockInspection:
    """Snapshot of a lock path taken without following symlinks."""

    kind: Literal["absent", "valid", "symlink", "non_dir", "unexpected"]
    dev: int = 0
    ino: int = 0
    mtime: float = 0.0
    mtime_ns: int = 0
    owner: dict[str, object] | None = None
    detail: str = ""

    @property
    def safe_owner_token(self) -> str | None:
        if self.owner is None:
            return None
        raw = self.owner.get("token")
        if isinstance(raw, str) and _SAFE_TOKEN_RE.fullmatch(raw):
            return raw
        return None


def _is_transient_permission_error(exc: OSError) -> bool:
    """Return True for transient Windows directory-contention PermissionErrors."""
    return sys.platform == "win32" and isinstance(exc, PermissionError)


def _quarantine_prefix(lock_path: Path) -> str:
    return f".{lock_path.name}.stale-"


def _quarantine_path_for_token(lock_path: Path, token: str) -> Path:
    return lock_path.parent / f"{_quarantine_prefix(lock_path)}{token}"


def _quarantine_path_for_inspection(lock_path: Path, inspection: _LockInspection) -> Path:
    token = inspection.safe_owner_token
    if token is not None:
        return _quarantine_path_for_token(lock_path, token)
    return lock_path.parent / (
        f"{_quarantine_prefix(lock_path)}legacy-"
        f"{inspection.dev}-{inspection.ino}-{inspection.mtime_ns}"
    )


def _prepare_owner_dir(lock_path: Path, token: str) -> tuple[Path, float, float]:
    """Pre-build the non-empty ``.owner`` staging directory before contending."""
    prepared = lock_path.parent / f".{lock_path.name}.owner-{token}"
    ident = current_process_identity()
    record: dict[str, object] = {
        "version": 1,
        "token": token,
        "host": ident.host,
        "boot_id": ident.boot_id,
        "pidns": ident.pidns,
        "pid": ident.pid,
        "create_time": ident.create_time,
        "acquired_at": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    os.mkdir(prepared)
    try:
        with (prepared / OWNER_RECORD_NAME).open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True))
        probe_stat = os.lstat(prepared)
        return prepared, probe_stat.st_mtime, time.monotonic()
    except BaseException:
        with contextlib.suppress(OSError):
            _remove_detached_lock_dir(prepared)
        raise


def _parse_owner_record_bytes(raw: bytes) -> dict[str, object] | None:
    try:
        decoded = cast(object, json.loads(raw.decode("utf-8")))
    except UnicodeDecodeError, json.JSONDecodeError:
        return None
    if not isinstance(decoded, dict):
        return None
    return {str(k): v for k, v in cast("dict[object, object]", decoded).items()}


def _read_owner_dir_fd(parent_fd: int) -> tuple[bool, dict[str, object] | None, str]:
    """Inspect ``.owner`` via a pinned parent directory handle.

    Returns ``(ok, owner_record, detail)``. ``ok=False`` indicates an unsafe
    symlink or unexpected subdirectory inside ``.owner``.
    """
    try:
        owner_fd = os.open(
            OWNER_DIR_NAME,
            os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
            dir_fd=parent_fd,
        )
    except FileNotFoundError:
        return True, None, ""
    except NotADirectoryError:
        return False, None, f"{OWNER_DIR_NAME!r} is not a directory"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return False, None, f"{OWNER_DIR_NAME!r} is a symlink"
        return False, None, f"cannot open {OWNER_DIR_NAME!r}: {exc}"

    owner: dict[str, object] | None = None
    try:
        for entry in os.scandir(owner_fd):
            try:
                child_st = os.stat(entry.name, dir_fd=owner_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(child_st.st_mode):
                return False, None, f"{OWNER_DIR_NAME}/{entry.name} is a symlink"
            if not stat.S_ISREG(child_st.st_mode):
                return False, None, f"{OWNER_DIR_NAME}/{entry.name} is not a regular file"
            if entry.name == OWNER_RECORD_NAME:
                try:
                    rec_fd = os.open(
                        OWNER_RECORD_NAME,
                        os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC,
                        dir_fd=owner_fd,
                    )
                except OSError:
                    continue
                try:
                    rec_st = os.fstat(rec_fd)
                    if not stat.S_ISREG(rec_st.st_mode):
                        return False, None, f"{OWNER_DIR_NAME}/{OWNER_RECORD_NAME} is not regular"
                    if rec_st.st_size <= _MAX_OWNER_RECORD_BYTES:
                        raw = os.read(rec_fd, _MAX_OWNER_RECORD_BYTES + 1)
                        if len(raw) <= _MAX_OWNER_RECORD_BYTES:
                            owner = _parse_owner_record_bytes(raw)
                finally:
                    os.close(rec_fd)
    finally:
        os.close(owner_fd)
    return True, owner, ""


def _inspect_lock_path(lock_path: Path) -> _LockInspection:
    """Inspect ``lock_path`` without following symlinks."""
    try:
        st = os.lstat(lock_path)
    except FileNotFoundError:
        return _LockInspection(kind="absent")
    except OSError as exc:
        return _LockInspection(kind="unexpected", detail=str(exc))

    if stat.S_ISLNK(st.st_mode):
        return _LockInspection(kind="symlink", detail="lock path is a symlink")
    if not stat.S_ISDIR(st.st_mode):
        return _LockInspection(kind="non_dir", detail="lock path is not a directory")

    if not _PINNED_DIR_HANDLES:  # pragma: no cover - Windows and other non-dir_fd platforms
        return _inspect_lock_path_by_path(lock_path, st)

    try:
        dir_fd = os.open(lock_path, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    except FileNotFoundError:
        return _LockInspection(kind="absent")
    except NotADirectoryError:
        return _LockInspection(kind="non_dir", detail="lock path is not a directory")
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return _LockInspection(kind="symlink", detail="lock path is a symlink")
        return _LockInspection(kind="unexpected", detail=str(exc))

    owner: dict[str, object] | None = None
    try:
        fst = os.fstat(dir_fd)
        for entry in os.scandir(dir_fd):
            try:
                child_st = os.stat(entry.name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(child_st.st_mode):
                return _LockInspection(
                    kind="unexpected",
                    dev=fst.st_dev,
                    ino=fst.st_ino,
                    mtime=fst.st_mtime,
                    mtime_ns=fst.st_mtime_ns,
                    detail=f"lock directory contains symlink {entry.name!r}",
                )
            if entry.name == OWNER_DIR_NAME:
                if not stat.S_ISDIR(child_st.st_mode):
                    return _LockInspection(
                        kind="unexpected",
                        dev=fst.st_dev,
                        ino=fst.st_ino,
                        mtime=fst.st_mtime,
                        mtime_ns=fst.st_mtime_ns,
                        detail=f"lock entry {OWNER_DIR_NAME!r} is not a directory",
                    )
                ok, owner, detail = _read_owner_dir_fd(dir_fd)
                if not ok:
                    return _LockInspection(
                        kind="unexpected",
                        dev=fst.st_dev,
                        ino=fst.st_ino,
                        mtime=fst.st_mtime,
                        mtime_ns=fst.st_mtime_ns,
                        detail=detail,
                    )
                continue
            if stat.S_ISDIR(child_st.st_mode):
                return _LockInspection(
                    kind="unexpected",
                    dev=fst.st_dev,
                    ino=fst.st_ino,
                    mtime=fst.st_mtime,
                    mtime_ns=fst.st_mtime_ns,
                    detail=f"lock directory contains unexpected subdirectory {entry.name!r}",
                )
            if not stat.S_ISREG(child_st.st_mode):
                return _LockInspection(
                    kind="unexpected",
                    dev=fst.st_dev,
                    ino=fst.st_ino,
                    mtime=fst.st_mtime,
                    mtime_ns=fst.st_mtime_ns,
                    detail=f"lock directory contains non-regular entry {entry.name!r}",
                )
        return _LockInspection(
            kind="valid",
            dev=fst.st_dev,
            ino=fst.st_ino,
            mtime=fst.st_mtime,
            mtime_ns=fst.st_mtime_ns,
            owner=owner,
        )
    except OSError as exc:
        return _LockInspection(kind="unexpected", detail=str(exc))
    finally:
        os.close(dir_fd)


def _inspect_lock_path_by_path(  # pragma: no cover - Windows fallback
    lock_path: Path, st: os.stat_result
) -> _LockInspection:
    owner: dict[str, object] | None = None
    try:
        with os.scandir(lock_path) as it:
            for entry in it:
                if entry.is_symlink():
                    return _LockInspection(
                        kind="unexpected",
                        dev=st.st_dev,
                        ino=st.st_ino,
                        mtime=st.st_mtime,
                        mtime_ns=st.st_mtime_ns,
                        detail=f"lock directory contains symlink {entry.name!r}",
                    )
                if entry.name == OWNER_DIR_NAME:
                    if not entry.is_dir(follow_symlinks=False):
                        return _LockInspection(
                            kind="unexpected",
                            dev=st.st_dev,
                            ino=st.st_ino,
                            mtime=st.st_mtime,
                            mtime_ns=st.st_mtime_ns,
                            detail=f"lock entry {OWNER_DIR_NAME!r} is not a directory",
                        )
                    owner_dir = lock_path / OWNER_DIR_NAME
                    with os.scandir(owner_dir) as owner_it:
                        for sub in owner_it:
                            if sub.is_symlink() or not sub.is_file(follow_symlinks=False):
                                return _LockInspection(
                                    kind="unexpected",
                                    dev=st.st_dev,
                                    ino=st.st_ino,
                                    mtime=st.st_mtime,
                                    mtime_ns=st.st_mtime_ns,
                                    detail=f"unexpected entry in {OWNER_DIR_NAME}: {sub.name!r}",
                                )
                            if sub.name == OWNER_RECORD_NAME:
                                rec_path = owner_dir / OWNER_RECORD_NAME
                                if (
                                    rec_path.stat(follow_symlinks=False).st_size
                                    <= _MAX_OWNER_RECORD_BYTES
                                ):
                                    owner = _parse_owner_record_bytes(rec_path.read_bytes())
                    continue
                if entry.is_dir(follow_symlinks=False):
                    return _LockInspection(
                        kind="unexpected",
                        dev=st.st_dev,
                        ino=st.st_ino,
                        mtime=st.st_mtime,
                        mtime_ns=st.st_mtime_ns,
                        detail=f"lock directory contains unexpected subdirectory {entry.name!r}",
                    )
                if not entry.is_file(follow_symlinks=False):
                    return _LockInspection(
                        kind="unexpected",
                        dev=st.st_dev,
                        ino=st.st_ino,
                        mtime=st.st_mtime,
                        mtime_ns=st.st_mtime_ns,
                        detail=f"lock directory contains non-regular entry {entry.name!r}",
                    )
    except FileNotFoundError:
        return _LockInspection(kind="absent")
    except OSError as exc:
        return _LockInspection(kind="unexpected", detail=str(exc))
    return _LockInspection(
        kind="valid",
        dev=st.st_dev,
        ino=st.st_ino,
        mtime=st.st_mtime,
        mtime_ns=st.st_mtime_ns,
        owner=owner,
    )


def _remove_detached_lock_dir(detached: Path) -> None:
    """Safely remove a detached lock/owner/quarantine directory without following symlinks.

    Only removes ``.owner/`` (and regular non-symlink files inside it) plus
    direct regular non-symlink files in ``detached``. Refuses symlinks and
    unknown subdirectories.
    """
    if not _PINNED_DIR_HANDLES:  # pragma: no cover - Windows fallback
        _remove_detached_lock_dir_by_path(detached)
        return

    try:
        dir_fd = os.open(detached, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    except FileNotFoundError:
        return
    except NotADirectoryError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            msg = f"refusing to remove a lock path that is a symlink: {detached}"
            raise NotADirectoryError(msg) from exc
        raise

    try:
        for entry in os.scandir(dir_fd):
            try:
                child_st = os.stat(entry.name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(child_st.st_mode):
                msg = f"refusing to remove symlink {entry.name!r} inside {detached}"
                raise OSError(msg)
            if entry.name == OWNER_DIR_NAME and stat.S_ISDIR(child_st.st_mode):
                owner_fd = os.open(
                    OWNER_DIR_NAME,
                    os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                    dir_fd=dir_fd,
                )
                try:
                    for sub in os.scandir(owner_fd):
                        try:
                            sub_st = os.stat(sub.name, dir_fd=owner_fd, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if stat.S_ISLNK(sub_st.st_mode) or not stat.S_ISREG(sub_st.st_mode):
                            msg = f"refusing to remove unexpected entry {OWNER_DIR_NAME}/{sub.name}"
                            raise OSError(msg)
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(sub.name, dir_fd=owner_fd)
                finally:
                    os.close(owner_fd)
                if os.rmdir in os.supports_dir_fd:
                    with contextlib.suppress(FileNotFoundError):
                        os.rmdir(OWNER_DIR_NAME, dir_fd=dir_fd)
                else:  # pragma: no cover
                    with contextlib.suppress(FileNotFoundError):
                        os.rmdir(detached / OWNER_DIR_NAME)
                continue
            if stat.S_ISREG(child_st.st_mode):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(entry.name, dir_fd=dir_fd)
                continue
            msg = f"refusing to remove unexpected entry {entry.name!r} inside {detached}"
            raise OSError(msg)
    finally:
        os.close(dir_fd)

    with contextlib.suppress(FileNotFoundError):
        os.rmdir(detached)


def _remove_detached_lock_dir_by_path(
    detached: Path,
) -> None:  # pragma: no cover - Windows fallback
    if detached.is_symlink():
        msg = f"refusing to remove a lock path that is a symlink: {detached}"
        raise NotADirectoryError(msg)
    if not detached.exists():
        return
    if not detached.is_dir():
        msg = f"refusing to remove a non-directory lock path: {detached}"
        raise NotADirectoryError(msg)
    with os.scandir(detached) as it:
        for entry in it:
            if entry.is_symlink():
                msg = f"refusing to remove symlink {entry.name!r} inside {detached}"
                raise OSError(msg)
            if entry.name == OWNER_DIR_NAME and entry.is_dir(follow_symlinks=False):
                owner_dir = detached / OWNER_DIR_NAME
                with os.scandir(owner_dir) as owner_it:
                    for sub in owner_it:
                        if sub.is_symlink() or not sub.is_file(follow_symlinks=False):
                            msg = f"refusing to remove unexpected entry {OWNER_DIR_NAME}/{sub.name}"
                            raise OSError(msg)
                        with contextlib.suppress(FileNotFoundError):
                            Path(sub.path).unlink()
                with contextlib.suppress(FileNotFoundError):
                    owner_dir.rmdir()
                continue
            if entry.is_file(follow_symlinks=False):
                with contextlib.suppress(FileNotFoundError):
                    Path(entry.path).unlink()
                continue
            msg = f"refusing to remove unexpected entry {entry.name!r} inside {detached}"
            raise OSError(msg)
    with contextlib.suppress(FileNotFoundError):
        detached.rmdir()


def _lock_should_be_reclaimed(
    lock_path: Path,
    inspection: _LockInspection,
    *,
    fs_now: float,
    stale_after: float | None,
    is_stale: Callable[[Path], bool] | None,
) -> bool:
    if inspection.kind != "valid":
        return False

    if is_stale is not None:
        try:
            return bool(is_stale(lock_path))
        except FileNotFoundError:
            return False

    if inspection.owner is not None:
        raw_host = inspection.owner.get("host")
        raw_boot_id = inspection.owner.get("boot_id")
        raw_pidns = inspection.owner.get("pidns")
        alive = probe_process_liveness(
            pid=inspection.owner.get("pid"),
            host=raw_host if isinstance(raw_host, str) else None,
            boot_id=raw_boot_id if isinstance(raw_boot_id, str) and raw_boot_id else None,
            pidns=raw_pidns if isinstance(raw_pidns, str) and raw_pidns else None,
            create_time=parse_float(inspection.owner.get("create_time")),
            require_host=True,
        )
        if alive is False:
            return True
        if alive is True:
            return False
        if stale_after is None:
            return False
        return (fs_now - inspection.mtime) > stale_after

    if stale_after is None:
        return False
    return (fs_now - inspection.mtime) > max(stale_after, EMPTY_LOCK_GRACE_S)


def _quarantine_stale_lock(lock_path: Path, inspection: _LockInspection) -> bool:
    """Atomically quarantine a stale lock to a deterministic non-empty tombstone.

    Returns ``True`` only when ``lock_path`` is now free (quarantined by us or
    already removed by a peer). Returns ``False`` when quarantine failed so the
    caller waits until ``deadline`` instead of busy-spinning.
    """
    quarantine_path = _quarantine_path_for_inspection(lock_path, inspection)
    expected_token = inspection.safe_owner_token

    try:
        os.lstat(quarantine_path)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    else:
        # Tombstone for this exact lock generation already exists: another
        # contender already quarantined it, so whatever is at lock_path now
        # belongs to a successor.
        return False

    try:
        os.rename(lock_path, quarantine_path)
    except FileNotFoundError:
        return True
    except FileExistsError:
        return False
    except OSError as exc:
        log.debug("Could not quarantine stale lock %s -> %s: %s", lock_path, quarantine_path, exc)
        return False

    # Defense-in-depth: if a normal release + immediate re-acquire raced with a
    # remote/custom stale check, never keep a different holder's lock quarantined.
    quarantined = _inspect_lock_path(quarantine_path)
    actual_token = quarantined.safe_owner_token
    inode_mismatch = (
        quarantined.kind == "valid"
        and inspection.ino != 0
        and quarantined.ino != 0
        and (quarantined.dev, quarantined.ino) != (inspection.dev, inspection.ino)
    )
    token_mismatch = expected_token is not None and actual_token != expected_token
    if inode_mismatch or token_mismatch:
        log.warning(
            "Quarantined lock %s identity mismatch (token %s vs %s); attempting restore",
            lock_path,
            actual_token,
            expected_token,
        )
        with contextlib.suppress(OSError):
            os.rename(quarantine_path, lock_path)
        return False

    # Ensure legacy tombstones (without .owner/) are non-empty so a second
    # contender's rename onto quarantine_path fails atomically with ENOTEMPTY.
    if not (quarantine_path / OWNER_DIR_NAME).exists():
        with contextlib.suppress(OSError):
            with (quarantine_path / _QUARANTINED_SENTINEL).open("x", encoding="utf-8") as fh:
                fh.write("quarantined\n")

    # Reset tombstone mtime to server-now so QUARANTINE_RETENTION_S counts from
    # quarantine time rather than the stale lock's historical mtime.
    with contextlib.suppress(OSError):
        os.utime(quarantine_path, None)
    return True


def _prune_expired_quarantines(
    lock_path: Path,
    *,
    fs_now: float,
    retention_s: float = QUARANTINE_RETENTION_S,
) -> None:
    """Best-effort prune expired ``.<name>.stale-*`` tombstones without following symlinks."""
    prefix = _quarantine_prefix(lock_path)
    try:
        with os.scandir(lock_path.parent) as entries:
            for entry in entries:
                if not entry.name.startswith(prefix):
                    continue
                if entry.is_symlink():
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if (fs_now - st.st_mtime) > retention_s:
                    with contextlib.suppress(OSError):
                        _remove_detached_lock_dir(Path(entry.path))
    except OSError:
        log.debug("Could not scan %s for expired lock tombstones", lock_path.parent, exc_info=True)


def _format_timeout_message(
    lock_path: Path,
    timeout: float,
    inspection: _LockInspection,
    fs_now: float,
) -> str:
    details: list[str] = []
    if inspection.kind in {"symlink", "non_dir", "unexpected"}:
        details.append(inspection.detail or f"path state={inspection.kind}")
    elif inspection.kind == "valid":
        age_s = max(0.0, fs_now - inspection.mtime)
        if inspection.owner is not None:
            pid = inspection.owner.get("pid", "?")
            host = inspection.owner.get("host", "?")
            token = inspection.owner.get("token", "?")
            details.append(f"held by pid={pid} host={host} token={token} age={age_s:.1f}s")
        else:
            details.append(f"held by unknown owner age={age_s:.1f}s")
    else:
        details.append("contended by another process")

    detail_str = "; ".join(details)
    return (
        f"could not acquire lock {lock_path} within {timeout:g}s "
        f"({detail_str}; inspect the lock directory and confirm the holder "
        f"process is no longer active before removing it)"
    )


def acquire_mkdir_lock(
    lock_path: Path,
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    poll_interval: float = DEFAULT_POLL_INTERVAL_S,
    stale_after: float | None = DEFAULT_STALE_AFTER_S,
    is_stale: Callable[[Path], bool] | None = None,
) -> MkdirLockLease:
    """Acquire a mkdir lock and return an explicit token-bound release handle.

    Prefer :func:`mkdir_lock` when the critical section can be expressed as a
    context manager. Use this function only when acquisition and release are
    necessarily split across separate lifecycle calls.

    Args:
        lock_path: Directory path used as the lock token.
        timeout: Maximum seconds to wait for acquisition before raising.
        poll_interval: Seconds between attempts when the lock is held.
        stale_after: Age-based stale-reclaim threshold for unknown-scope or
            legacy locks. ``None`` disables age-based reclaim while preserving
            scoped dead-PID reclaim on the local host.
        is_stale: Optional caller-specific stale predicate. When provided, it
            decides whether a valid held lock should be quarantined.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    token = secrets.token_hex(16)
    prepared_owner_dir, probe_fs_time, probe_mono = _prepare_owner_dir(lock_path, token)
    prepared_consumed = False

    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                os.mkdir(lock_path)
            except FileExistsError:
                fs_now = probe_fs_time + (time.monotonic() - probe_mono)
                inspection = _inspect_lock_path(lock_path)
                if inspection.kind == "absent":
                    if time.monotonic() >= deadline:
                        raise MkdirLockTimeoutError(
                            _format_timeout_message(lock_path, timeout, inspection, fs_now)
                        ) from None
                    continue
                if inspection.kind != "valid":
                    log.debug("Refusing to reclaim lock path %s: %s", lock_path, inspection.detail)
                elif _lock_should_be_reclaimed(
                    lock_path,
                    inspection,
                    fs_now=fs_now,
                    stale_after=stale_after,
                    is_stale=is_stale,
                ):
                    if _quarantine_stale_lock(lock_path, inspection):
                        continue
                if time.monotonic() >= deadline:
                    raise MkdirLockTimeoutError(
                        _format_timeout_message(lock_path, timeout, inspection, fs_now)
                    ) from None
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(poll_interval, remaining))
                continue
            except PermissionError as exc:
                if not _is_transient_permission_error(exc):
                    raise
                if time.monotonic() >= deadline:
                    msg = (
                        f"could not acquire lock {lock_path} within {timeout:g}s "
                        f"(transient permission error: {exc})"
                    )
                    raise MkdirLockTimeoutError(msg) from exc
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(poll_interval, remaining))
                continue

            lock_stat: os.stat_result | None = None
            try:
                lock_stat = os.lstat(lock_path)
                if not stat.S_ISDIR(lock_stat.st_mode):
                    msg = f"lock path {lock_path} is not a directory after mkdir"
                    raise NotADirectoryError(msg)
                os.rename(prepared_owner_dir, lock_path / OWNER_DIR_NAME)
                prepared_consumed = True
            except BaseException:
                if lock_stat is not None:
                    with contextlib.suppress(OSError):
                        current = os.lstat(lock_path)
                        if (
                            stat.S_ISDIR(current.st_mode)
                            and (current.st_dev, current.st_ino)
                            == (lock_stat.st_dev, lock_stat.st_ino)
                            and not (lock_path / OWNER_DIR_NAME).exists()
                        ):
                            os.rmdir(lock_path)
                raise

            fs_now = probe_fs_time + (time.monotonic() - probe_mono)
            _prune_expired_quarantines(lock_path, fs_now=fs_now)
            return MkdirLockLease(
                lock_path=lock_path,
                token=token,
                dev=lock_stat.st_dev,
                ino=lock_stat.st_ino,
            )
    finally:
        if not prepared_consumed:
            with contextlib.suppress(OSError):
                _remove_detached_lock_dir(prepared_owner_dir)


def release_mkdir_lock(
    lock_path: Path,
    *,
    token: str | None = None,
    expected_dev: int | None = None,
    expected_ino: int | None = None,
) -> bool:
    """Release a mkdir lock path by atomic rename and cleanup.

    When *token* and/or *(expected_dev, expected_ino)* are provided, releases
    only if the lock at ``lock_path`` still matches that identity; otherwise
    returns ``False`` without touching any successor's lock.

    Raises :class:`NotADirectoryError` if ``lock_path`` is a symlink or
    non-directory, and :class:`OSError` if the lock contains unexpected
    subdirectories or symlinks.
    """
    inspection = _inspect_lock_path(lock_path)
    if inspection.kind == "absent":
        return False
    if inspection.kind in {"symlink", "non_dir"}:
        msg = f"refusing to release lock path {lock_path}: {inspection.detail}"
        raise NotADirectoryError(msg)

    if (
        expected_dev is not None
        and expected_ino is not None
        and (inspection.dev, inspection.ino) != (expected_dev, expected_ino)
    ):
        return False

    if token is not None:
        if inspection.owner is None or inspection.owner.get("token") != token:
            return False

    if inspection.kind == "unexpected":
        msg = f"refusing to release lock path {lock_path}: {inspection.detail}"
        raise OSError(msg)

    if token is not None and _SAFE_TOKEN_RE.fullmatch(token):
        detached = _quarantine_path_for_token(lock_path, token)
    else:
        detached = lock_path.parent / f".{lock_path.name}.released-{secrets.token_hex(8)}"

    try:
        os.rename(lock_path, detached)
    except FileNotFoundError:
        return False
    except FileExistsError:
        return False
    except OSError as exc:
        if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
            return False
        if _is_transient_permission_error(exc):
            return False
        raise

    try:
        _remove_detached_lock_dir(detached)
    except OSError:
        log.warning("Failed to remove detached lock directory %s", detached, exc_info=True)
    return True


@contextlib.contextmanager
def mkdir_lock(
    lock_path: Path,
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    poll_interval: float = DEFAULT_POLL_INTERVAL_S,
    stale_after: float | None = DEFAULT_STALE_AFTER_S,
    is_stale: Callable[[Path], bool] | None = None,
) -> Generator[None]:
    """Hold an exclusive advisory lock at ``lock_path``.

    The lock is represented by a directory at ``lock_path`` containing an
    internal ``.owner/record.json`` generation record. Acquisition calls
    ``mkdir`` until it succeeds, treating ``EEXIST`` as "held by someone else"
    and polling until the holder releases (or the lock is quarantined as stale).

    Args:
        lock_path: Where to create the lock directory. Parent is created
            if missing.
        timeout: Maximum seconds to wait for acquisition before raising
            :class:`MkdirLockTimeoutError`.
        poll_interval: Seconds between attempts when the lock is held.
        stale_after: Seconds after which an unknown-scope or legacy lock is
            considered stale and may be quarantined. ``None`` disables
            age-based reclaim while still reclaiming provably dead local locks.
        is_stale: Optional caller-specific stale predicate.

    Raises:
        MkdirLockTimeoutError: Lock could not be acquired within ``timeout``.
    """
    lease = acquire_mkdir_lock(
        lock_path,
        timeout=timeout,
        poll_interval=poll_interval,
        stale_after=stale_after,
        is_stale=is_stale,
    )
    try:
        yield
    finally:
        try:
            lease.release()
        except OSError:
            log.debug("Could not release lock %s", lock_path, exc_info=True)
