"""Internal POSIX/Windows flat-directory helpers for single-file slot directories."""

from __future__ import annotations

import contextlib
import errno
import functools
import logging
import os
import secrets
import stat
import sys
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path

log = logging.getLogger(__name__)

WIN_PERMISSION_RETRY_S = 1.0
WIN_PERMISSION_RETRY_POLL_S = 0.01
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400

_RELEASE_LOCKS_GUARD = threading.Lock()
_RELEASE_LOCKS: dict[str, tuple[threading.Lock, int]] = {}

O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)

# CPython registers `os.rename` (not `os.replace`) in `os.supports_dir_fd`.
PINNED_DIR_HANDLES = bool(
    O_DIRECTORY
    and O_NOFOLLOW
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.rename in os.supports_dir_fd
)


def is_symlink_or_reparse_point(st: os.stat_result) -> bool:
    """Return True if *st* describes a symlink or a Windows NTFS reparse point/junction."""
    return (
        stat.S_ISLNK(st.st_mode)
        or bool(getattr(st, "st_reparse_tag", 0))
        or bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)
    )


def open_dir_nofollow(path: Path) -> int:
    """Open *path* as a directory descriptor without following symlinks."""
    return os.open(path, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)


def dir_handle_matches_live_path(path: Path, dir_fd: int, fst: os.stat_result) -> bool:
    """Return True only if *dir_fd* is still linked and *path* still names its inode."""
    try:
        if os.fstat(dir_fd).st_nlink == 0:
            return False
        live = os.lstat(path)
    except OSError:
        return False
    return (
        not is_symlink_or_reparse_point(live)
        and stat.S_ISDIR(live.st_mode)
        and (live.st_dev, live.st_ino) == (fst.st_dev, fst.st_ino)
    )


def retry_windows_permission_error[T](
    op: Callable[[], T],
    *,
    deadline: float | None = None,
    retry_window_s: float = WIN_PERMISSION_RETRY_S,
    poll_s: float = WIN_PERMISSION_RETRY_POLL_S,
) -> T:
    """Execute *op*, retrying boundedly on transient Windows ``PermissionError``."""
    effective_deadline = time.monotonic() + retry_window_s if deadline is None else deadline
    while True:
        try:
            return op()
        except PermissionError:
            if sys.platform != "win32" or (remaining := effective_deadline - time.monotonic()) <= 0:
                raise
            time.sleep(min(poll_s, remaining))


def probe_fs_now(parent: Path) -> float:
    """Return the filesystem server's current mtime in *parent* (immune to host clock skew)."""
    probe = parent / f".fs-clock-{secrets.token_hex(8)}"
    try:
        with probe.open("x", encoding="utf-8"):
            pass
        return os.lstat(probe).st_mtime
    except OSError:
        return time.time()
    finally:
        with contextlib.suppress(OSError):
            probe.unlink()


@contextlib.contextmanager
def serialize_in_process_release(path: Path) -> Generator[None]:
    """Serialize concurrent in-process release calls targeting the same lock/slot path."""
    key = os.path.normcase(os.path.join(os.path.realpath(path.parent), path.name))
    with _RELEASE_LOCKS_GUARD:
        entry = _RELEASE_LOCKS.get(key)
        if entry is None:
            guard = threading.Lock()
            _RELEASE_LOCKS[key] = (guard, 1)
        else:
            guard, count = entry
            _RELEASE_LOCKS[key] = (guard, count + 1)
    try:
        with guard:
            yield
    finally:
        with _RELEASE_LOCKS_GUARD:
            cur_guard, count = _RELEASE_LOCKS[key]
            if count <= 1:
                del _RELEASE_LOCKS[key]
            else:
                _RELEASE_LOCKS[key] = (cur_guard, count - 1)


def remove_flat_lock_dir(
    detached: Path,
    filename: str,
    *,
    extra_file_prefixes: tuple[str, ...] = (),
) -> None:
    """Remove a flat lock/slot directory without following symlinks or recursing.

    Unlinks only verified regular (non-symlink) files matching *filename* or
    *extra_file_prefixes*. Any unexpected file or subdirectory is left intact
    so ``os.rmdir`` fails closed with ``ENOTEMPTY``.
    """
    if PINNED_DIR_HANDLES:
        try:
            dir_fd = open_dir_nofollow(detached)
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise NotADirectoryError(f"refusing to remove symlink: {detached}") from exc
            raise
        try:
            if extra_file_prefixes and os.listdir in os.supports_fd:
                names = [
                    name
                    for name in os.listdir(dir_fd)
                    if name == filename or name.startswith(extra_file_prefixes)
                ]
            else:
                names = [filename]
            for name in names:
                with contextlib.suppress(FileNotFoundError):
                    if not stat.S_ISREG(
                        os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
                    ):
                        raise OSError(f"refusing to remove non-regular {name!r} in {detached}")
                    retry_windows_permission_error(
                        functools.partial(os.unlink, name, dir_fd=dir_fd)
                    )
        finally:
            os.close(dir_fd)
    else:  # pragma: no cover -- Windows fallback
        try:
            st = os.lstat(detached)
        except FileNotFoundError:
            return
        if is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(f"refusing to remove non-directory: {detached}")
        if extra_file_prefixes:
            with os.scandir(detached) as entries:
                names = [
                    entry.name
                    for entry in entries
                    if entry.name == filename or entry.name.startswith(extra_file_prefixes)
                ]
        else:
            names = [filename]
        for name in names:
            file_path = detached / name
            with contextlib.suppress(FileNotFoundError):
                fst = os.lstat(file_path)
                if is_symlink_or_reparse_point(fst) or not stat.S_ISREG(fst.st_mode):
                    raise OSError(f"refusing to remove non-regular {name!r} in {detached}")
                retry_windows_permission_error(functools.partial(os.unlink, file_path))
    with contextlib.suppress(FileNotFoundError):
        retry_windows_permission_error(functools.partial(os.rmdir, detached))


def prune_expired_flat_dirs(
    parent: Path,
    prefixes: tuple[str, ...],
    filename: str,
    retention_s: float,
    *,
    now_s: float | None = None,
    exclude_names: frozenset[str] = frozenset(),
    extra_file_prefixes: tuple[str, ...] = (),
    match_name: Callable[[str], bool] | None = None,
) -> None:
    """Best-effort prune expired non-symlink flat sidecar directories in *parent*.

    When *now_s* is ``None``, :func:`probe_fs_now` is called lazily only if at
    least one candidate sidecar directory is found.
    """
    resolved_now = now_s
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if (
                    entry.name in exclude_names
                    or not entry.name.startswith(prefixes)
                    or (match_name is not None and not match_name(entry.name))
                    or entry.is_symlink()
                    or not entry.is_dir(follow_symlinks=False)
                ):
                    continue
                with contextlib.suppress(OSError):
                    entry_st = entry.stat(follow_symlinks=False)
                    if is_symlink_or_reparse_point(entry_st) or not stat.S_ISDIR(entry_st.st_mode):
                        continue
                    if resolved_now is None:
                        resolved_now = probe_fs_now(parent)
                    if (resolved_now - entry_st.st_mtime) > retention_s:
                        remove_flat_lock_dir(
                            Path(entry.path),
                            filename,
                            extra_file_prefixes=extra_file_prefixes,
                        )
    except OSError:
        log.debug("Could not scan %s for expired lock sidecars", parent, exc_info=True)
