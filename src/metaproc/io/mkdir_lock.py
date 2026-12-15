"""Cross-process, NFS-safe advisory mutex using atomic 1-syscall directory rename.

Stages a populated flat directory ``.<name>.stage-<token>/owner.json`` and
publishes it to ``lock_path`` with one ``os.rename`` syscall. Unlike kernel
advisory locks (``flock(2)``, ``fcntl.flock``, ``fcntl.lockf``), directory
rename works consistently across NFSv3, NFSv4, SMB, and local filesystems and
leaves inspectable owner metadata after a crash.

Exclusive-ownership precondition:
    POSIX ``rename(non_empty_dir, empty_dir)`` replaces an existing **empty**
    destination directory, whereas renaming onto a **non-empty** directory
    fails atomically with ``ENOTEMPTY`` / ``EEXIST``. This module exclusively
    owns ``lock_path`` and its single file ``<lock>/owner.json``: callers must
    never create a bare empty directory at ``lock_path``, delete ``owner.json``,
    or place extra files or subdirectories inside ``lock_path``.

Fail-closed reclaim policy:
    This module is a mutex, not a timed lease; timed takeovers belong in a
    separate fenced-lease abstraction that detects displacement before writing.
    With ``reclaim_dead=True`` (default), only holders strictly proven dead on
    the local ``(host, boot_id, pidns, pid, create_time)`` scope are
    quarantined in one syscall via ``os.rename(lock_path, .<name>.stale-<token>)``.
    Live local holders, remote holders, and records with missing or mismatched
    scope are never evicted by age. Pass ``reclaim_dead=False`` to disable
    automatic reclaim completely.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import functools
import json
import logging
import math
import os
import platform
import re
import secrets
import stat
import struct
import sys
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

__all__ = [
    # Primary API
    "DEFAULT_POLL_INTERVAL_S",
    "DEFAULT_TIMEOUT_S",
    "OWNER_FILE_NAME",
    "QUARANTINE_RETENTION_S",
    "DirLock",
    "LockTimeoutError",
    "acquire_dir_lock",
    "dir_lock",
    "release_dir_lock",
    # Compatibility aliases
    "MkdirLockLease",
    "MkdirLockTimeoutError",
    "acquire_mkdir_lock",
    "mkdir_lock",
    "release_mkdir_lock",
]

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 30.0
DEFAULT_POLL_INTERVAL_S = 0.05
QUARANTINE_RETENTION_S = 300.0
OWNER_FILE_NAME = "owner.json"

_STAGE_REFRESH_INTERVAL_S = QUARANTINE_RETENTION_S / 4.0
_CONTENTION_PRUNE_INTERVAL_S = 1.0
_WIN_RETRY_S = 1.0
_WIN_RETRY_POLL_S = 0.01
_MAX_OWNER_BYTES = 65_536
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CREATE_TIME_TOLERANCE_S = 1.0
_BOOT_FALLBACK_TOLERANCE_S = 5
_BOOT_PREFIX = "boot:"
_MAX_POSIX_PID = 0x7FFF_FFFF
_MAX_WIN_PID = 0xFFFF_FFFF
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400

_RELEASE_LOCKS_GUARD = threading.Lock()
_RELEASE_LOCKS: dict[str, tuple[threading.Lock, int]] = {}

_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_PINNED_DIR_HANDLES = bool(
    _O_DIRECTORY
    and _O_NOFOLLOW
    and os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.rename in os.supports_dir_fd
)


class LockTimeoutError(RuntimeError):
    """Raised when a directory lock cannot be acquired within the timeout."""


@dataclass(frozen=True)
class DirLock:
    """Token- and inode-bound handle for split acquire/release lock flows."""

    lock_path: Path
    token: str | None = None
    dev: int | None = None
    ino: int | None = None

    def release(self) -> bool:
        """Release this lock if ``lock_path`` is still owned by this holder."""
        return release_dir_lock(
            self.lock_path, token=self.token, expected_dev=self.dev, expected_ino=self.ino
        )


@dataclass(frozen=True)
class _LockInspection:
    kind: Literal["absent", "valid", "unexpected"]
    dev: int = 0
    ino: int = 0
    mtime: float = 0.0
    owner: dict[str, object] | None = None
    detail: str = ""
    not_a_dir: bool = False

    @property
    def safe_token(self) -> str | None:
        raw = self.owner.get("token") if self.owner is not None else None
        return raw if isinstance(raw, str) and _SAFE_TOKEN_RE.fullmatch(raw) else None


# --- Pure-stdlib scoped process identity & liveness ---


@functools.lru_cache(maxsize=1)
def _macos_libc() -> ctypes.CDLL | None:
    if sys.platform != "darwin":
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        c_size_p = ctypes.POINTER(ctypes.c_size_t)
        libc.sysctlbyname.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            c_size_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        libc.sysctlbyname.restype = ctypes.c_int
        libc.proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        libc.proc_pidinfo.restype = ctypes.c_int
        return libc
    except OSError, AttributeError:
        return None


@functools.lru_cache(maxsize=1)
def _win_kernel32() -> Any | None:
    if sys.platform != "win32":
        return None
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return None
    try:
        k32 = win_dll("kernel32", use_last_error=True)
        c_uint32_p = ctypes.POINTER(ctypes.c_uint32)
        c_uint64_p = ctypes.POINTER(ctypes.c_uint64)
        k32.GetTickCount64.argtypes = []
        k32.GetTickCount64.restype = ctypes.c_uint64
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, c_uint32_p]
        k32.GetExitCodeProcess.restype = ctypes.c_int
        k32.GetProcessTimes.argtypes = [
            ctypes.c_void_p,
            c_uint64_p,
            c_uint64_p,
            c_uint64_p,
            c_uint64_p,
        ]
        k32.GetProcessTimes.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        return k32
    except OSError, AttributeError:
        return None


@functools.lru_cache(maxsize=1)
def _local_boot_id() -> str | None:
    if sys.platform.startswith("linux"):
        with contextlib.suppress(OSError):
            return (
                Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip() or None
            )
        return None
    if sys.platform == "darwin":
        libc = _macos_libc()
        if libc is None:
            return None
        sz = ctypes.c_size_t(0)
        if (
            libc.sysctlbyname(b"kern.bootsessionuuid", None, ctypes.byref(sz), None, 0) == 0
            and sz.value > 0
        ):
            buf = ctypes.create_string_buffer(sz.value)
            if libc.sysctlbyname(b"kern.bootsessionuuid", buf, ctypes.byref(sz), None, 0) == 0:
                if val := buf.value.decode("utf-8", errors="replace").strip():
                    return val
        tv, tv_sz = ctypes.create_string_buffer(16), ctypes.c_size_t(16)
        if libc.sysctlbyname(b"kern.boottime", tv, ctypes.byref(tv_sz), None, 0) == 0:
            return f"{_BOOT_PREFIX}{struct.unpack_from('@q', tv, 0)[0]}"
        return None
    if sys.platform == "win32":
        k32 = _win_kernel32()
        if k32 is not None:
            with contextlib.suppress(OSError, AttributeError):
                return f"{_BOOT_PREFIX}{int(time.time() - float(k32.GetTickCount64()) / 1000.0)}"
    return None


def _boot_ids_match(recorded: str | None, current: str | None) -> bool:
    if recorded is None or current is None:
        return False
    if recorded == current:
        return True
    if recorded.startswith(_BOOT_PREFIX) and current.startswith(_BOOT_PREFIX):
        with contextlib.suppress(ValueError):
            delta = abs(int(recorded[len(_BOOT_PREFIX) :]) - int(current[len(_BOOT_PREFIX) :]))
            return delta <= _BOOT_FALLBACK_TOLERANCE_S
    return False


def _local_pidns() -> str | None:
    if sys.platform.startswith("linux"):
        with contextlib.suppress(OSError):
            return os.readlink("/proc/self/ns/pid") or None
    return None


def _linux_boot_time_s() -> int | None:
    with contextlib.suppress(OSError, ValueError, IndexError):
        for line in Path("/proc/stat").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("btime "):
                return int(line.split()[1])
    return None


def _parse_linux_proc_stat(
    raw: str, *, clk_tck: int, boot_time_s: int | None
) -> tuple[bool, float | None, int | None] | None:
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    fields = raw[rparen + 2 :].split()
    if len(fields) < 20:
        return None
    if fields[0] in {"Z", "X", "x"}:
        return False, None, None
    try:
        ticks = int(fields[19])
    except ValueError:
        return True, None, None
    ct = (boot_time_s + ticks / clk_tck) if (boot_time_s is not None and clk_tck > 0) else None
    return True, ct, ticks


def _platform_pid_info(pid: int) -> tuple[bool, float | None, int | None] | None:
    """Query platform process state -> ``(alive, create_time_s, start_ticks)``, or ``None``."""
    if sys.platform.startswith("linux"):
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError, ProcessLookupError:
            # Fall through to os.kill(pid, 0) so /proc hidepid=2 / ProtectProc=invisible
            # never misclassifies another user's live process as dead.
            return None
        except OSError:
            return None
        try:
            clk = int(os.sysconf("SC_CLK_TCK"))
        except ValueError, OSError, AttributeError:
            clk = 0
        return _parse_linux_proc_stat(raw, clk_tck=clk, boot_time_s=_linux_boot_time_s())

    if sys.platform == "darwin":
        # struct proc_bsdinfo (PROC_PIDTBSDINFO=3, 136 bytes on arm64/x86_64):
        # pbi_status @ 4 (uint32, SZOMB=5), pbi_start_tvsec/usec @ 120 (uint64, uint64).
        libc = _macos_libc()
        if libc is None:
            return None
        buf = ctypes.create_string_buffer(136)
        ctypes.set_errno(0)
        if int(libc.proc_pidinfo(pid, 3, 0, buf, 136)) >= 136:
            if struct.unpack_from("@I", buf, 4)[0] == 5:
                return False, None, None
            sec, usec = struct.unpack_from("@QQ", buf, 120)
            return True, float(sec) + float(usec) / 1_000_000.0, None
        err = ctypes.get_errno()
        return (
            (False, None, None)
            if err == errno.ESRCH
            else ((True, None, None) if err == errno.EPERM else None)
        )

    if sys.platform == "win32":
        k32 = _win_kernel32()
        set_last_error = getattr(ctypes, "set_last_error", None)
        get_last_error = getattr(ctypes, "get_last_error", None)
        if k32 is None or set_last_error is None or get_last_error is None:
            return None
        set_last_error(0)
        handle = k32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            err = int(get_last_error())
            return (True, None, None) if err == 5 else ((False, None, None) if err == 87 else None)
        try:
            code = ctypes.c_uint32(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True, None, None
            if code.value != 259:  # STILL_ACTIVE
                return False, None, None
            c_ft, e_ft, k_ft, u_ft = (ctypes.c_uint64(0) for _ in range(4))
            if k32.GetProcessTimes(
                handle,
                ctypes.byref(c_ft),
                ctypes.byref(e_ft),
                ctypes.byref(k_ft),
                ctypes.byref(u_ft),
            ):
                return True, c_ft.value / 10_000_000.0 - 11644473600.0, None
            return True, None, None
        finally:
            k32.CloseHandle(handle)

    return None


def _process_identity_times(pid: int) -> tuple[float | None, int | None]:
    info = _platform_pid_info(pid)
    return (info[1], info[2]) if (info is not None and info[0]) else (None, None)


def _process_create_time(pid: int) -> float | None:
    return _process_identity_times(pid)[0]


def _probe_local_pid(
    pid: object,
    *,
    expected_create_time: float | None = None,
    expected_start_ticks: int | None = None,
) -> bool | None:
    if isinstance(pid, bool) or not isinstance(pid, int):
        return None
    max_pid = _MAX_WIN_PID if sys.platform == "win32" else _MAX_POSIX_PID
    if pid <= 0 or pid > max_pid:
        return None
    info = _platform_pid_info(pid)
    if info is None:
        if sys.platform.startswith("linux") or sys.platform == "darwin":
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                return True
            except OSError:
                return None
            return True
        return None
    alive, actual_ct, actual_ticks = info
    if not alive:
        return False
    if expected_start_ticks is not None and actual_ticks is not None:
        return actual_ticks == expected_start_ticks
    if (
        expected_create_time is not None
        and actual_ct is not None
        and abs(actual_ct - expected_create_time) > _CREATE_TIME_TOLERANCE_S
    ):
        return False
    return True


def _probe_owner_liveness(owner: dict[str, object]) -> bool | None:
    raw_host = owner.get("host")
    if not isinstance(raw_host, str) or not raw_host or raw_host != platform.node():
        return None
    cur_boot, raw_boot = _local_boot_id(), owner.get("boot_id")
    rec_boot = raw_boot if isinstance(raw_boot, str) and raw_boot else None
    if cur_boot is None or not _boot_ids_match(rec_boot, cur_boot):
        return None
    cur_pidns, raw_pidns = _local_pidns(), owner.get("pidns")
    rec_pidns = raw_pidns if isinstance(raw_pidns, str) and raw_pidns else None
    if rec_pidns is not None:
        if cur_pidns is None or rec_pidns != cur_pidns:
            return None
    elif cur_pidns is not None:
        return None
    raw_pid = owner.get("pid")
    if isinstance(raw_pid, bool) or not isinstance(raw_pid, int):
        return None
    raw_ticks = owner.get("start_ticks")
    ticks = (
        raw_ticks
        if isinstance(raw_ticks, int) and not isinstance(raw_ticks, bool) and raw_ticks >= 0
        else None
    )
    raw_ct = owner.get("create_time")
    ct: float | None = None
    if isinstance(raw_ct, int | float | str) and not isinstance(raw_ct, bool):
        with contextlib.suppress(ValueError, OverflowError):
            parsed = float(raw_ct)
            ct = parsed if math.isfinite(parsed) else None
    return _probe_local_pid(raw_pid, expected_create_time=ct, expected_start_ticks=ticks)


# --- Flat single-file directory helpers ---


def _is_symlink_or_reparse_point(st: os.stat_result) -> bool:
    return (
        stat.S_ISLNK(st.st_mode)
        or bool(getattr(st, "st_reparse_tag", 0))
        or bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)
    )


def _open_dir_nofollow(path: Path) -> int:
    return os.open(path, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)


def _dir_handle_matches_live_path(path: Path, dir_fd: int, fst: os.stat_result) -> bool:
    try:
        if os.fstat(dir_fd).st_nlink == 0:
            return False
        live = os.lstat(path)
    except OSError:
        return False
    return (
        not _is_symlink_or_reparse_point(live)
        and stat.S_ISDIR(live.st_mode)
        and (live.st_dev, live.st_ino) == (fst.st_dev, fst.st_ino)
    )


def _retry_win_permission[T](op: Callable[[], T], *, deadline: float | None = None) -> T:
    effective_deadline = time.monotonic() + _WIN_RETRY_S if deadline is None else deadline
    while True:
        try:
            return op()
        except PermissionError:
            if sys.platform != "win32" or (remaining := effective_deadline - time.monotonic()) <= 0:
                raise
            time.sleep(min(_WIN_RETRY_POLL_S, remaining))


def _probe_fs_now(parent: Path) -> float:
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
def _serialize_in_process_release(lock_path: Path) -> Generator[None]:
    key = os.path.normcase(os.path.join(os.path.realpath(lock_path.parent), lock_path.name))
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


def _touch_dir_nofollow(path: Path) -> bool:
    try:
        if _PINNED_DIR_HANDLES and os.utime in os.supports_fd:
            fd = _open_dir_nofollow(path)
            try:
                os.utime(fd, None)
            finally:
                os.close(fd)
            return True
        st = os.lstat(path)
        if _is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
            return False
        if os.utime in os.supports_follow_symlinks:
            os.utime(path, None, follow_symlinks=False)
        else:
            os.utime(path, None)
        return True
    except FileNotFoundError, NotADirectoryError:
        return False
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return False
        try:
            st = os.lstat(path)
        except OSError:
            return False
        return stat.S_ISDIR(st.st_mode) and not _is_symlink_or_reparse_point(st)


def _remove_flat_dir(detached: Path) -> None:
    if _PINNED_DIR_HANDLES:
        try:
            dir_fd = _open_dir_nofollow(detached)
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise NotADirectoryError(f"refusing to remove symlink: {detached}") from exc
            raise
        try:
            with contextlib.suppress(FileNotFoundError):
                if not stat.S_ISREG(
                    os.stat(OWNER_FILE_NAME, dir_fd=dir_fd, follow_symlinks=False).st_mode
                ):
                    raise OSError(
                        f"refusing to remove non-regular {OWNER_FILE_NAME!r} in {detached}"
                    )
                _retry_win_permission(functools.partial(os.unlink, OWNER_FILE_NAME, dir_fd=dir_fd))
        finally:
            os.close(dir_fd)
    else:  # pragma: no cover -- Windows fallback
        try:
            st = os.lstat(detached)
        except FileNotFoundError:
            return
        if _is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(f"refusing to remove non-directory: {detached}")
        file_path = detached / OWNER_FILE_NAME
        with contextlib.suppress(FileNotFoundError):
            fst = os.lstat(file_path)
            if _is_symlink_or_reparse_point(fst) or not stat.S_ISREG(fst.st_mode):
                raise OSError(f"refusing to remove non-regular {OWNER_FILE_NAME!r} in {detached}")
            _retry_win_permission(functools.partial(os.unlink, file_path))
    with contextlib.suppress(FileNotFoundError):
        _retry_win_permission(functools.partial(os.rmdir, detached))


def _prune_expired_sidecars(
    lock_path: Path,
    retention_s: float,
    *,
    now_s: float | None = None,
    exclude_names: frozenset[str] = frozenset(),
) -> None:
    base = f".{lock_path.name}."
    prefixes = (f"{base}stale-", f"{base}rel-", f"{base}stage-")
    resolved_now = now_s
    try:
        with os.scandir(lock_path.parent) as entries:
            for entry in entries:
                if (
                    entry.name in exclude_names
                    or not entry.name.startswith(prefixes)
                    or entry.is_symlink()
                    or not entry.is_dir(follow_symlinks=False)
                ):
                    continue
                with contextlib.suppress(OSError):
                    entry_st = entry.stat(follow_symlinks=False)
                    if _is_symlink_or_reparse_point(entry_st) or not stat.S_ISDIR(entry_st.st_mode):
                        continue
                    if resolved_now is None:
                        resolved_now = _probe_fs_now(lock_path.parent)
                    if (resolved_now - entry_st.st_mtime) > retention_s:
                        _remove_flat_dir(Path(entry.path))
    except OSError:
        log.debug("Could not scan %s for expired lock sidecars", lock_path.parent, exc_info=True)


# --- 1-syscall directory lock protocol ---


def _prepare_stage_dir(lock_path: Path, token: str) -> tuple[Path, os.stat_result]:
    stage_dir = lock_path.parent / f".{lock_path.name}.stage-{token}"
    pid = os.getpid()
    create_time, start_ticks = _process_identity_times(pid)
    encoded = json.dumps(
        {
            "version": 2,
            "token": token,
            "host": platform.node(),
            "boot_id": _local_boot_id(),
            "pidns": _local_pidns(),
            "pid": pid,
            "create_time": create_time,
            "start_ticks": start_ticks,
            "acquired_at": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        sort_keys=True,
    ).encode("utf-8")
    os.mkdir(stage_dir)
    fd = -1
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC
        fd = os.open(stage_dir / OWNER_FILE_NAME, flags, 0o644)
        written = 0
        while written < len(encoded):
            n = os.write(fd, encoded[written:])
            if n <= 0:
                raise OSError("short write while staging lock owner record")
            written += n
        fd_to_close = fd
        fd = -1
        os.close(fd_to_close)
        return stage_dir, os.lstat(stage_dir)
    except BaseException:
        if fd >= 0:
            fd_to_close = fd
            fd = -1
            with contextlib.suppress(OSError):
                os.close(fd_to_close)
        with contextlib.suppress(OSError):
            _remove_flat_dir(stage_dir)
        raise


def _parse_owner_record(raw: bytes) -> dict[str, object] | None:
    try:
        decoded = cast(object, json.loads(raw.decode("utf-8")))
    except UnicodeDecodeError, ValueError:
        return None
    if not isinstance(decoded, dict):
        return None
    owner = {str(k): v for k, v in cast("dict[object, object]", decoded).items()}
    tok = owner.get("token")
    return owner if isinstance(tok, str) and _SAFE_TOKEN_RE.fullmatch(tok) else None


def _read_owner_file_fd(
    dir_fd: int,
) -> tuple[Literal["ok", "missing", "error"], dict[str, object] | None, str]:
    try:
        rec_fd = os.open(OWNER_FILE_NAME, os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        return "missing", None, f"lock directory is missing {OWNER_FILE_NAME}"
    except OSError as exc:
        if exc.errno == errno.ESTALE:
            return "missing", None, f"stale file handle for {OWNER_FILE_NAME}"
        return "error", None, f"cannot open {OWNER_FILE_NAME}: {exc}"
    try:
        st = os.fstat(rec_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_OWNER_BYTES:
            return "error", None, f"invalid {OWNER_FILE_NAME}"
        raw = bytearray()
        while len(raw) <= _MAX_OWNER_BYTES and (chunk := os.read(rec_fd, 65_536)):
            raw.extend(chunk)
        if len(raw) > _MAX_OWNER_BYTES:
            return "error", None, f"{OWNER_FILE_NAME} exceeds max size"
    except OSError as exc:
        tag: Literal["missing", "error"] = "missing" if exc.errno == errno.ESTALE else "error"
        return tag, None, f"cannot read {OWNER_FILE_NAME}: {exc}"
    finally:
        os.close(rec_fd)
    owner = _parse_owner_record(bytes(raw))
    return ("ok", owner, "") if owner is not None else ("error", None, f"invalid {OWNER_FILE_NAME}")


def _win_path_still_matches(lock_path: Path, st: os.stat_result) -> bool:
    try:
        live = os.lstat(lock_path)
    except OSError:
        return False
    return (
        not _is_symlink_or_reparse_point(live)
        and stat.S_ISDIR(live.st_mode)
        and (st.st_ino == 0 or (live.st_dev, live.st_ino) == (st.st_dev, st.st_ino))
    )


def _inspect_lock_path(lock_path: Path) -> _LockInspection:
    if _PINNED_DIR_HANDLES:
        try:
            dir_fd = _open_dir_nofollow(lock_path)
        except FileNotFoundError:
            return _LockInspection(kind="absent")
        except NotADirectoryError:
            return _LockInspection(
                kind="unexpected", detail="lock path is not a directory", not_a_dir=True
            )
        except OSError as exc:
            if exc.errno == errno.ESTALE:
                return _LockInspection(kind="absent")
            is_symlink = exc.errno == errno.ELOOP
            msg = "lock path is a symlink" if is_symlink else str(exc)
            return _LockInspection(kind="unexpected", detail=msg, not_a_dir=is_symlink)
        try:
            fst = os.fstat(dir_fd)
            status, owner, detail = _read_owner_file_fd(dir_fd)
            if not _dir_handle_matches_live_path(lock_path, dir_fd, fst):
                return _LockInspection(kind="absent")
            if status != "ok" or owner is None:
                return _LockInspection(
                    "unexpected", fst.st_dev, fst.st_ino, fst.st_mtime, detail=detail
                )
            return _LockInspection("valid", fst.st_dev, fst.st_ino, fst.st_mtime, owner=owner)
        except FileNotFoundError:
            return _LockInspection(kind="absent")
        except OSError as exc:
            if exc.errno == errno.ESTALE:
                return _LockInspection(kind="absent")
            return _LockInspection(kind="unexpected", detail=str(exc))
        finally:
            os.close(dir_fd)

    try:  # pragma: no cover -- Windows fallback
        st = os.lstat(lock_path)
    except FileNotFoundError:
        return _LockInspection(kind="absent")
    except OSError as exc:
        return _LockInspection(kind="unexpected", detail=str(exc))
    if _is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
        msg = (
            "lock path is a symlink or reparse point"
            if _is_symlink_or_reparse_point(st)
            else "lock path is not a directory"
        )
        return _LockInspection(kind="unexpected", detail=msg, not_a_dir=True)
    bad = lambda m: _LockInspection("unexpected", st.st_dev, st.st_ino, st.st_mtime, detail=m)
    rec_path = lock_path / OWNER_FILE_NAME
    try:
        rst = os.lstat(rec_path)
        if (
            _is_symlink_or_reparse_point(rst)
            or not stat.S_ISREG(rst.st_mode)
            or rst.st_size > _MAX_OWNER_BYTES
        ):
            if not _win_path_still_matches(lock_path, st):
                return _LockInspection(kind="absent")
            return bad(f"invalid {OWNER_FILE_NAME}")
        with rec_path.open("rb") as f:
            raw = f.read(_MAX_OWNER_BYTES + 1)
    except FileNotFoundError:
        if not _win_path_still_matches(lock_path, st):
            return _LockInspection(kind="absent")
        return bad(f"lock directory is missing {OWNER_FILE_NAME}")
    except OSError as exc:
        if not _win_path_still_matches(lock_path, st):
            return _LockInspection(kind="absent")
        return bad(str(exc))
    if not _win_path_still_matches(lock_path, st):
        return _LockInspection(kind="absent")
    if len(raw) > _MAX_OWNER_BYTES:
        return bad(f"{OWNER_FILE_NAME} exceeds max size")
    owner = _parse_owner_record(raw)
    return (
        _LockInspection("valid", st.st_dev, st.st_ino, st.st_mtime, owner=owner)
        if owner is not None
        else bad(f"invalid {OWNER_FILE_NAME}")
    )


def _quarantine_dead_lock(
    lock_path: Path, inspection: _LockInspection, *, deadline: float | None = None
) -> bool:
    if (token := inspection.safe_token) is None:
        return False
    tombstone = lock_path.parent / f".{lock_path.name}.stale-{token}"
    effective_deadline = time.monotonic() + _WIN_RETRY_S if deadline is None else deadline
    while True:
        cur_insp = _inspect_lock_path(lock_path)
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
        # Refresh mtime BEFORE rename so an old dead lock never arrives at
        # .stale-<token> with an already-expired mtime that a concurrent pruner
        # could delete immediately.
        _touch_dir_nofollow(lock_path)
        try:
            os.rename(lock_path, tombstone)
        except FileNotFoundError:
            return True
        except PermissionError as exc:
            if sys.platform != "win32" or (remaining := effective_deadline - time.monotonic()) <= 0:
                log.debug("Could not quarantine dead lock %s -> %s: %s", lock_path, tombstone, exc)
                return False
            time.sleep(min(_WIN_RETRY_POLL_S, remaining))
            continue
        except FileExistsError:
            return False
        except OSError as exc:
            log.debug("Could not quarantine dead lock %s -> %s: %s", lock_path, tombstone, exc)
            return False
        _touch_dir_nofollow(tombstone)
        return True


def _format_timeout_message(
    lock_path: Path, timeout: float, insp: _LockInspection, now_s: float
) -> str:
    if insp.kind == "unexpected":
        detail = insp.detail or "unexpected lock path state"
    elif insp.kind == "valid" and insp.owner is not None:
        o = insp.owner
        detail = (
            f"held by pid={o.get('pid', '?')} host={o.get('host', '?')} "
            f"token={o.get('token', '?')} age={max(0.0, now_s - insp.mtime):.1f}s"
        )
    else:
        detail = "contended by another process"
    return (
        f"could not acquire lock {lock_path} within {timeout:g}s "
        f"({detail}; inspect the lock directory and confirm the holder "
        f"process is no longer active before removing it)"
    )


def acquire_dir_lock(
    lock_path: Path,
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    poll_interval: float = DEFAULT_POLL_INTERVAL_S,
    reclaim_dead: bool = True,
) -> DirLock:
    """Acquire an exclusive directory lock at *lock_path* and return a bound handle.

    Stages ``.<name>.stage-<token>/owner.json`` (with ``acquired_at`` stamped at
    staging time) and publishes it to *lock_path* in one atomic ``os.rename``
    syscall, refreshing *lock_path*'s mtime on commit.

    Args:
        lock_path: Target directory path representing the mutex. Must have a
            valid final path component (not empty, ``"."``, or ``".."``).
        timeout: Maximum seconds to wait before raising :exc:`LockTimeoutError`.
            Must be finite and non-negative.
        poll_interval: Seconds to sleep between contention retries. Must be
            finite and non-negative.
        reclaim_dead: When ``True`` (default), automatically quarantine locks
            strictly proven dead on the local ``(host, boot_id, pidns, pid)``
            scope. Pass ``False`` to disable automatic reclaim completely.

    Returns:
        A token- and inode-bound :class:`DirLock` handle whose :meth:`DirLock.release`
        method safely releases only this acquisition.

    Raises:
        ValueError: If *lock_path* has an invalid name or *timeout* /
            *poll_interval* is non-finite or negative.
        NotADirectoryError: If *lock_path* is an existing symlink or regular file.
        LockTimeoutError: If the lock remains contended or unexpected past *timeout*.
        OSError: On unrecoverable filesystem errors (e.g., ``EACCES``, ``EROFS``,
            ``ENOSPC``).
    """
    if not lock_path.name or lock_path.name in {".", ".."}:
        raise ValueError(f"invalid lock path name: {lock_path}")
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError(f"timeout must be a finite non-negative number, got {timeout!r}")
    if not math.isfinite(poll_interval) or poll_interval < 0:
        raise ValueError(
            f"poll_interval must be a finite non-negative number, got {poll_interval!r}"
        )
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    retention_s = max(QUARANTINE_RETENTION_S, timeout + QUARANTINE_RETENTION_S)
    deadline = time.monotonic() + timeout
    token = secrets.token_hex(16)
    stage_dir, stage_stat = _prepare_stage_dir(lock_path, token)
    stage_consumed = False
    last_refresh_mono = time.monotonic()
    last_prune_mono: float | None = None

    def _timeout_err(insp: _LockInspection) -> LockTimeoutError:
        return LockTimeoutError(
            _format_timeout_message(lock_path, timeout, insp, _probe_fs_now(lock_path.parent))
        )

    def _finish(dev: int, ino: int) -> DirLock:
        nonlocal stage_consumed
        stage_consumed = True
        lease = DirLock(lock_path=lock_path, token=token, dev=dev, ino=ino)
        try:
            _touch_dir_nofollow(lock_path)
            _prune_expired_sidecars(lock_path, retention_s)
        except BaseException:
            with contextlib.suppress(OSError):
                lease.release()
            raise
        return lease

    try:
        while True:
            if (time.monotonic() - last_refresh_mono) >= _STAGE_REFRESH_INTERVAL_S:
                if not _touch_dir_nofollow(stage_dir):
                    token = secrets.token_hex(16)
                    stage_dir, stage_stat = _prepare_stage_dir(lock_path, token)
                last_refresh_mono = time.monotonic()

            try:
                os.rename(stage_dir, lock_path)
            except FileNotFoundError:
                if stage_dir.exists():
                    raise
                # Lost NFSv3 RENAME reply recovery: check whether our rename committed.
                insp = _inspect_lock_path(lock_path)
                if (
                    insp.kind == "valid"
                    and insp.owner is not None
                    and insp.owner.get("token") == token
                ):
                    return _finish(insp.dev, insp.ino)
                if time.monotonic() >= deadline:
                    raise _timeout_err(insp) from None
                token = secrets.token_hex(16)
                stage_dir, stage_stat = _prepare_stage_dir(lock_path, token)
                last_refresh_mono = time.monotonic()
                continue
            except PermissionError as exc:
                if sys.platform != "win32":
                    raise
                insp = _inspect_lock_path(lock_path)
                if insp.not_a_dir:
                    raise NotADirectoryError(
                        f"refusing to acquire lock path {lock_path}: {insp.detail}"
                    ) from exc
                if (remaining := deadline - time.monotonic()) <= 0:
                    msg = f"could not acquire lock {lock_path} within {timeout:g}s (transient permission error: {exc})"
                    raise LockTimeoutError(msg) from exc
                time.sleep(min(_WIN_RETRY_POLL_S, remaining))
                continue
            except NotADirectoryError:
                raise
            except OSError as exc:
                if not isinstance(exc, FileExistsError) and exc.errno not in {
                    errno.ENOTEMPTY,
                    errno.EEXIST,
                }:
                    raise
            else:
                return _finish(stage_stat.st_dev, stage_stat.st_ino)

            insp = _inspect_lock_path(lock_path)
            if insp.not_a_dir:
                raise NotADirectoryError(
                    f"refusing to acquire lock path {lock_path}: {insp.detail}"
                )
            if insp.kind == "absent":
                if time.monotonic() >= deadline:
                    raise _timeout_err(insp) from None
                continue
            if insp.kind == "unexpected":
                log.debug("Refusing to reclaim lock path %s: %s", lock_path, insp.detail)
            elif (
                reclaim_dead
                and insp.owner is not None
                and _probe_owner_liveness(insp.owner) is False
            ):
                if _quarantine_dead_lock(lock_path, insp, deadline=deadline):
                    continue
                now = time.monotonic()
                if (
                    last_prune_mono is None
                    or (now - last_prune_mono) >= _CONTENTION_PRUNE_INTERVAL_S
                ):
                    _prune_expired_sidecars(
                        lock_path,
                        retention_s,
                        exclude_names=frozenset({stage_dir.name}),
                    )
                    last_prune_mono = now
                    if _quarantine_dead_lock(lock_path, insp, deadline=deadline):
                        continue

            if time.monotonic() >= deadline:
                raise _timeout_err(insp) from None
            remaining = deadline - time.monotonic()
            if remaining > 0 and poll_interval > 0:
                time.sleep(min(poll_interval, remaining))
    finally:
        if not stage_consumed:
            with contextlib.suppress(OSError):
                _remove_flat_dir(stage_dir)


def release_dir_lock(
    lock_path: Path,
    *,
    token: str | None = None,
    expected_dev: int | None = None,
    expected_ino: int | None = None,
) -> bool:
    """Release *lock_path* via token-verified rename to ``.<name>.stale-<token>`` and cleanup.

    Renaming into the same ``.stale-<token>`` path used by dead-owner quarantine
    ensures a retained quarantine tombstone atomically blocks any delayed
    release from touching a successor, while normal release removes the detached
    directory immediately so the parent stays clean.

    Args:
        lock_path: Directory lock path to release.
        token: Optional owner token to require before releasing.
        expected_dev: Optional device ID captured at acquisition time.
        expected_ino: Optional inode number captured at acquisition time.

    Returns:
        ``True`` if this call detached *lock_path*; ``False`` if *lock_path* was
        already absent, displaced by a different owner/inode, or concurrently
        released/quarantined.

    Raises:
        OSError: If *lock_path* is a symlink, non-directory, unreadable, or a
            same-inode directory with missing/corrupt ``owner.json``.
    """
    with _serialize_in_process_release(lock_path):
        effective_deadline = time.monotonic() + _WIN_RETRY_S
        while True:
            insp = _inspect_lock_path(lock_path)
            if insp.kind == "absent":
                return False
            if insp.kind == "unexpected":
                if (
                    expected_dev is not None
                    and expected_ino is not None
                    and insp.ino != 0
                    and (insp.dev, insp.ino) != (expected_dev, expected_ino)
                ):
                    return False
                raise OSError(f"refusing to release lock path {lock_path}: {insp.detail}")
            if (
                expected_dev is not None
                and expected_ino is not None
                and (insp.dev, insp.ino) != (expected_dev, expected_ino)
            ):
                return False
            if token is not None and (insp.owner is None or insp.owner.get("token") != token):
                return False

            suffix = (
                token
                if (token is not None and _SAFE_TOKEN_RE.fullmatch(token))
                else (insp.safe_token or secrets.token_hex(8))
            )
            detached = lock_path.parent / f".{lock_path.name}.stale-{suffix}"
            try:
                os.rename(lock_path, detached)
            except FileNotFoundError, FileExistsError:
                return False
            except PermissionError:
                if (
                    sys.platform != "win32"
                    or (remaining := effective_deadline - time.monotonic()) <= 0
                ):
                    raise
                time.sleep(min(_WIN_RETRY_POLL_S, remaining))
                continue
            except OSError as exc:
                if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                    return False
                raise
            break
        try:
            _remove_flat_dir(detached)
        except OSError:
            log.warning("Failed to remove detached lock directory %s", detached, exc_info=True)
        return True


@contextlib.contextmanager
def dir_lock(
    lock_path: Path,
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    poll_interval: float = DEFAULT_POLL_INTERVAL_S,
    reclaim_dead: bool = True,
) -> Generator[None]:
    """Hold an exclusive advisory directory lock at *lock_path*.

    Args:
        lock_path: Target directory path representing the mutex.
        timeout: Maximum seconds to wait before raising :exc:`LockTimeoutError`.
        poll_interval: Seconds to sleep between contention retries.
        reclaim_dead: Whether to automatically quarantine proven-dead local
            owners (default ``True``).

    Raises:
        ValueError: On invalid *lock_path*, *timeout*, or *poll_interval*.
        NotADirectoryError: If *lock_path* is an existing symlink or regular file.
        LockTimeoutError: If acquisition times out.
        OSError: On unrecoverable filesystem errors during acquisition.
            ``OSError`` during teardown release is logged at debug level and
            suppressed so exceptions from the body are not masked.
    """
    lease = acquire_dir_lock(
        lock_path, timeout=timeout, poll_interval=poll_interval, reclaim_dead=reclaim_dead
    )
    try:
        yield
    finally:
        try:
            lease.release()
        except OSError:
            log.debug("Could not release lock %s", lock_path, exc_info=True)


# Compatibility aliases
MkdirLockTimeoutError = LockTimeoutError
MkdirLockLease = DirLock
acquire_mkdir_lock = acquire_dir_lock
release_mkdir_lock = release_dir_lock
mkdir_lock = dir_lock
