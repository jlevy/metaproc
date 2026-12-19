"""Internal POSIX/Windows directory-quarantine and server-clock helpers.

Shared between :mod:`metaproc.io.mkdir_lock` and
:mod:`metaproc.runpool.host_admission` so both directory-backed lock/slot
protocols enforce identical single-reclaimer quarantine, symlink-refusing
``dir_fd`` cleanup, bounded Windows ``PermissionError`` retries, and
shared-filesystem server-clock probing.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import secrets
import stat
import sys
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)

QUARANTINED_SENTINEL = ".quarantined"
QUARANTINE_PAYLOAD_DIR = "dir"
WIN_PERMISSION_RETRY_S = 1.0
WIN_PERMISSION_RETRY_POLL_S = 0.01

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
    and os.scandir in os.supports_fd
)


def is_transient_win_permission_error(exc: OSError) -> bool:
    """Return True for transient Windows directory-handle PermissionErrors."""
    return sys.platform == "win32" and isinstance(exc, PermissionError)


def retry_on_win_permission[T](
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
        except PermissionError as exc:
            if not is_transient_win_permission_error(exc):
                raise
            remaining = effective_deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(poll_s, remaining))


def probe_fs_now(parent_dir: Path) -> float:
    """Return the filesystem server's current timestamp in *parent_dir*.

    Creates and unlinks a private one-shot probe file so age checks compare
    server-stamped mtimes against server-stamped mtimes (immune to cross-host
    NFS wall-clock skew). Falls back to ``time.time()`` only if *parent_dir*
    cannot be written.
    """
    probe = parent_dir / f".fs-clock-{secrets.token_hex(8)}"
    try:
        with probe.open("x", encoding="utf-8"):
            pass
        return os.lstat(probe).st_mtime
    except OSError:
        return time.time()
    finally:
        with contextlib.suppress(OSError):
            probe.unlink()


def touch_dir_fd_or_path(dir_fd: int | None, path: Path) -> None:
    """Refresh mtime on *dir_fd* or *path* without following symlinks."""
    if dir_fd is not None and os.utime in os.supports_fd:
        os.utime(dir_fd, None)
        return
    if os.utime in os.supports_follow_symlinks:
        os.utime(path, None, follow_symlinks=False)
        return
    if not path.is_symlink():
        os.utime(path, None)


def write_sentinel_in_dir_fd(dir_fd: int, name: str = QUARANTINED_SENTINEL) -> None:
    """Create a non-empty regular sentinel inside a pinned *dir_fd* without following symlinks."""
    try:
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW | O_CLOEXEC,
            0o644,
            dir_fd=dir_fd,
        )
    except FileExistsError:
        return
    try:
        os.write(fd, b"quarantined\n")
    finally:
        os.close(fd)


def quarantine_dir_atomically(
    target: Path,
    quarantine_wrapper: Path,
    *,
    expected_dev: int,
    expected_ino: int,
) -> bool:
    """Elect a single reclaimer via ``os.mkdir(quarantine_wrapper)`` and move *target* inside it.

    Protocol:
    1. ``os.mkdir(quarantine_wrapper)`` elects at most one contender for this
       deterministic tombstone name; all other contenders fail atomically with
       ``FileExistsError`` and never touch *target*.
    2. On POSIX (``PINNED_DIR_HANDLES``), pins *quarantine_wrapper* via
       ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW`` so sentinel creation, payload
       rename, and mtime refresh cannot be redirected through a symlink swap.
    3. Immediately creates ``quarantine_wrapper/.quarantined`` so the wrapper is
       non-empty even if *target* itself is empty (closing POSIX
       ``rename(dir, empty_dir)`` overwrites).
    4. Re-verifies ``os.lstat(target)`` still matches ``(expected_dev, expected_ino)``
       so a successor that already replaced *target* is never evicted.
    5. Moves *target* into ``quarantine_wrapper / "dir"`` via ``os.rename``.

    Returns ``True`` when *target* is now free (quarantined by us or already
    absent), or ``False`` when another contender won election or *target* was
    already replaced by a successor.
    """
    try:
        os.mkdir(quarantine_wrapper)
    except FileExistsError:
        return False
    except OSError as exc:
        log.debug("Could not create quarantine wrapper %s: %s", quarantine_wrapper, exc)
        return False

    if PINNED_DIR_HANDLES:
        try:
            q_fd = os.open(
                quarantine_wrapper,
                os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC,
            )
        except OSError as exc:
            log.debug("Could not pin quarantine wrapper %s: %s", quarantine_wrapper, exc)
            return False

        try:
            with contextlib.suppress(OSError):
                write_sentinel_in_dir_fd(q_fd)

            try:
                cur = os.lstat(target)
            except FileNotFoundError:
                return True
            except OSError:
                return False

            if not stat.S_ISDIR(cur.st_mode):
                return False
            if expected_ino != 0 and (cur.st_dev, cur.st_ino) != (expected_dev, expected_ino):
                return False

            try:
                retry_on_win_permission(
                    lambda: os.rename(target, QUARANTINE_PAYLOAD_DIR, dst_dir_fd=q_fd)
                )
            except FileNotFoundError:
                return True
            except FileExistsError:
                return False
            except OSError as exc:
                log.debug(
                    "Could not quarantine %s -> %s/%s: %s",
                    target,
                    quarantine_wrapper,
                    QUARANTINE_PAYLOAD_DIR,
                    exc,
                )
                return False

            with contextlib.suppress(OSError):
                touch_dir_fd_or_path(q_fd, quarantine_wrapper)
            return True
        finally:
            os.close(q_fd)

    # Platform fallback without dir_fd support (Windows).
    with contextlib.suppress(OSError):
        with (quarantine_wrapper / QUARANTINED_SENTINEL).open("x", encoding="utf-8") as fh:
            fh.write("quarantined\n")

    try:
        cur = os.lstat(target)
    except FileNotFoundError:
        return True
    except OSError:
        return False

    if not stat.S_ISDIR(cur.st_mode):
        return False
    if expected_ino != 0 and (cur.st_dev, cur.st_ino) != (expected_dev, expected_ino):
        return False

    dest = quarantine_wrapper / QUARANTINE_PAYLOAD_DIR
    try:
        retry_on_win_permission(lambda: os.rename(target, dest))
    except FileNotFoundError:
        return True
    except FileExistsError:
        return False
    except OSError as exc:
        log.debug("Could not quarantine %s -> %s: %s", target, dest, exc)
        return False

    with contextlib.suppress(OSError):
        touch_dir_fd_or_path(None, quarantine_wrapper)
    return True


def _remove_dir_fd_recursive(
    parent_fd: int | None,
    name_or_path: str | Path,
    *,
    allowed_subdirs: frozenset[str],
    depth: int,
    max_depth: int,
) -> None:
    open_flags = os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC
    try:
        if parent_fd is None:
            dir_fd = os.open(name_or_path, open_flags)
        else:
            dir_fd = os.open(str(name_or_path), open_flags, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    except NotADirectoryError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            msg = f"refusing to remove a lock path that is a symlink: {name_or_path}"
            raise NotADirectoryError(msg) from exc
        raise

    try:
        with os.scandir(dir_fd) as entries:
            for entry in entries:
                try:
                    child_st = os.stat(entry.name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(child_st.st_mode):
                    msg = f"refusing to remove symlink {entry.name!r} inside {name_or_path}"
                    raise OSError(msg)
                if stat.S_ISREG(child_st.st_mode):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(entry.name, dir_fd=dir_fd)
                    continue
                if (
                    stat.S_ISDIR(child_st.st_mode)
                    and entry.name in allowed_subdirs
                    and depth < max_depth
                ):
                    _remove_dir_fd_recursive(
                        dir_fd,
                        entry.name,
                        allowed_subdirs=allowed_subdirs,
                        depth=depth + 1,
                        max_depth=max_depth,
                    )
                    continue
                msg = f"refusing to remove unexpected entry {entry.name!r} inside {name_or_path}"
                raise OSError(msg)
    finally:
        os.close(dir_fd)

    if parent_fd is None:
        with contextlib.suppress(FileNotFoundError):
            os.rmdir(name_or_path)
    elif os.rmdir in os.supports_dir_fd:
        with contextlib.suppress(FileNotFoundError):
            os.rmdir(str(name_or_path), dir_fd=parent_fd)
    else:  # pragma: no cover -- non-POSIX fallback
        raise OSError("os.rmdir does not support dir_fd on this platform")


def _remove_dir_by_path_recursive(  # pragma: no cover -- Windows fallback
    target: Path,
    *,
    allowed_subdirs: frozenset[str],
    depth: int,
    max_depth: int,
) -> None:
    if target.is_symlink():
        msg = f"refusing to remove a lock path that is a symlink: {target}"
        raise NotADirectoryError(msg)
    if not target.exists():
        return
    if not target.is_dir():
        msg = f"refusing to remove a non-directory lock path: {target}"
        raise NotADirectoryError(msg)
    with os.scandir(target) as entries:
        for entry in entries:
            if entry.is_symlink():
                msg = f"refusing to remove symlink {entry.name!r} inside {target}"
                raise OSError(msg)
            if entry.is_file(follow_symlinks=False):
                with contextlib.suppress(FileNotFoundError):
                    Path(entry.path).unlink()
                continue
            if (
                entry.is_dir(follow_symlinks=False)
                and entry.name in allowed_subdirs
                and depth < max_depth
            ):
                _remove_dir_by_path_recursive(
                    Path(entry.path),
                    allowed_subdirs=allowed_subdirs,
                    depth=depth + 1,
                    max_depth=max_depth,
                )
                continue
            msg = f"refusing to remove unexpected entry {entry.name!r} inside {target}"
            raise OSError(msg)
    with contextlib.suppress(FileNotFoundError):
        target.rmdir()


def remove_dir_tree_safely(
    target: Path,
    *,
    allowed_subdirs: frozenset[str],
    max_depth: int = 3,
) -> None:
    """Safely remove a detached or quarantined directory without following symlinks.

    Only direct regular non-symlink files and named subdirectories in
    *allowed_subdirs* (up to *max_depth*) are removed; symlinks and unexpected
    subdirectories raise ``NotADirectoryError`` / ``OSError``.
    """
    if PINNED_DIR_HANDLES:
        _remove_dir_fd_recursive(
            None,
            target,
            allowed_subdirs=allowed_subdirs,
            depth=0,
            max_depth=max_depth,
        )
        return
    _remove_dir_by_path_recursive(
        target,
        allowed_subdirs=allowed_subdirs,
        depth=0,
        max_depth=max_depth,
    )


def prune_expired_sidecars(
    parent_dir: Path,
    *,
    match_name: Callable[[str], bool],
    fs_now: float,
    retention_s: float,
    allowed_subdirs: frozenset[str],
    exclude_names: frozenset[str] = frozenset(),
) -> None:
    """Best-effort prune expired non-symlink sidecar directories in *parent_dir*."""
    try:
        with os.scandir(parent_dir) as entries:
            for entry in entries:
                if entry.name in exclude_names or not match_name(entry.name):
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
                        remove_dir_tree_safely(
                            Path(entry.path),
                            allowed_subdirs=allowed_subdirs,
                        )
    except OSError:
        log.debug("Could not scan %s for expired lock sidecars", parent_dir, exc_info=True)
