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
from typing import Literal

log = logging.getLogger(__name__)

WIN_PERMISSION_RETRY_S = 1.0
WIN_PERMISSION_RETRY_POLL_S = 0.01
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400

_RELEASE_LOCKS_GUARD = threading.Lock()
_RELEASE_LOCKS: dict[str, tuple[threading.Lock, int]] = {}

O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

# CPython registers `os.rename` (not `os.replace`) in `os.supports_dir_fd`.
PINNED_DIR_HANDLES = bool(
    O_DIRECTORY
    and O_NOFOLLOW
    and os.listdir in os.supports_fd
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


def open_parent_dir(path: Path) -> int:
    """Open parent directory *path* as a directory descriptor (parent may traverse symlinks)."""
    return os.open(path, os.O_RDONLY | O_DIRECTORY | O_CLOEXEC)


def dir_handle_matches_live_path(
    path: Path, dir_fd: int, fst: os.stat_result, *, raise_on_error: bool = False
) -> bool:
    """Return True only if *dir_fd* is still linked and *path* still names its inode.

    When *raise_on_error* is ``True``, I/O failures (e.g., ``EIO``, ``EACCES``,
    ``ESTALE``) propagate instead of being reported as ``False``; only confirmed
    detachment (``st_nlink == 0``), absence (``FileNotFoundError``), or inode/type
    mismatch returns ``False``.
    """
    try:
        if os.fstat(dir_fd).st_nlink == 0:
            return False
        live = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        if raise_on_error:
            raise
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


def write_bytes_create_only(
    path: Path | str,
    encoded: bytes,
    *,
    dir_fd: int | None = None,
) -> None:
    """Create a new regular file via ``O_CREAT | O_EXCL | O_NOFOLLOW`` with single-close ``fd``."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW | O_CLOEXEC
    fd = -1
    try:
        fd = (
            os.open(path, flags, 0o644)
            if dir_fd is None
            else os.open(str(path), flags, 0o644, dir_fd=dir_fd)
        )
        view = memoryview(encoded)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write while creating lock metadata file")
            written += n
        fd_to_close = fd
        fd = -1
        os.close(fd_to_close)
    except BaseException:
        if fd >= 0:
            fd_to_close = fd
            fd = -1
            with contextlib.suppress(OSError):
                os.close(fd_to_close)
        raise


def atomic_publish_regular_file(
    tmp_path: Path,
    target_path: Path,
    encoded: bytes,
    *,
    deadline: float | None = None,
) -> None:
    """Stage *encoded* into *tmp_path* via ``O_EXCL`` and atomically rename to *target_path*."""
    try:
        write_bytes_create_only(tmp_path, encoded)
        retry_windows_permission_error(
            functools.partial(os.rename, tmp_path, target_path), deadline=deadline
        )
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def read_regular_file_nofollow(
    name: Path | str,
    *,
    max_bytes: int,
    dir_fd: int | None = None,
) -> tuple[Literal["ok", "missing", "error"], bytes | None, str]:
    """Read a non-symlink regular file without blocking on FIFOs or exceeding *max_bytes*."""
    if dir_fd is not None or PINNED_DIR_HANDLES:
        try:
            flags = os.O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK
            fd = (
                os.open(name, flags) if dir_fd is None else os.open(str(name), flags, dir_fd=dir_fd)
            )
        except FileNotFoundError:
            return "missing", None, f"missing file {name}"
        except OSError as exc:
            return "error", None, f"cannot open {name}: {exc}"
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
                return "error", None, f"invalid regular file {name}"
            raw = bytearray()
            while len(raw) <= max_bytes and (chunk := os.read(fd, 65_536)):
                raw.extend(chunk)
            if len(raw) > max_bytes:
                return "error", None, f"{name} exceeds max size"
        except OSError as exc:
            return "error", None, f"cannot read {name}: {exc}"
        finally:
            os.close(fd)
        return "ok", bytes(raw), ""

    file_path = Path(name)  # pragma: no cover -- Windows fallback
    try:
        st = os.lstat(file_path)
    except FileNotFoundError:
        return "missing", None, f"missing file {file_path}"
    except OSError as exc:
        return "error", None, f"cannot stat {file_path}: {exc}"
    if is_symlink_or_reparse_point(st) or not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
        return "error", None, f"invalid regular file {file_path}"
    try:
        with file_path.open("rb") as f:
            fst = os.fstat(f.fileno())
            if not stat.S_ISREG(fst.st_mode):
                return "error", None, f"invalid regular file {file_path}"
            raw_bytes = f.read(max_bytes + 1)
    except FileNotFoundError:
        return "missing", None, f"missing file {file_path}"
    except OSError as exc:
        return "error", None, f"cannot read {file_path}: {exc}"
    if len(raw_bytes) > max_bytes:
        return "error", None, f"{file_path} exceeds max size"
    return "ok", raw_bytes, ""


def remove_flat_lock_dir(
    detached: Path,
    filename: str,
    *,
    extra_file_prefixes: tuple[str, ...] = (),
    is_allowed_extra_file: Callable[[str], bool] | None = None,
) -> None:
    """Remove a flat lock/slot directory without following symlinks or recursing.

    Lists all entries first and refuses to unlink ANY file if any unexpected
    entry or non-regular file is present, leaving the directory completely intact.
    """

    def _is_allowed_entry(name: str) -> bool:
        if name == filename:
            return True
        if is_allowed_extra_file is not None:
            return is_allowed_extra_file(name)
        return bool(extra_file_prefixes and name.startswith(extra_file_prefixes))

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
            entries = os.listdir(dir_fd)
            for name in entries:
                if not _is_allowed_entry(name):
                    raise OSError(
                        errno.ENOTEMPTY,
                        f"refusing to remove directory with unexpected entry {name!r}: {detached}",
                    )
            for name in entries:
                try:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    raise OSError(f"refusing to remove non-regular {name!r} in {detached}")
            for name in entries:
                with contextlib.suppress(FileNotFoundError):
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
        with os.scandir(detached) as it:
            entries = [entry.name for entry in it]
        for name in entries:
            if not _is_allowed_entry(name):
                raise OSError(
                    errno.ENOTEMPTY,
                    f"refusing to remove directory with unexpected entry {name!r}: {detached}",
                )
        for name in entries:
            file_path = detached / name
            try:
                fst = os.lstat(file_path)
            except FileNotFoundError:
                continue
            if is_symlink_or_reparse_point(fst) or not stat.S_ISREG(fst.st_mode):
                raise OSError(f"refusing to remove non-regular {name!r} in {detached}")
        for name in entries:
            file_path = detached / name
            with contextlib.suppress(FileNotFoundError):
                retry_windows_permission_error(functools.partial(os.unlink, file_path))
    with contextlib.suppress(FileNotFoundError):
        retry_windows_permission_error(functools.partial(os.rmdir, detached))
