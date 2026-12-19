"""NFS-safe advisory file lock using ``mkdir(2)`` with owner-generation directories.

This module provides cross-process and cross-host advisory mutual exclusion on
shared filesystems (NFS, Filestore, SMB, local disk) using atomic directory
creation, non-empty owner-generation directories, release-by-rename, and
single-reclaimer deterministic stale-lock quarantine.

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
   exclusive ``"x"`` create) with ``host``, ``machine_id``, ``boot_id``,
   ``pidns``, ``timens``, ``pid``, ``create_time``, ``start_ticks``, ``token``, and
   ``acquired_at``. Disk-full or permission
   errors fail cleanly before touching ``lock_path``.
2. **Elect via ``mkdir(2)`` & pinned ``.owner`` install**: call
   ``os.mkdir(lock_path)`` (never rename onto ``lock_path``), pin the new
   directory via ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW`` on POSIX, fingerprint
   ``(st_dev, st_ino)``, atomically move the prepared non-empty owner directory
   into ``.owner`` via ``dst_dir_fd``, and re-verify ``os.lstat(lock_path)``
   still points at the same inode. Because ``.owner/`` is a non-empty directory
   and installed via the pinned descriptor, a stalled creator can never hijack
   or overwrite a successor's lock. Caller-written direct regular files inside
   ``<lock>`` (such as an external ``<lock>/owner`` marker) never collide with
   ``.owner/`` and are cleanly removed on release or reclaim.
3. **Symlink & non-directory refusal**: inspect ``lock_path`` via ``os.lstat``
   and (on POSIX) ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW``, verifying the
   descriptor was not detached/unlinked mid-scan. Symlinks, non-dirs, and locks
   containing unexpected subdirectories or symlinks are refused without
   deleting external targets and without busy-spinning.
4. **Release-by-rename**: verify ``(st_dev, st_ino)`` and ``.owner/record.json``
   token. In fail-closed mode (``stale_after=None`` and ``is_stale=None``, the
   default), rename ``lock_path`` to ``.<name>.released-<token>`` and
   synchronously remove it so normal release leaves zero sidecar clutter. When
   timed or predicate-based reclaim is enabled, release moves ``lock_path`` into
   the same deterministic ``.<name>.stale-<token>/dir`` quarantine container
   used by reclaimers and retains that tombstone for the retention window so a
   delayed waiter can never evict an innocent successor.
5. **Single-reclaimer deterministic quarantine**: when a lock is provably dead
   on the local scope (strictly matching ``host``, ``machine_id``, ``boot_id``,
   ``pidns``, and ``timens``, or recorded during an earlier boot of this machine
   from the host's own PID namespace) or explicitly opted into ``stale_after`` /
   ``is_stale`` reclaim (measured via filesystem server timestamps immune to
   cross-host wall-clock skew),
   contenders elect a single reclaimer via ``os.mkdir(.<name>.stale-<id>)``,
   mark it non-empty with ``.quarantined``, re-verify ``(st_dev, st_ino)``, and
   move ``lock_path`` to ``.<name>.stale-<id>/dir``.
6. **Time-bounded ABA safety**: expired ``.stale-*``, ``.released-*``, and
   ``.owner-*`` sidecars are pruned only after
   ``max(QUARANTINE_RETENTION_S, timeout + QUARANTINE_RETENTION_S)`` measured
   on the filesystem server clock. Any contender stalled within that retention
   window is atomically blocked from causing an ABA eviction; pauses strictly
   longer than the retention window are outside the time-bounded ABA guarantee.

# Tuning

- **Default (fail-closed, ``stale_after=None``)**: local dead processes in the
  same host, boot session, and PID namespace are reclaimed immediately; live
  local processes and remote/unknown-scope holders are never evicted by age.
  This prevents unfenced timed takeovers during pauses or slow I/O.
- **With timed reclaim (``stale_after=<seconds>``)**: set ``stale_after``
  strictly greater than the worst-case critical-section hold time (or
  ``>= 3 * heartbeat_interval + max_pause`` with a heartbeat) AND set
  ``timeout > stale_after`` so waiting contenders can recover a crashed remote
  holder before timing out.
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
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from metaproc.io._lock_fs import (
    O_CLOEXEC,
    O_DIRECTORY,
    O_NOFOLLOW,
    PINNED_DIR_HANDLES,
    QUARANTINE_PAYLOAD_DIR,
    QUARANTINED_SENTINEL,
    WIN_PERMISSION_RETRY_POLL_S,
    WIN_PERMISSION_RETRY_S,
    is_transient_win_permission_error,
    prune_expired_sidecars,
    quarantine_dir_atomically,
    remove_dir_tree_safely,
    retry_on_win_permission,
    touch_dir_fd_or_path,
    write_sentinel_in_dir_fd,
)
from metaproc.io.process_liveness import (
    current_process_identity,
    parse_float,
    probe_process_liveness,
)

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 30.0
DEFAULT_POLL_INTERVAL_S = 0.05
DEFAULT_STALE_AFTER_S: float | None = None
EMPTY_LOCK_GRACE_S = 5.0
QUARANTINE_RETENTION_S = 300.0
_OWNER_REFRESH_INTERVAL_S = QUARANTINE_RETENTION_S / 4.0
_CONTENTION_PRUNE_INTERVAL_S = 1.0

OWNER_DIR_NAME = ".owner"
OWNER_RECORD_NAME = "record.json"
_MAX_OWNER_RECORD_BYTES = 65_536
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_LOCK_ALLOWED_SUBDIRS = frozenset({OWNER_DIR_NAME})
_SIDECAR_ALLOWED_SUBDIRS = frozenset({QUARANTINE_PAYLOAD_DIR, OWNER_DIR_NAME})

_PINNED_DIR_HANDLES = PINNED_DIR_HANDLES


class MkdirLockTimeoutError(RuntimeError):
    """Raised when a mkdir lock cannot be acquired within the timeout."""


@dataclass(frozen=True)
class MkdirLockLease:
    """Explicit lease for split acquire/release mkdir-lock flows."""

    lock_path: Path
    token: str | None = None
    dev: int | None = None
    ino: int | None = None
    retain_release_tombstone: bool = False

    def release(self) -> bool:
        """Release this lease if it is still owned by this holder."""
        return release_mkdir_lock(
            self.lock_path,
            token=self.token,
            expected_dev=self.dev,
            expected_ino=self.ino,
            retain_tombstone=self.retain_release_tombstone,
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


def _quarantine_prefix(lock_path: Path) -> str:
    return f".{lock_path.name}.stale-"


def _released_prefix(lock_path: Path) -> str:
    return f".{lock_path.name}.released-"


def _owner_staging_prefix(lock_path: Path) -> str:
    return f".{lock_path.name}.owner-"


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
    prepared = lock_path.parent / f"{_owner_staging_prefix(lock_path)}{token}"
    ident = current_process_identity()
    record: dict[str, object] = {
        "version": 1,
        "token": token,
        "host": ident.host,
        "boot_id": ident.boot_id,
        "pidns": ident.pidns,
        "pid": ident.pid,
        "create_time": ident.create_time,
        "machine_id": ident.machine_id,
        "start_ticks": ident.start_ticks,
        "timens": ident.timens,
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


def _read_owner_dir_fd(parent_fd: int) -> tuple[bool, dict[str, object] | None, bool, str]:
    """Inspect ``.owner`` via a pinned parent directory handle.

    Returns ``(ok, owner_record, mutated, detail)``. ``ok=False`` indicates an
    unsafe symlink or unexpected entry inside ``.owner``; ``mutated=True``
    indicates an entry vanished mid-scan (concurrent release/cleanup).
    """
    try:
        owner_fd = os.open(
            OWNER_DIR_NAME,
            os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC,
            dir_fd=parent_fd,
        )
    except FileNotFoundError:
        return True, None, True, ""
    except NotADirectoryError:
        return False, None, False, f"{OWNER_DIR_NAME!r} is not a directory"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return False, None, False, f"{OWNER_DIR_NAME!r} is a symlink"
        if exc.errno == errno.ESTALE:
            return True, None, True, ""
        return False, None, False, f"cannot open {OWNER_DIR_NAME!r}: {exc}"

    owner: dict[str, object] | None = None
    mutated = False
    try:
        with os.scandir(owner_fd) as entries:
            for entry in entries:
                try:
                    child_st = os.stat(entry.name, dir_fd=owner_fd, follow_symlinks=False)
                except FileNotFoundError:
                    mutated = True
                    continue
                if stat.S_ISLNK(child_st.st_mode):
                    return False, None, False, f"{OWNER_DIR_NAME}/{entry.name} is a symlink"
                if not stat.S_ISREG(child_st.st_mode):
                    return (
                        False,
                        None,
                        False,
                        f"{OWNER_DIR_NAME}/{entry.name} is not a regular file",
                    )
                if entry.name == OWNER_RECORD_NAME:
                    try:
                        rec_fd = os.open(
                            OWNER_RECORD_NAME,
                            os.O_RDONLY | O_NOFOLLOW | O_CLOEXEC,
                            dir_fd=owner_fd,
                        )
                    except FileNotFoundError:
                        mutated = True
                        continue
                    except OSError as exc:
                        if exc.errno == errno.ESTALE:
                            mutated = True
                            continue
                        return (
                            False,
                            None,
                            False,
                            f"cannot open {OWNER_DIR_NAME}/{OWNER_RECORD_NAME}: {exc}",
                        )
                    try:
                        rec_st = os.fstat(rec_fd)
                        if not stat.S_ISREG(rec_st.st_mode):
                            return (
                                False,
                                None,
                                False,
                                f"{OWNER_DIR_NAME}/{OWNER_RECORD_NAME} is not regular",
                            )
                        if rec_st.st_size <= _MAX_OWNER_RECORD_BYTES:
                            raw = os.read(rec_fd, _MAX_OWNER_RECORD_BYTES + 1)
                            if len(raw) <= _MAX_OWNER_RECORD_BYTES:
                                owner = _parse_owner_record_bytes(raw)
                    except OSError as exc:
                        if exc.errno == errno.ESTALE:
                            mutated = True
                            continue
                        return (
                            False,
                            None,
                            False,
                            f"cannot read {OWNER_DIR_NAME}/{OWNER_RECORD_NAME}: {exc}",
                        )
                    finally:
                        os.close(rec_fd)
    except FileNotFoundError:
        return True, None, True, ""
    except OSError as exc:
        if exc.errno == errno.ESTALE:
            return True, None, True, ""
        return False, None, False, f"cannot scan {OWNER_DIR_NAME!r}: {exc}"
    finally:
        os.close(owner_fd)
    return True, owner, mutated, ""


def _dir_handle_matches_live_path(lock_path: Path, dir_fd: int, fst: os.stat_result) -> bool:
    """Return True only if *dir_fd* is still linked and *lock_path* still names its inode."""
    try:
        post_fst = os.fstat(dir_fd)
    except OSError:
        return False
    if post_fst.st_nlink == 0:
        return False
    try:
        live_st = os.lstat(lock_path)
    except OSError:
        return False
    return stat.S_ISDIR(live_st.st_mode) and (live_st.st_dev, live_st.st_ino) == (
        fst.st_dev,
        fst.st_ino,
    )


def _inspect_lock_path(lock_path: Path) -> _LockInspection:
    """Inspect ``lock_path`` without following symlinks."""
    try:
        st = os.lstat(lock_path)
    except FileNotFoundError:
        return _LockInspection(kind="absent")
    except OSError as exc:
        if exc.errno == errno.ESTALE:
            return _LockInspection(kind="absent")
        return _LockInspection(kind="unexpected", detail=str(exc))

    if stat.S_ISLNK(st.st_mode):
        return _LockInspection(kind="symlink", detail="lock path is a symlink")
    if not stat.S_ISDIR(st.st_mode):
        return _LockInspection(kind="non_dir", detail="lock path is not a directory")

    if not _PINNED_DIR_HANDLES:  # pragma: no cover - Windows and other non-dir_fd platforms
        return _inspect_lock_path_by_path(lock_path, st)

    try:
        dir_fd = os.open(lock_path, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
    except FileNotFoundError:
        return _LockInspection(kind="absent")
    except NotADirectoryError:
        return _LockInspection(kind="non_dir", detail="lock path is not a directory")
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return _LockInspection(kind="symlink", detail="lock path is a symlink")
        if exc.errno == errno.ESTALE:
            return _LockInspection(kind="absent")
        return _LockInspection(kind="unexpected", detail=str(exc))

    owner: dict[str, object] | None = None
    mutated = False
    try:
        fst = os.fstat(dir_fd)
        with os.scandir(dir_fd) as entries:
            for entry in entries:
                try:
                    child_st = os.stat(entry.name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    mutated = True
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
                    ok, owner, owner_mutated, detail = _read_owner_dir_fd(dir_fd)
                    mutated = mutated or owner_mutated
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

        # Reject snapshots taken from a directory descriptor that was detached,
        # unlinked, or replaced while we were scanning it (prevents synthesizing
        # a stale legacy record for a concurrently released lock).
        if not _dir_handle_matches_live_path(lock_path, dir_fd, fst):
            return _LockInspection(kind="absent")
        if mutated and owner is None:
            return _LockInspection(kind="absent")

        return _LockInspection(
            kind="valid",
            dev=fst.st_dev,
            ino=fst.st_ino,
            mtime=fst.st_mtime,
            mtime_ns=fst.st_mtime_ns,
            owner=owner,
        )
    except FileNotFoundError:
        return _LockInspection(kind="absent")
    except OSError as exc:
        if exc.errno == errno.ESTALE:
            return _LockInspection(kind="absent")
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
        live_st = os.lstat(lock_path)
        if not stat.S_ISDIR(live_st.st_mode):
            return _LockInspection(kind="absent")
        if st.st_ino != 0 and (live_st.st_dev, live_st.st_ino) != (st.st_dev, st.st_ino):
            return _LockInspection(kind="absent")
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
    """Safely remove a detached lock or owner staging directory without following symlinks."""
    remove_dir_tree_safely(detached, allowed_subdirs=_LOCK_ALLOWED_SUBDIRS)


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
        raw_machine_id = inspection.owner.get("machine_id")
        raw_timens = inspection.owner.get("timens")
        alive = probe_process_liveness(
            pid=inspection.owner.get("pid"),
            host=raw_host if isinstance(raw_host, str) else None,
            machine_id=(
                raw_machine_id if isinstance(raw_machine_id, str) and raw_machine_id else None
            ),
            boot_id=raw_boot_id if isinstance(raw_boot_id, str) and raw_boot_id else None,
            pidns=raw_pidns if isinstance(raw_pidns, str) and raw_pidns else None,
            timens=raw_timens if isinstance(raw_timens, str) and raw_timens else None,
            create_time=parse_float(inspection.owner.get("create_time")),
            start_ticks=inspection.owner.get("start_ticks"),
            require_host=True,
            require_boot_id=True,
            require_pidns=True,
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
    """Atomically quarantine a stale lock using single-reclaimer ``mkdir`` election."""
    quarantine_wrapper = _quarantine_path_for_inspection(lock_path, inspection)
    return quarantine_dir_atomically(
        lock_path,
        quarantine_wrapper,
        expected_dev=inspection.dev,
        expected_ino=inspection.ino,
    )


def _prune_expired_quarantines(
    lock_path: Path,
    *,
    fs_now: float,
    retention_s: float = QUARANTINE_RETENTION_S,
    exclude_names: frozenset[str] = frozenset(),
) -> None:
    """Best-effort prune expired lock sidecars (``.stale-*``, ``.released-*``, ``.owner-*``)."""
    prefixes = (
        _quarantine_prefix(lock_path),
        _released_prefix(lock_path),
        _owner_staging_prefix(lock_path),
    )
    prune_expired_sidecars(
        lock_path.parent,
        match_name=lambda name: name.startswith(prefixes),
        fs_now=fs_now,
        retention_s=retention_s,
        allowed_subdirs=_SIDECAR_ALLOWED_SUBDIRS,
        exclude_names=exclude_names,
    )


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


def _cleanup_empty_lock_dir(
    lock_path: Path,
    lock_stat: os.stat_result,
    *,
    dir_fd: int | None = None,
) -> None:
    """Remove *lock_path* only if it is still our live empty directory (no ``.owner``)."""
    with contextlib.suppress(OSError):
        if dir_fd is not None:
            if not _dir_handle_matches_live_path(lock_path, dir_fd, lock_stat):
                return
        else:
            current = os.lstat(lock_path)
            if not stat.S_ISDIR(current.st_mode):
                return
            if lock_stat.st_ino != 0 and (current.st_dev, current.st_ino) != (
                lock_stat.st_dev,
                lock_stat.st_ino,
            ):
                return
        if not (lock_path / OWNER_DIR_NAME).exists():
            os.rmdir(lock_path)


def _refresh_prepared_owner_dir(prepared_owner_dir: Path) -> bool:
    """Refresh mtime on *prepared_owner_dir* without following symlinks.

    Returns ``True`` when the staging directory still exists, or ``False`` when
    it vanished and must be recreated.
    """
    if _PINNED_DIR_HANDLES:
        try:
            fd = os.open(
                prepared_owner_dir,
                os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC,
            )
        except FileNotFoundError:
            return False
        except OSError:
            return prepared_owner_dir.exists()
        try:
            with contextlib.suppress(OSError):
                touch_dir_fd_or_path(fd, prepared_owner_dir)
            return True
        finally:
            os.close(fd)
    try:
        if prepared_owner_dir.is_symlink() or not prepared_owner_dir.is_dir():
            return False
        touch_dir_fd_or_path(None, prepared_owner_dir)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return prepared_owner_dir.exists()


def _install_owner_dir_pinned(
    lock_path: Path,
    prepared_owner_dir: Path,
    *,
    deadline: float,
) -> tuple[os.stat_result | None, bool, bool]:
    """Install *prepared_owner_dir* into *lock_path* via a pinned descriptor.

    Returns ``(lock_stat, prepared_consumed, displaced)``. When ``displaced`` is
    ``True``, *lock_path* was quarantined, replaced, or its staging directory
    vanished before initialization completed and the caller must not return a
    lease.
    """
    if _PINNED_DIR_HANDLES:
        dir_fd = -1
        lock_stat: os.stat_result | None = None
        prepared_consumed = False
        try:
            try:
                dir_fd = os.open(
                    lock_path,
                    os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC,
                )
            except FileNotFoundError, NotADirectoryError:
                return None, False, True
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.ESTALE}:
                    return None, False, True
                raise

            lock_stat = os.fstat(dir_fd)
            try:
                retry_on_win_permission(
                    lambda: os.rename(prepared_owner_dir, OWNER_DIR_NAME, dst_dir_fd=dir_fd),
                    deadline=deadline,
                )
            except FileExistsError:
                return None, False, True
            except FileNotFoundError:
                _cleanup_empty_lock_dir(lock_path, lock_stat, dir_fd=dir_fd)
                return None, False, True
            except OSError as exc:
                if exc.errno in {errno.ENOENT, errno.ESTALE}:
                    _cleanup_empty_lock_dir(lock_path, lock_stat, dir_fd=dir_fd)
                    return None, False, True
                if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                    return None, False, True
                raise
            prepared_consumed = True

            if not _dir_handle_matches_live_path(lock_path, dir_fd, lock_stat):
                return None, True, True
            return lock_stat, True, False
        except BaseException:
            if lock_stat is not None and not prepared_consumed:
                _cleanup_empty_lock_dir(
                    lock_path,
                    lock_stat,
                    dir_fd=dir_fd if dir_fd >= 0 else None,
                )
            raise
        finally:
            if dir_fd >= 0:
                os.close(dir_fd)

    # Platform fallback without dir_fd support (Windows).
    lock_stat = None
    prepared_consumed = False
    try:
        try:
            lock_stat = os.lstat(lock_path)
        except FileNotFoundError:
            return None, False, True
        if not stat.S_ISDIR(lock_stat.st_mode):
            return None, False, True
        try:
            retry_on_win_permission(
                lambda: os.rename(prepared_owner_dir, lock_path / OWNER_DIR_NAME),
                deadline=deadline,
            )
        except FileExistsError:
            return None, False, True
        except FileNotFoundError:
            _cleanup_empty_lock_dir(lock_path, lock_stat)
            return None, False, True
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                _cleanup_empty_lock_dir(lock_path, lock_stat)
                return None, False, True
            if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                return None, False, True
            raise
        prepared_consumed = True

        try:
            live_st = os.lstat(lock_path)
        except FileNotFoundError:
            return None, True, True
        if not stat.S_ISDIR(live_st.st_mode):
            return None, True, True
        if lock_stat.st_ino != 0 and (live_st.st_dev, live_st.st_ino) != (
            lock_stat.st_dev,
            lock_stat.st_ino,
        ):
            return None, True, True
        return lock_stat, True, False
    except BaseException:
        if lock_stat is not None and not prepared_consumed:
            _cleanup_empty_lock_dir(lock_path, lock_stat)
        raise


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
            legacy locks. Defaults to ``None`` (fail-closed): provably dead
            local holders in the same host/boot/pidns are reclaimed
            immediately, while remote or unknown-scope locks require an
            explicit ``stale_after`` (with ``timeout > stale_after``) or
            operator cleanup.
        is_stale: Optional caller-specific stale predicate. When provided, it
            decides whether a valid held lock should be quarantined.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    token = secrets.token_hex(16)
    prepared_owner_dir, probe_fs_time, probe_mono = _prepare_owner_dir(lock_path, token)
    prepared_consumed = False
    retain_release_tombstone = stale_after is not None or is_stale is not None
    retention_s = max(QUARANTINE_RETENTION_S, max(0.0, timeout) + QUARANTINE_RETENTION_S)
    last_owner_touch_mono = probe_mono
    last_contention_prune_mono: float | None = None

    deadline = time.monotonic() + timeout
    try:
        while True:
            now_mono = time.monotonic()
            if (now_mono - last_owner_touch_mono) >= _OWNER_REFRESH_INTERVAL_S:
                if not _refresh_prepared_owner_dir(prepared_owner_dir):
                    token = secrets.token_hex(16)
                    prepared_owner_dir, probe_fs_time, probe_mono = _prepare_owner_dir(
                        lock_path, token
                    )
                    prepared_consumed = False
                    last_owner_touch_mono = probe_mono
                else:
                    last_owner_touch_mono = now_mono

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
                    prune_now = time.monotonic()
                    if (
                        last_contention_prune_mono is None
                        or (prune_now - last_contention_prune_mono) >= _CONTENTION_PRUNE_INTERVAL_S
                    ):
                        _prune_expired_quarantines(
                            lock_path,
                            fs_now=fs_now,
                            retention_s=retention_s,
                            exclude_names=frozenset({prepared_owner_dir.name}),
                        )
                        last_contention_prune_mono = prune_now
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
                if not is_transient_win_permission_error(exc):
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

            lock_stat, prepared_consumed, displaced = _install_owner_dir_pinned(
                lock_path,
                prepared_owner_dir,
                deadline=deadline,
            )
            if displaced or lock_stat is None:
                fs_now = probe_fs_time + (time.monotonic() - probe_mono)
                if time.monotonic() >= deadline:
                    inspection = _inspect_lock_path(lock_path)
                    raise MkdirLockTimeoutError(
                        _format_timeout_message(lock_path, timeout, inspection, fs_now)
                    ) from None
                if prepared_consumed or not prepared_owner_dir.exists():
                    if not prepared_consumed:
                        with contextlib.suppress(OSError):
                            _remove_detached_lock_dir(prepared_owner_dir)
                    token = secrets.token_hex(16)
                    prepared_owner_dir, probe_fs_time, probe_mono = _prepare_owner_dir(
                        lock_path, token
                    )
                    prepared_consumed = False
                    last_owner_touch_mono = probe_mono
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(poll_interval, remaining))
                continue

            fs_now = probe_fs_time + (time.monotonic() - probe_mono)
            _prune_expired_quarantines(
                lock_path,
                fs_now=fs_now,
                retention_s=retention_s,
            )
            return MkdirLockLease(
                lock_path=lock_path,
                token=token,
                dev=lock_stat.st_dev,
                ino=lock_stat.st_ino,
                retain_release_tombstone=retain_release_tombstone,
            )
    finally:
        if not prepared_consumed:
            with contextlib.suppress(OSError):
                _remove_detached_lock_dir(prepared_owner_dir)


def _release_into_retained_tombstone(
    lock_path: Path,
    quarantine_wrapper: Path,
    *,
    expected_dev: int | None,
    expected_ino: int | None,
) -> bool:
    """Move *lock_path* into ``quarantine_wrapper/dir`` and retain it for ABA safety."""
    try:
        os.mkdir(quarantine_wrapper)
    except FileExistsError:
        pass
    except OSError:
        raise

    if _PINNED_DIR_HANDLES:
        try:
            q_fd = os.open(
                quarantine_wrapper,
                os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC,
            )
        except NotADirectoryError as exc:
            msg = f"refusing to release lock into non-directory tombstone {quarantine_wrapper}"
            raise OSError(msg) from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                msg = f"refusing to release lock into symlink tombstone {quarantine_wrapper}"
                raise OSError(msg) from exc
            msg = f"refusing to release lock into unreadable tombstone {quarantine_wrapper}: {exc}"
            raise OSError(msg) from exc

        try:
            with contextlib.suppress(OSError):
                write_sentinel_in_dir_fd(q_fd)

            try:
                cur = os.lstat(lock_path)
            except FileNotFoundError:
                return False
            if not stat.S_ISDIR(cur.st_mode):
                return False
            if (
                expected_dev is not None
                and expected_ino is not None
                and (cur.st_dev, cur.st_ino) != (expected_dev, expected_ino)
            ):
                return False

            try:
                os.rename(lock_path, QUARANTINE_PAYLOAD_DIR, dst_dir_fd=q_fd)
            except FileNotFoundError, FileExistsError:
                return False
            except OSError as exc:
                if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                    return False
                raise

            with contextlib.suppress(OSError):
                touch_dir_fd_or_path(q_fd, quarantine_wrapper)
            return True
        finally:
            os.close(q_fd)

    # Platform fallback without dir_fd support (Windows).
    try:
        q_st = os.lstat(quarantine_wrapper)
    except OSError as exc:
        msg = f"refusing to release lock into unreadable tombstone {quarantine_wrapper}: {exc}"
        raise OSError(msg) from exc
    if stat.S_ISLNK(q_st.st_mode) or not stat.S_ISDIR(q_st.st_mode):
        msg = f"refusing to release lock into non-directory tombstone {quarantine_wrapper}"
        raise OSError(msg)

    with contextlib.suppress(OSError):
        with (quarantine_wrapper / QUARANTINED_SENTINEL).open("x", encoding="utf-8") as fh:
            fh.write("quarantined\n")

    try:
        cur = os.lstat(lock_path)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(cur.st_mode):
        return False
    if (
        expected_dev is not None
        and expected_ino is not None
        and (cur.st_dev, cur.st_ino) != (expected_dev, expected_ino)
    ):
        return False

    dest = quarantine_wrapper / QUARANTINE_PAYLOAD_DIR
    try:
        os.rename(lock_path, dest)
    except FileNotFoundError, FileExistsError:
        return False
    except OSError as exc:
        if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
            return False
        raise

    with contextlib.suppress(OSError):
        touch_dir_fd_or_path(None, quarantine_wrapper)
    return True


def release_mkdir_lock(
    lock_path: Path,
    *,
    token: str | None = None,
    expected_dev: int | None = None,
    expected_ino: int | None = None,
    retain_tombstone: bool = False,
) -> bool:
    """Release a mkdir lock path by atomic rename and cleanup.

    When *token* and/or *(expected_dev, expected_ino)* are provided, releases
    only if the lock at ``lock_path`` still matches that identity; otherwise
    returns ``False`` without touching any successor's lock.

    When *retain_tombstone* is ``True``, moves the lock into the deterministic
    ``.<name>.stale-<token>/dir`` quarantine wrapper and retains it for the
    quarantine retention window so delayed waiters under timed/custom reclaim
    cannot evict a successor. When ``False`` (default fail-closed mode), moves
    the lock to ``.<name>.released-<token>`` and synchronously removes it.

    Raises :class:`NotADirectoryError` if ``lock_path`` is a symlink or
    non-directory, and :class:`OSError` if the lock is unreadable or contains
    unexpected subdirectories or symlinks.
    """
    win_deadline = time.monotonic() + WIN_PERMISSION_RETRY_S
    while True:
        inspection = _inspect_lock_path(lock_path)
        if inspection.kind == "absent":
            return False
        if inspection.kind in {"symlink", "non_dir"}:
            msg = f"refusing to release lock path {lock_path}: {inspection.detail}"
            raise NotADirectoryError(msg)
        if inspection.kind == "unexpected":
            if (
                expected_dev is not None
                and expected_ino is not None
                and inspection.ino != 0
                and (inspection.dev, inspection.ino) != (expected_dev, expected_ino)
            ):
                return False
            msg = f"refusing to release lock path {lock_path}: {inspection.detail}"
            raise OSError(msg)

        if (
            expected_dev is not None
            and expected_ino is not None
            and (inspection.dev, inspection.ino) != (expected_dev, expected_ino)
        ):
            return False

        if token is not None:
            if inspection.owner is None or inspection.owner.get("token") != token:
                return False

        effective_token = (
            token
            if (token is not None and _SAFE_TOKEN_RE.fullmatch(token))
            else inspection.safe_owner_token
        )

        if retain_tombstone and effective_token is not None:
            quarantine_wrapper = _quarantine_path_for_token(lock_path, effective_token)
            try:
                return _release_into_retained_tombstone(
                    lock_path,
                    quarantine_wrapper,
                    expected_dev=expected_dev if expected_dev is not None else inspection.dev,
                    expected_ino=expected_ino if expected_ino is not None else inspection.ino,
                )
            except PermissionError as exc:
                if not is_transient_win_permission_error(exc):
                    raise
                remaining = win_deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(WIN_PERMISSION_RETRY_POLL_S, remaining))
                continue

        suffix = effective_token if effective_token is not None else secrets.token_hex(8)
        detached = lock_path.parent / f"{_released_prefix(lock_path)}{suffix}"
        try:
            os.rename(lock_path, detached)
        except FileNotFoundError, FileExistsError:
            return False
        except PermissionError as exc:
            if not is_transient_win_permission_error(exc):
                raise
            remaining = win_deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(WIN_PERMISSION_RETRY_POLL_S, remaining))
            continue
        except OSError as exc:
            if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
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
            considered stale and may be quarantined. Defaults to ``None``
            (fail-closed: provably dead local locks are reclaimed immediately;
            remote/unknown-scope locks are never evicted by age unless
            explicitly configured).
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
