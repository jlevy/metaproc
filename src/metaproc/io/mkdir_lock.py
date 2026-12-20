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
    the local ``(host, machine_id, boot_id, pidns, timens, pid,
    start_ticks/create_time)`` scope, or recorded by this machine (host name and a
    known machine id) in the host's own PID namespace during an earlier boot (on
    Linux, never from a container or a WSL2 distribution), are quarantined in
    one syscall via ``os.rename(lock_path, .<name>.stale-<token>)`` while protected
    by a ``.<name>.guard-<24hex>`` hazard-pointer guard. ``machine_id`` is the
    first 32 hex digits of HMAC-SHA256 keyed by the platform machine identifier,
    never the identifier itself.
    All four sidecars (``.stage-``, ``.stale-``, ``.clean-``, ``.guard-``) share
    an equal 32-byte basename overhead so any acquirable lock name can also be
    released, quarantined, and pruned.
    Live local holders, remote holders, and records with missing or mismatched
    scope are never evicted by age. Pass ``reclaim_dead=False`` to disable
    automatic reclaim completely.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import hashlib
import hmac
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
# Equal 7-byte tags across all four sidecars (.{name}{tag}{24hex} = len(name) + 32 bytes).
_STAGE_TAG = ".stage-"
_STALE_TAG = ".stale-"
_CLEAN_TAG = ".clean-"
_GUARD_TAG = ".guard-"
_ANY_GUARD_RE = re.compile(r"^\..+\.guard-[0-9a-f]{24}$")
_CREATE_TIME_TOLERANCE_S = 1.0
_BOOT_FALLBACK_TOLERANCE_S = 5
_BOOT_PREFIX = "boot:"
# The kernel's initial PID namespace (PROC_PID_INIT_INO), the host's own. Containers
# started from one image share a machine id and can show one namespace inode number, so
# only records written and read here can prove an earlier boot on Linux.
_LINUX_INITIAL_PIDNS = "pid:[4026531836]"
# Node names that unrelated machines share: the localhost names, and `(none)`, the name the
# Linux kernel reports until something sets one.
_GENERIC_HOST_NAMES = frozenset(
    {"localhost", "localhost.localdomain", "localhost6", "localhost6.localdomain6", "(none)"}
)
# An exact boot id is the kernel's own text: a hyphenated 8-4-4-4-12 UUID, in lower case on
# Linux (`/proc/sys/kernel/random/boot_id`) and in upper case on macOS
# (`kern.bootsessionuuid`). The same boot written any other way is not exact.
_LINUX_BOOT_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_MACOS_BOOT_ID_RE = re.compile(r"[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}")
_MAX_POSIX_PID = 0x7FFF_FFFF
_MAX_WIN_PID = 0xFFFF_FFFF
# The recorded machine id: an application-specific keyed hash of the platform machine
# identifier (the construction of systemd's sd_id128_get_machine_app_specific). The
# message is the cross-implementation constant, so every writer on one machine records
# the same value.
_MACHINE_ID_HMAC_MESSAGE = b"strif.mkdir_lock/v1.0 machine_id"
_MACHINE_ID_HEX_CHARS = 32
_LINUX_MACHINE_ID_PATHS = ("/etc/machine-id", "/var/lib/dbus/machine-id")
_LINUX_MACHINE_ID_RE = re.compile(rb"^[0-9a-f]{32}$")
_WIN_MACHINE_GUID_KEY = r"SOFTWARE\Microsoft\Cryptography"
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400

_RELEASE_LOCKS_GUARD = threading.Lock()
_RELEASE_LOCKS: dict[str, tuple[threading.Lock, int]] = {}

_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_PINNED_DIR_HANDLES = bool(
    _O_DIRECTORY
    and _O_NOFOLLOW
    and os.listdir in os.supports_fd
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


def _import_ctypes() -> Any | None:
    try:
        import ctypes  # noqa: PLC0415 -- keep module importable when _ctypes is absent
    except ImportError:
        return None
    return ctypes


@functools.lru_cache(maxsize=1)
def _macos_libc() -> Any | None:
    if sys.platform != "darwin":
        return None
    ctypes = _import_ctypes()
    if ctypes is None:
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
    ctypes = _import_ctypes()
    if ctypes is None:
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
        ctypes = _import_ctypes()
        libc = _macos_libc()
        if ctypes is None or libc is None:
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


def _platform_machine_id() -> bytes | None:
    """Return this machine's platform identifier as read, stripped, or ``None``.

    ``/etc/machine-id`` (else ``/var/lib/dbus/machine-id``) on Linux, skipping an
    uninitialized value; the hardware UUID (``IOPlatformUUID``, from ``gethostuuid()``)
    as an uppercase hyphenated UUID on macOS; ``MachineGuid`` on Windows. These bytes
    are only ever used as an HMAC key and are never recorded.
    """
    if sys.platform.startswith("linux"):
        for raw_path in _LINUX_MACHINE_ID_PATHS:
            with contextlib.suppress(OSError):
                value = Path(raw_path).read_bytes().strip()
                if _LINUX_MACHINE_ID_RE.fullmatch(value) and value.strip(b"0"):
                    return value
        return None
    if sys.platform == "darwin":
        ctypes = _import_ctypes()
        libc = _macos_libc()
        if ctypes is None or libc is None:
            return None
        uuid_buf = ctypes.create_string_buffer(16)
        wait = (ctypes.c_long * 2)(1, 0)  # struct timespec: wait at most one second
        with contextlib.suppress(AttributeError, OSError):
            if libc.gethostuuid(uuid_buf, wait) == 0 and any(uuid_buf.raw):
                h = uuid_buf.raw.hex().upper()
                return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}".encode("ascii")
        return None
    if sys.platform == "win32":
        with contextlib.suppress(ImportError, OSError):
            import winreg  # noqa: PLC0415 -- Windows-only module

            access = winreg.KEY_READ | winreg.KEY_WOW64_64KEY
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _WIN_MACHINE_GUID_KEY, 0, access) as key:
                value, _kind = winreg.QueryValueEx(key, "MachineGuid")
            if isinstance(value, str) and (stripped := value.strip()):
                return stripped.encode("utf-8")
    return None


def _hash_machine_id(platform_id: bytes) -> str:
    """The recorded ``machine_id``: the first 32 hex digits of HMAC-SHA256 keyed by the
    platform identifier over the fixed message."""
    digest = hmac.digest(platform_id, _MACHINE_ID_HMAC_MESSAGE, hashlib.sha256)
    return digest.hex()[:_MACHINE_ID_HEX_CHARS]


@functools.lru_cache(maxsize=1)
def _local_machine_id() -> str | None:
    platform_id = _platform_machine_id()
    return _hash_machine_id(platform_id) if platform_id else None


def _is_exact_boot_id(value: str) -> bool:
    """Return whether *value* is a boot id in the form this platform's kernel reports it.

    A lower-case hyphenated UUID on Linux, an upper-case one on macOS. A
    ``boot:<seconds>`` fallback, or the same UUID in another letter case, without
    hyphens, or with a prefix, is not exact. Windows has no exact boot id.
    """
    if sys.platform.startswith("linux"):
        return _LINUX_BOOT_ID_RE.fullmatch(value) is not None
    if sys.platform == "darwin":
        return _MACOS_BOOT_ID_RE.fullmatch(value) is not None
    return False


def _is_earlier_boot_of_this_machine(
    host: str, machine_id: str | None, pidns: object, recorded: str, current: str
) -> bool:
    """Return whether a record with this machine's name, machine id, and PID namespace is
    from an earlier boot of this machine, so its owner cannot still be running.

    The host name must be non-empty and the machine id known: a host name alone does not
    identify a machine. On Linux the PID namespace must be the initial one: containers
    started from one image share a machine id, and a container recreated after a reboot
    can show the same namespace inode number. Both boot ids must be exact kernel boot ids
    in this platform's canonical form (:func:`_is_exact_boot_id`), not ``boot:<seconds>``
    fallbacks, which a clock step can change without a reboot, and not the same boot
    written another way, which would make a live owner look dead. Generic host names
    (``localhost`` and its variants, and the kernel's default ``(none)``) never qualify:
    unrelated machines share them.
    """
    if not host or machine_id is None or host.lower() in _GENERIC_HOST_NAMES:
        return False
    if sys.platform.startswith("linux") and pidns != _LINUX_INITIAL_PIDNS:
        return False
    if not (_is_exact_boot_id(recorded) and _is_exact_boot_id(current)):
        return False
    return recorded != current


def _nstgid_names_only(status: str, pid: int) -> bool | None:
    """Return whether the ``NStgid:`` line lists exactly *pid*, or ``None`` if missing."""
    for line in status.splitlines():
        if line.startswith("NStgid:"):
            return line.split()[1:] == [str(pid)]
    return None


def _procfs_is_own_pidns() -> bool:
    """Return whether ``/proc`` was mounted from this process's own PID namespace.

    After ``unshare --pid --fork`` without a new ``/proc`` mount, ``/proc/<pid>``
    describes processes of another namespace. ``NStgid:`` in ``/proc/self/status``
    lists this process's PID in every namespace from the procfs's own down to ours,
    so a single entry equal to ``os.getpid()`` means procfs is ours. Kernels without
    ``NStgid`` fall back to ``readlink("/proc/self")``.
    """
    pid = os.getpid()
    try:
        fd = os.open("/proc/self/status", os.O_RDONLY | _O_CLOEXEC)
        try:
            status = os.read(fd, 1 << 16).decode("utf-8", errors="replace")
        finally:
            os.close(fd)
        own = _nstgid_names_only(status, pid)
        return own if own is not None else os.readlink("/proc/self") == str(pid)
    except OSError:
        return False


def _local_pidns(*, procfs_known_own: bool = False) -> str | None:
    """Return the Linux PID namespace id, or ``None`` elsewhere or with a foreign ``/proc``."""
    if sys.platform.startswith("linux"):
        with contextlib.suppress(OSError):
            if not procfs_known_own and not _procfs_is_own_pidns():
                return None
            return os.readlink("/proc/self/ns/pid") or None
    return None


def _local_timens() -> str | None:
    """Return the Linux time namespace id, or ``None`` elsewhere.

    ``start_ticks`` in ``/proc/<pid>/stat`` is relative to the reader's time namespace,
    so tick counts are comparable only within one.
    """
    if sys.platform.startswith("linux"):
        with contextlib.suppress(OSError):
            return os.readlink("/proc/self/ns/time") or None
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
    if fields[0] in {"X", "x"}:
        return False, None, None
    if fields[0] == "Z":
        # State `Z` describes the thread-group leader only. A leader that exited while other
        # threads still run (field 20, `num_threads`, above 1) belongs to a live process.
        try:
            if int(fields[17]) <= 1:
                return False, None, None
        except ValueError:
            return None
    try:
        ticks = int(fields[19])
    except ValueError:
        return True, None, None
    ct = (boot_time_s + ticks / clk_tck) if (boot_time_s is not None and clk_tck > 0) else None
    return True, ct, ticks


def _platform_pid_info(
    pid: int, *, procfs_known_own: bool = False
) -> tuple[bool, float | None, int | None] | None:
    """Query platform process state -> ``(alive, create_time_s, start_ticks)``, or ``None``."""
    if sys.platform.startswith("linux"):
        if not procfs_known_own and not _procfs_is_own_pidns():
            # ``/proc/<pid>`` would describe an unrelated process in another PID namespace.
            return None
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
        ctypes = _import_ctypes()
        libc = _macos_libc()
        if ctypes is None or libc is None:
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
        ctypes = _import_ctypes()
        k32 = _win_kernel32()
        if ctypes is None or k32 is None:
            return None
        set_last_error = getattr(ctypes, "set_last_error", None)
        get_last_error = getattr(ctypes, "get_last_error", None)
        if set_last_error is None or get_last_error is None:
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


def _process_identity_times(
    pid: int, *, procfs_known_own: bool = False
) -> tuple[float | None, int | None]:
    info = _platform_pid_info(pid, procfs_known_own=procfs_known_own)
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
    # A recorded start earlier than the live process's proves reuse; a later one cannot
    # belong to any process that held this PID, so it is unknown, not dead.
    if expected_start_ticks is not None and actual_ticks is not None:
        if expected_start_ticks == actual_ticks:
            return True
        return False if expected_start_ticks < actual_ticks else None
    if expected_create_time is not None and actual_ct is not None:
        if expected_create_time < actual_ct - _CREATE_TIME_TOLERANCE_S:
            return False
        if expected_create_time > actual_ct + _CREATE_TIME_TOLERANCE_S:
            return None
    return True


def _pidns_matches_local(raw_pidns: object) -> bool:
    cur_pidns = _local_pidns()
    rec_pidns = raw_pidns if isinstance(raw_pidns, str) and raw_pidns else None
    if sys.platform.startswith("linux"):
        return rec_pidns is not None and cur_pidns is not None and rec_pidns == cur_pidns
    if rec_pidns is not None:
        return cur_pidns is not None and rec_pidns == cur_pidns
    return cur_pidns is None


def _parse_start_ticks(raw_ticks: object) -> int | None:
    return (
        raw_ticks
        if isinstance(raw_ticks, int) and not isinstance(raw_ticks, bool) and raw_ticks >= 0
        else None
    )


def _parse_create_time(raw_ct: object) -> float | None:
    if isinstance(raw_ct, int | float | str) and not isinstance(raw_ct, bool):
        with contextlib.suppress(ValueError, OverflowError):
            parsed = float(raw_ct)
            return parsed if math.isfinite(parsed) else None
    return None


def _text_or_none(raw: object) -> str | None:
    return raw if isinstance(raw, str) and raw else None


def _probe_owner_liveness(owner: dict[str, object]) -> bool | None:
    """Judge a recorded owner (or guard writer) by the scoped liveness rule.

    ``False`` only when strictly proven dead: within the current ``(host, machine_id,
    boot_id, pidns, timens)`` scope by PID and start identity, or because the record
    names this machine (a known machine id) and, on Linux, the initial PID namespace in
    an earlier boot. Any missing, remote, or mismatched scope, or a ``/proc`` from
    another PID namespace, is unknown (``None``).
    """
    raw_host = owner.get("host")
    if not isinstance(raw_host, str) or not raw_host or raw_host != platform.node():
        return None
    if sys.platform.startswith("linux") and not _procfs_is_own_pidns():
        return None
    machine_id = _local_machine_id()
    if _text_or_none(owner.get("machine_id")) != machine_id:
        return None
    cur_boot, rec_boot = _local_boot_id(), _text_or_none(owner.get("boot_id"))
    if not _pidns_matches_local(owner.get("pidns")):
        return None
    if cur_boot is None or rec_boot is None:
        return None
    if not _boot_ids_match(rec_boot, cur_boot):
        # Every process of an earlier boot of this machine has exited.
        earlier = _is_earlier_boot_of_this_machine(
            raw_host, machine_id, owner.get("pidns"), rec_boot, cur_boot
        )
        return False if earlier else None
    if _text_or_none(owner.get("timens")) != _local_timens():
        # ``start_ticks`` is shown relative to the reader's time namespace.
        return None
    raw_pid = owner.get("pid")
    if isinstance(raw_pid, bool) or not isinstance(raw_pid, int):
        return None
    return _probe_local_pid(
        raw_pid,
        expected_create_time=_parse_create_time(owner.get("create_time")),
        expected_start_ticks=_parse_start_ticks(owner.get("start_ticks")),
    )


# --- Path anchoring & flat single-file directory helpers ---


def _validate_lock_path(lock_path: Path | str) -> Path:
    """Validate raw lock path components and anchor relative paths without resolving symlinks."""
    raw = os.fspath(lock_path)
    if not raw:
        raise ValueError(f"invalid lock path name: {lock_path}")
    stripped = raw.rstrip("/\\") if os.altsep else raw.rstrip("/")
    if not stripped:
        raise ValueError(f"invalid lock path name: {lock_path}")
    tail = stripped
    for sep in (os.sep, os.altsep) if os.altsep else (os.sep,):
        if sep and sep in tail:
            tail = tail.rsplit(sep, 1)[-1]
    if not tail or tail in {".", ".."}:
        raise ValueError(f"invalid lock path name: {lock_path}")
    p = Path(raw)
    if not p.name or p.name in {".", ".."}:
        raise ValueError(f"invalid lock path name: {lock_path}")
    if p.is_absolute():
        return p
    if p.drive:
        return Path(os.path.abspath(p))
    return Path(os.getcwd()) / p


def _is_symlink_or_reparse_point(st: os.stat_result) -> bool:
    return (
        stat.S_ISLNK(st.st_mode)
        or bool(getattr(st, "st_reparse_tag", 0))
        or bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)
    )


def _open_dir_nofollow(path: Path) -> int:
    return os.open(path, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)


def _open_parent_dir(path: Path) -> int:
    return os.open(path, os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)


def _dir_handle_matches_live_path(
    path: Path, dir_fd: int, fst: os.stat_result, *, raise_on_error: bool = False
) -> bool:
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


def _touch_dir_nofollow(path: Path, *, deadline: float | None = None) -> bool:
    try:
        if _PINNED_DIR_HANDLES and os.utime in os.supports_fd:
            fd = _open_dir_nofollow(path)
            try:
                _retry_win_permission(functools.partial(os.utime, fd, None), deadline=deadline)
            finally:
                os.close(fd)
            return True
        st = os.lstat(path)
        if _is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
            return False
        if os.utime in os.supports_follow_symlinks:
            _retry_win_permission(
                functools.partial(os.utime, path, None, follow_symlinks=False), deadline=deadline
            )
        else:
            _retry_win_permission(functools.partial(os.utime, path, None), deadline=deadline)
        return True
    except FileNotFoundError, NotADirectoryError:
        return False
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ESTALE}:
            return False
        try:
            st = os.lstat(path)
        except OSError:
            return False
        return stat.S_ISDIR(st.st_mode) and not _is_symlink_or_reparse_point(st)


def _write_bytes_create_only(path: Path, encoded: bytes) -> None:
    fd = -1
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC
        fd = os.open(path, flags, 0o644)
        written = 0
        while written < len(encoded):
            n = os.write(fd, encoded[written:])
            if n <= 0:
                raise OSError("short write while writing lock metadata")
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


def _remove_flat_dir(detached: Path) -> None:
    """Remove a flat lock directory only if it contains at most verified ``owner.json``.

    Lists all entries first; if any unexpected file or subdirectory is present,
    raises ``OSError(ENOTEMPTY)`` without unlinking ``owner.json``.
    """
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
            entries = os.listdir(dir_fd)
            if any(name != OWNER_FILE_NAME for name in entries):
                raise OSError(
                    errno.ENOTEMPTY,
                    f"refusing to remove directory with unexpected entries: {detached}",
                )
            if OWNER_FILE_NAME in entries:
                with contextlib.suppress(FileNotFoundError):
                    if not stat.S_ISREG(
                        os.stat(OWNER_FILE_NAME, dir_fd=dir_fd, follow_symlinks=False).st_mode
                    ):
                        raise OSError(
                            f"refusing to remove non-regular {OWNER_FILE_NAME!r} in {detached}"
                        )
                    _retry_win_permission(
                        functools.partial(os.unlink, OWNER_FILE_NAME, dir_fd=dir_fd)
                    )
        finally:
            os.close(dir_fd)
    else:  # pragma: no cover -- Windows fallback
        try:
            st = os.lstat(detached)
        except FileNotFoundError:
            return
        if _is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(f"refusing to remove non-directory: {detached}")
        with os.scandir(detached) as it:
            entries = [e.name for e in it]
        if any(name != OWNER_FILE_NAME for name in entries):
            raise OSError(
                errno.ENOTEMPTY,
                f"refusing to remove directory with unexpected entries: {detached}",
            )
        if OWNER_FILE_NAME in entries:
            file_path = detached / OWNER_FILE_NAME
            with contextlib.suppress(FileNotFoundError):
                fst = os.lstat(file_path)
                if _is_symlink_or_reparse_point(fst) or not stat.S_ISREG(fst.st_mode):
                    raise OSError(
                        f"refusing to remove non-regular {OWNER_FILE_NAME!r} in {detached}"
                    )
                _retry_win_permission(functools.partial(os.unlink, file_path))
    with contextlib.suppress(FileNotFoundError):
        _retry_win_permission(functools.partial(os.rmdir, detached))


# --- Record parsing, sidecar verification, and reclaim hazard-pointer guards ---


def _parse_json_dict(raw: bytes) -> dict[str, object] | None:
    try:
        decoded = cast(object, json.loads(raw.decode("utf-8")))
    except UnicodeDecodeError, ValueError, RecursionError:
        # RecursionError: deeply nested JSON within the size cap is a corrupt record,
        # not a crash; callers only expect OSError.
        return None
    if not isinstance(decoded, dict):
        return None
    return {str(k): v for k, v in cast("dict[object, object]", decoded).items()}


def _parse_owner_record(raw: bytes) -> dict[str, object] | None:
    owner = _parse_json_dict(raw)
    if owner is None:
        return None
    tok = owner.get("token")
    return owner if isinstance(tok, str) and _SAFE_TOKEN_RE.fullmatch(tok) else None


def _is_valid_sidecar_owner(
    owner: dict[str, object],
    *,
    lock_name: str,
    expected_token: str | None,
) -> bool:
    version = owner.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version not in {1, 2}:
        return False
    pid = owner.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    host = owner.get("host")
    if not isinstance(host, str) or not host:
        return False
    tok = owner.get("token")
    if not isinstance(tok, str) or not _SAFE_TOKEN_RE.fullmatch(tok):
        return False
    if expected_token is not None and tok != expected_token:
        return False
    raw_lock_name = owner.get("lock_name")
    return isinstance(raw_lock_name, str) and raw_lock_name == lock_name


def _parse_reclaim_guard(
    raw: bytes, *, expected_lock_name: str | None = None
) -> dict[str, object] | None:
    guard = _parse_json_dict(raw)
    if guard is None:
        return None
    version = guard.get("version")
    if isinstance(version, bool) or version != 2:
        return None
    if guard.get("kind") != "reclaim_guard":
        return None
    raw_lock_name = guard.get("lock_name")
    if not isinstance(raw_lock_name, str) or not raw_lock_name:
        return None
    if expected_lock_name is not None and raw_lock_name != expected_lock_name:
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


def _read_regular_file_fd(
    name: str, dir_fd: int
) -> tuple[Literal["ok", "missing", "error"], bytes | None, str]:
    try:
        rec_fd = os.open(name, os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return "missing", None, f"missing {name}"
    except OSError as exc:
        return "error", None, f"cannot open {name}: {exc}"
    try:
        st = os.fstat(rec_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_OWNER_BYTES:
            return "error", None, f"invalid {name}"
        raw = bytearray()
        while len(raw) <= _MAX_OWNER_BYTES and (chunk := os.read(rec_fd, 65_536)):
            raw.extend(chunk)
        if len(raw) > _MAX_OWNER_BYTES:
            return "error", None, f"{name} exceeds max size"
    except OSError as exc:
        return "error", None, f"cannot read {name}: {exc}"
    finally:
        os.close(rec_fd)
    return "ok", bytes(raw), ""


def _read_reclaim_guard_file(
    name: str,
    *,
    parent_fd: int | None = None,
    guard_path: Path | None = None,
) -> tuple[Literal["ok", "absent", "unreadable"], bytes | None]:
    """Read a guard regular file fail-closed: only ``FileNotFoundError`` returns ``"absent"``.

    ``ESTALE`` and all other ``OSError`` failures on ``open``, ``fstat``, or
    ``read`` return ``"unreadable"`` so callers block pruning/deletion.
    """
    if parent_fd is not None:
        status, raw, _detail = _read_regular_file_fd(name, parent_fd)
        if status == "missing":
            return "absent", None
        if status != "ok" or raw is None:
            return "unreadable", None
        return "ok", raw

    assert guard_path is not None  # pragma: no cover -- Windows fallback
    status, raw, _detail = _read_regular_file_win(guard_path)
    if status == "missing":
        return "absent", None
    if status != "ok" or raw is None:
        return "unreadable", None
    return "ok", raw


def _read_owner_file_fd(
    dir_fd: int,
) -> tuple[Literal["ok", "missing", "error"], dict[str, object] | None, str]:
    status, raw, detail = _read_regular_file_fd(OWNER_FILE_NAME, dir_fd)
    if status == "missing":
        return "missing", None, f"lock directory is missing {OWNER_FILE_NAME}"
    if status != "ok" or raw is None:
        return "error", None, detail
    owner = _parse_owner_record(raw)
    return ("ok", owner, "") if owner is not None else ("error", None, f"invalid {OWNER_FILE_NAME}")


def _win_path_still_matches(
    lock_path: Path, st: os.stat_result, *, raise_on_error: bool = False
) -> bool:
    try:
        live = os.lstat(lock_path)
    except FileNotFoundError:
        return False
    except OSError:
        if raise_on_error:
            raise
        return False
    return (
        not _is_symlink_or_reparse_point(live)
        and stat.S_ISDIR(live.st_mode)
        and (st.st_ino == 0 or (live.st_dev, live.st_ino) == (st.st_dev, st.st_ino))
    )


def _read_regular_file_win(
    file_path: Path,
) -> tuple[
    Literal["ok", "missing", "error"], bytes | None, str
]:  # pragma: no cover -- Windows fallback
    try:
        rst = os.lstat(file_path)
    except FileNotFoundError:
        return "missing", None, f"missing {file_path.name}"
    except OSError as exc:
        return "error", None, str(exc)
    if (
        _is_symlink_or_reparse_point(rst)
        or not stat.S_ISREG(rst.st_mode)
        or rst.st_size > _MAX_OWNER_BYTES
    ):
        return "error", None, f"invalid {file_path.name}"
    try:
        with file_path.open("rb") as f:
            fst = os.fstat(f.fileno())
            if not stat.S_ISREG(fst.st_mode):
                return "error", None, f"invalid {file_path.name}"
            raw = f.read(_MAX_OWNER_BYTES + 1)
    except FileNotFoundError:
        return "missing", None, f"missing {file_path.name}"
    except OSError as exc:
        return "error", None, str(exc)
    if len(raw) > _MAX_OWNER_BYTES:
        return "error", None, f"{file_path.name} exceeds max size"
    return "ok", raw, ""


def _inspect_sidecar_dir(
    sidecar_path: Path,
    *,
    lock_name: str,
    expected_token: str | None,
    allow_empty: bool,
) -> Literal["verified", "empty", "skip"]:
    """Inspect a candidate sidecar directory without modifying anything."""
    if _PINNED_DIR_HANDLES:
        try:
            dir_fd = _open_dir_nofollow(sidecar_path)
        except OSError:
            return "skip"
        try:
            entries = os.listdir(dir_fd)
            if not entries:
                return "empty" if allow_empty else "skip"
            if entries != [OWNER_FILE_NAME]:
                return "skip"
            status, owner, _detail = _read_owner_file_fd(dir_fd)
            if status != "ok" or owner is None:
                return "skip"
            return (
                "verified"
                if _is_valid_sidecar_owner(
                    owner,
                    lock_name=lock_name,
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
    if _is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
        return "skip"
    try:
        with os.scandir(sidecar_path) as it:
            entries = [e.name for e in it]
    except OSError:
        return "skip"
    if not _win_path_still_matches(sidecar_path, st):
        return "skip"
    if not entries:
        return "empty" if allow_empty else "skip"
    if entries != [OWNER_FILE_NAME]:
        return "skip"
    status, raw, _detail = _read_regular_file_win(sidecar_path / OWNER_FILE_NAME)
    if not _win_path_still_matches(sidecar_path, st) or status != "ok" or raw is None:
        return "skip"
    owner = _parse_owner_record(raw)
    if owner is None:
        return "skip"
    return (
        "verified"
        if _is_valid_sidecar_owner(
            owner,
            lock_name=lock_name,
            expected_token=expected_token,
        )
        else "skip"
    )


def _remove_verified_cleanup_dir(
    cleanup_path: Path,
    *,
    lock_name: str,
    expected_token: str | None,
    allow_empty: bool,
) -> bool:
    """Re-verify strict ownership invariants on a detached ``.clean-*`` dir and remove it."""
    if _PINNED_DIR_HANDLES:
        try:
            dir_fd = _open_dir_nofollow(cleanup_path)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        try:
            entries = os.listdir(dir_fd)
            if not entries:
                if not allow_empty:
                    return False
            elif entries == [OWNER_FILE_NAME]:
                status, owner, _detail = _read_owner_file_fd(dir_fd)
                if (
                    status != "ok"
                    or owner is None
                    or not _is_valid_sidecar_owner(
                        owner,
                        lock_name=lock_name,
                        expected_token=expected_token,
                    )
                ):
                    return False
                with contextlib.suppress(FileNotFoundError):
                    _retry_win_permission(
                        functools.partial(os.unlink, OWNER_FILE_NAME, dir_fd=dir_fd)
                    )
            else:
                return False
        except OSError:
            return False
        finally:
            os.close(dir_fd)
    else:  # pragma: no cover -- Windows fallback
        state = _inspect_sidecar_dir(
            cleanup_path,
            lock_name=lock_name,
            expected_token=expected_token,
            allow_empty=allow_empty,
        )
        if state == "skip":
            return False
        if state == "verified":
            owner_path = cleanup_path / OWNER_FILE_NAME
            with contextlib.suppress(FileNotFoundError):
                fst = os.lstat(owner_path)
                if _is_symlink_or_reparse_point(fst) or not stat.S_ISREG(fst.st_mode):
                    return False
                _retry_win_permission(functools.partial(os.unlink, owner_path))
    with contextlib.suppress(FileNotFoundError):
        _retry_win_permission(functools.partial(os.rmdir, cleanup_path))
    return True


def _remove_released_legacy_cleanup_dir(
    cleanup_path: Path,
    *,
    lock_name: str,
    expected_token: str,
) -> bool:
    """Remove a freshly released legacy lock detached into ``.clean-<24hex>`` without ``lock_name``."""
    if _PINNED_DIR_HANDLES:
        try:
            dir_fd = _open_dir_nofollow(cleanup_path)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        try:
            entries = os.listdir(dir_fd)
            if entries != [OWNER_FILE_NAME]:
                return False
            status, owner, _detail = _read_owner_file_fd(dir_fd)
            if status != "ok" or owner is None or owner.get("token") != expected_token:
                return False
            raw_lock_name = owner.get("lock_name")
            if raw_lock_name is not None and (
                not isinstance(raw_lock_name, str) or raw_lock_name != lock_name
            ):
                return False
            with contextlib.suppress(FileNotFoundError):
                _retry_win_permission(functools.partial(os.unlink, OWNER_FILE_NAME, dir_fd=dir_fd))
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
        if _is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
            return False
        with os.scandir(cleanup_path) as it:
            entries = [e.name for e in it]
        if entries != [OWNER_FILE_NAME]:
            return False
        owner_path = cleanup_path / OWNER_FILE_NAME
        status, raw, _detail = _read_regular_file_win(owner_path)
        if status != "ok" or raw is None:
            return False
        owner = _parse_owner_record(raw)
        if owner is None or owner.get("token") != expected_token:
            return False
        raw_lock_name = owner.get("lock_name")
        if raw_lock_name is not None and (
            not isinstance(raw_lock_name, str) or raw_lock_name != lock_name
        ):
            return False
        with contextlib.suppress(FileNotFoundError):
            _retry_win_permission(functools.partial(os.unlink, owner_path))
    with contextlib.suppress(FileNotFoundError):
        _retry_win_permission(functools.partial(os.rmdir, cleanup_path))
    return True


def _prune_verified_sidecar_dir(
    sidecar_path: Path,
    *,
    lock_path: Path,
    expected_token: str | None,
    allow_empty: bool,
) -> None:
    """Verify strict ownership invariants, atomically detach to ``.clean-<24hex>``, then remove."""
    state = _inspect_sidecar_dir(
        sidecar_path,
        lock_name=lock_path.name,
        expected_token=expected_token,
        allow_empty=allow_empty,
    )
    if state == "skip":
        return
    cleanup_path = lock_path.parent / f".{lock_path.name}{_CLEAN_TAG}{secrets.token_hex(12)}"
    try:
        _retry_win_permission(functools.partial(os.rename, sidecar_path, cleanup_path))
    except FileNotFoundError:
        return
    except OSError:
        return
    _remove_verified_cleanup_dir(
        cleanup_path,
        lock_name=lock_path.name,
        expected_token=expected_token,
        allow_empty=allow_empty,
    )


def _owner_identity() -> dict[str, object]:
    """Return this process's scoped identity, as owner records and guards record it.

    With a ``/proc`` from another PID namespace, no PID namespace or start identity is
    recorded, and every reader treats the record as unknown.
    """
    pid = os.getpid()
    if sys.platform.startswith("linux") and not _procfs_is_own_pidns():
        create_time, start_ticks, pidns = None, None, None
    else:
        create_time, start_ticks = _process_identity_times(pid, procfs_known_own=True)
        pidns = _local_pidns(procfs_known_own=True)
    return {
        "host": platform.node(),
        "machine_id": _local_machine_id(),
        "boot_id": _local_boot_id(),
        "pidns": pidns,
        "timens": _local_timens(),
        "pid": pid,
        "create_time": create_time,
        "start_ticks": start_ticks,
    }


def _publish_reclaim_guard(
    lock_path: Path, target_token: str, *, deadline: float | None = None
) -> Path:
    """Atomically publish a regular-file reclaim/release hazard-pointer guard."""
    encoded = json.dumps(
        {
            "version": 2,
            "kind": "reclaim_guard",
            "lock_name": lock_path.name,
            "target_token": target_token,
            **_owner_identity(),
        },
        sort_keys=True,
    ).encode("utf-8")
    tmp_path = lock_path.parent / f".{lock_path.name}{_CLEAN_TAG}{secrets.token_hex(12)}"
    guard_path = lock_path.parent / f".{lock_path.name}{_GUARD_TAG}{secrets.token_hex(12)}"
    try:
        _write_bytes_create_only(tmp_path, encoded)
        _retry_win_permission(functools.partial(os.rename, tmp_path, guard_path), deadline=deadline)
        return guard_path
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def _unlink_reclaim_guard(guard_path: Path) -> None:
    with contextlib.suppress(FileNotFoundError, OSError):
        _retry_win_permission(functools.partial(os.unlink, guard_path))


def _scan_reclaim_guards(
    parent: Path,
    lock_name: str = "",
    *,
    exclude_names: frozenset[str] = frozenset(),
) -> tuple[set[str], bool]:
    """Freshly scan *parent* for ANY ``.<any>.guard-<24hex>`` hazard pointers by ``target_token``.

    Matches across all basename spellings/casings so mixed-case aliases on
    case-insensitive volumes cannot hide an active guard. Returns
    ``(blocked_tokens, block_all_stale)``. Proven-dead local guards are
    unlinked; live, remote, unknown, malformed, symlink, or unreadable guards
    (including ``ESTALE``) fail closed and are left intact.
    """
    _ = lock_name  # Scanning matches every guard spelling in *parent* by target_token.
    blocked_tokens: set[str] = set()
    block_all_stale = False

    if _PINNED_DIR_HANDLES:
        try:
            parent_fd = _open_parent_dir(parent)
        except OSError:
            return set(), True
        try:
            try:
                guard_names = [
                    n
                    for n in os.listdir(parent_fd)
                    if n not in exclude_names and _ANY_GUARD_RE.fullmatch(n) is not None
                ]
            except OSError:
                return set(), True
            for name in guard_names:
                status, raw = _read_reclaim_guard_file(name, parent_fd=parent_fd)
                if status == "absent":
                    continue
                if status != "ok" or raw is None:
                    block_all_stale = True
                    continue
                guard = _parse_reclaim_guard(raw)
                if guard is None:
                    block_all_stale = True
                    continue
                target_token = cast(str, guard["target_token"])
                if _probe_owner_liveness(guard) is False:
                    try:
                        _retry_win_permission(functools.partial(os.unlink, name, dir_fd=parent_fd))
                    except FileNotFoundError:
                        pass
                    except OSError:
                        blocked_tokens.add(target_token)
                else:
                    blocked_tokens.add(target_token)
        finally:
            os.close(parent_fd)
        return blocked_tokens, block_all_stale

    try:  # pragma: no cover -- Windows fallback
        with os.scandir(parent) as entries:
            guard_paths = [
                Path(e.path)
                for e in entries
                if e.name not in exclude_names and _ANY_GUARD_RE.fullmatch(e.name) is not None
            ]
    except OSError:
        return set(), True
    for guard_path in guard_paths:
        status, raw = _read_reclaim_guard_file(guard_path.name, guard_path=guard_path)
        if status == "absent":
            continue
        if status != "ok" or raw is None:
            block_all_stale = True
            continue
        guard = _parse_reclaim_guard(raw)
        if guard is None:
            block_all_stale = True
            continue
        target_token = cast(str, guard["target_token"])
        if _probe_owner_liveness(guard) is False:
            try:
                st = os.lstat(guard_path)
                if _is_symlink_or_reparse_point(st) or not stat.S_ISREG(st.st_mode):
                    block_all_stale = True
                    continue
                _retry_win_permission(functools.partial(os.unlink, guard_path))
            except FileNotFoundError:
                pass
            except OSError:
                blocked_tokens.add(target_token)
        else:
            blocked_tokens.add(target_token)
    return blocked_tokens, block_all_stale


def _prune_expired_sidecars(
    lock_path: Path,
    retention_s: float,
    *,
    now_s: float | None = None,
    exclude_names: frozenset[str] = frozenset(),
) -> None:
    lock_name = lock_path.name
    escaped = re.escape(f".{lock_name}.")
    stage_re = re.compile(rf"^{escaped}stage-([0-9a-f]{{24}})$")
    stale_re = re.compile(rf"^{escaped}stale-([0-9a-f]{{24}})$")
    clean_re = re.compile(rf"^{escaped}clean-([0-9a-f]{{24}})$")

    resolved_now = now_s
    expired_stages: list[tuple[Path, str]] = []
    expired_stales: list[tuple[Path, str]] = []
    expired_cleanup_dirs: list[Path] = []
    expired_cleanup_files: list[Path] = []
    saw_guard = False

    try:
        with os.scandir(lock_path.parent) as entries:
            for entry in entries:
                name = entry.name
                if name in exclude_names:
                    continue
                if _ANY_GUARD_RE.fullmatch(name) is not None:
                    saw_guard = True
                    continue
                stage_m = stage_re.fullmatch(name)
                stale_m = None if stage_m else stale_re.fullmatch(name)
                clean_m = None if (stage_m or stale_m) else clean_re.fullmatch(name)
                if stage_m is None and stale_m is None and clean_m is None:
                    continue
                if entry.is_symlink():
                    continue
                with contextlib.suppress(OSError):
                    entry_st = entry.stat(follow_symlinks=False)
                    if _is_symlink_or_reparse_point(entry_st):
                        continue
                    if stat.S_ISDIR(entry_st.st_mode):
                        if resolved_now is None:
                            resolved_now = _probe_fs_now(lock_path.parent)
                        if (resolved_now - entry_st.st_mtime) <= retention_s:
                            continue
                        entry_path = Path(entry.path)
                        if stage_m is not None:
                            expired_stages.append((entry_path, stage_m.group(1)))
                        elif stale_m is not None:
                            expired_stales.append((entry_path, stale_m.group(1)))
                        else:
                            expired_cleanup_dirs.append(entry_path)
                    elif clean_m is not None and stat.S_ISREG(entry_st.st_mode):
                        if resolved_now is None:
                            resolved_now = _probe_fs_now(lock_path.parent)
                        if (resolved_now - entry_st.st_mtime) > retention_s:
                            expired_cleanup_files.append(Path(entry.path))
    except OSError:
        log.debug("Could not scan %s for expired lock sidecars", lock_path.parent, exc_info=True)
        return

    blocked_tokens: set[str] = set()
    block_all_stale = False
    if expired_stales or saw_guard:
        blocked_tokens, block_all_stale = _scan_reclaim_guards(lock_path.parent, lock_name)

    for stage_path, suffix_token in expired_stages:
        with contextlib.suppress(OSError):
            _prune_verified_sidecar_dir(
                stage_path,
                lock_path=lock_path,
                expected_token=suffix_token,
                allow_empty=True,
            )

    for cleanup_dir in expired_cleanup_dirs:
        with contextlib.suppress(OSError):
            _remove_verified_cleanup_dir(
                cleanup_dir,
                lock_name=lock_name,
                expected_token=None,
                allow_empty=True,
            )

    if expired_cleanup_files:
        _prune_expired_cleanup_guard_files(lock_path.parent, lock_name, expired_cleanup_files)

    if not block_all_stale:
        for stale_path, suffix_token in expired_stales:
            if suffix_token in blocked_tokens:
                continue
            try:
                prune_guard = _publish_reclaim_guard(lock_path, suffix_token)
            except OSError:
                continue
            try:
                re_blocked, re_block_all = _scan_reclaim_guards(
                    lock_path.parent,
                    lock_name,
                    exclude_names=frozenset({prune_guard.name}),
                )
                if re_block_all or suffix_token in re_blocked:
                    continue
                with contextlib.suppress(OSError):
                    _prune_verified_sidecar_dir(
                        stale_path,
                        lock_path=lock_path,
                        expected_token=suffix_token,
                        allow_empty=False,
                    )
            finally:
                _unlink_reclaim_guard(prune_guard)


def _prune_expired_cleanup_guard_files(
    parent: Path, lock_name: str, cleanup_files: list[Path]
) -> None:
    if _PINNED_DIR_HANDLES:
        try:
            parent_fd = _open_parent_dir(parent)
        except OSError:
            return
        try:
            for file_path in cleanup_files:
                status, raw, _detail = _read_regular_file_fd(file_path.name, parent_fd)
                if (
                    status == "ok"
                    and raw is not None
                    and _parse_reclaim_guard(raw, expected_lock_name=lock_name) is not None
                ):
                    with contextlib.suppress(FileNotFoundError, OSError):
                        _retry_win_permission(
                            functools.partial(os.unlink, file_path.name, dir_fd=parent_fd)
                        )
        finally:
            os.close(parent_fd)
        return

    for file_path in cleanup_files:  # pragma: no cover -- Windows fallback
        status, raw, _detail = _read_regular_file_win(file_path)
        if (
            status == "ok"
            and raw is not None
            and _parse_reclaim_guard(raw, expected_lock_name=lock_name) is not None
        ):
            with contextlib.suppress(FileNotFoundError, OSError):
                st = os.lstat(file_path)
                if not _is_symlink_or_reparse_point(st) and stat.S_ISREG(st.st_mode):
                    _retry_win_permission(functools.partial(os.unlink, file_path))


# --- 1-syscall directory lock protocol ---


def _prepare_stage_dir(lock_path: Path, token: str) -> tuple[Path, os.stat_result]:
    stage_dir = lock_path.parent / f".{lock_path.name}{_STAGE_TAG}{token}"
    encoded = json.dumps(
        {
            "version": 2,
            "lock_name": lock_path.name,
            "token": token,
            **_owner_identity(),
            "acquired_at": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        sort_keys=True,
    ).encode("utf-8")
    os.mkdir(stage_dir)
    try:
        _write_bytes_create_only(stage_dir / OWNER_FILE_NAME, encoded)
        return stage_dir, os.lstat(stage_dir)
    except BaseException:
        with contextlib.suppress(OSError):
            _remove_flat_dir(stage_dir)
        raise


def _inspect_lock_path(lock_path: Path, *, raise_on_error: bool = False) -> _LockInspection:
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
            if exc.errno == errno.ELOOP:
                return _LockInspection(
                    kind="unexpected", detail="lock path is a symlink", not_a_dir=True
                )
            if raise_on_error:
                raise
            return _LockInspection(kind="unexpected", detail=str(exc))
        try:
            fst = os.fstat(dir_fd)
            status, owner, detail = _read_owner_file_fd(dir_fd)
            if not _dir_handle_matches_live_path(lock_path, dir_fd, fst, raise_on_error=True):
                return _LockInspection(kind="absent")
            if status != "ok" or owner is None:
                return _LockInspection(
                    "unexpected", fst.st_dev, fst.st_ino, fst.st_mtime, detail=detail
                )
            return _LockInspection("valid", fst.st_dev, fst.st_ino, fst.st_mtime, owner=owner)
        except FileNotFoundError:
            return _LockInspection(kind="absent")
        except OSError as exc:
            if raise_on_error:
                raise
            return _LockInspection(kind="unexpected", detail=str(exc))
        finally:
            os.close(dir_fd)

    try:  # pragma: no cover -- Windows fallback
        st = os.lstat(lock_path)
    except FileNotFoundError:
        return _LockInspection(kind="absent")
    except OSError as exc:
        if raise_on_error:
            raise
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
    status, raw, detail = _read_regular_file_win(rec_path)
    try:
        still_matches = _win_path_still_matches(lock_path, st, raise_on_error=True)
    except OSError as exc:
        if raise_on_error:
            raise
        return bad(str(exc))
    if not still_matches:
        return _LockInspection(kind="absent")
    if status == "missing":
        return bad(f"lock directory is missing {OWNER_FILE_NAME}")
    if status != "ok" or raw is None:
        return bad(detail)
    owner = _parse_owner_record(raw)
    return (
        _LockInspection("valid", st.st_dev, st.st_ino, st.st_mtime, owner=owner)
        if owner is not None
        else bad(f"invalid {OWNER_FILE_NAME}")
    )


def _refresh_verified_dead_dir_mtime(
    path: Path,
    *,
    expected_dev: int,
    expected_ino: int,
    expected_token: str,
    deadline: float | None = None,
    raise_on_error: bool = False,
) -> Literal["ok", "absent", "changed", "failed"]:
    """Refresh *path*'s mtime only while it still names the verified inode and token.

    Only ``FileNotFoundError`` returns ``"absent"``; ``ESTALE`` and all other
    I/O errors return ``"failed"`` (or propagate when *raise_on_error* is True).
    """
    if _PINNED_DIR_HANDLES and os.utime in os.supports_fd:
        try:
            dir_fd = _open_dir_nofollow(path)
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
            status, owner, detail = _read_owner_file_fd(dir_fd)
            if not _dir_handle_matches_live_path(path, dir_fd, fst, raise_on_error=True):
                return "changed"
            if status != "ok" or owner is None:
                if raise_on_error:
                    raise OSError(f"refusing to refresh lock path {path}: {detail}")
                return "failed"
            if owner.get("token") != expected_token:
                return "changed"
            _retry_win_permission(functools.partial(os.utime, dir_fd, None), deadline=deadline)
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
        st = os.lstat(path)
    except FileNotFoundError:
        return "absent"
    except OSError:
        if raise_on_error:
            raise
        return "failed"
    if _is_symlink_or_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
        if raise_on_error:
            raise NotADirectoryError(f"refusing to refresh non-directory lock path {path}")
        return "changed"
    if expected_ino != 0 and (st.st_dev, st.st_ino) != (expected_dev, expected_ino):
        return "changed"
    status, raw, detail = _read_regular_file_win(path / OWNER_FILE_NAME)
    try:
        still_matches = _win_path_still_matches(path, st, raise_on_error=True)
    except OSError:
        if raise_on_error:
            raise
        return "failed"
    if not still_matches:
        return "changed"
    if status != "ok" or raw is None:
        if raise_on_error:
            raise OSError(f"refusing to refresh lock path {path}: {detail}")
        return "failed"
    owner = _parse_owner_record(raw)
    if owner is None:
        if raise_on_error:
            raise OSError(f"refusing to refresh lock path {path}: invalid {OWNER_FILE_NAME}")
        return "failed"
    if owner.get("token") != expected_token:
        return "changed"
    try:
        if os.utime in os.supports_follow_symlinks:
            _retry_win_permission(
                functools.partial(os.utime, path, None, follow_symlinks=False), deadline=deadline
            )
        else:
            _retry_win_permission(functools.partial(os.utime, path, None), deadline=deadline)
        return "ok"
    except FileNotFoundError:
        return "absent"
    except OSError:
        if raise_on_error:
            raise
        return "failed"


def _quarantine_dead_lock(
    lock_path: Path, inspection: _LockInspection, *, deadline: float | None = None
) -> bool:
    if (token := inspection.safe_token) is None:
        return False
    tombstone = lock_path.parent / f".{lock_path.name}{_STALE_TAG}{token}"
    effective_deadline = time.monotonic() + _WIN_RETRY_S if deadline is None else deadline
    try:
        guard_path = _publish_reclaim_guard(lock_path, token, deadline=effective_deadline)
    except OSError as exc:
        log.debug("Could not publish reclaim guard for %s: %s", lock_path, exc)
        return False
    try:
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
            refresh = _refresh_verified_dead_dir_mtime(
                lock_path,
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
                os.rename(lock_path, tombstone)
            except FileNotFoundError:
                return True
            except PermissionError as exc:
                if (
                    sys.platform != "win32"
                    or (remaining := effective_deadline - time.monotonic()) <= 0
                ):
                    log.debug(
                        "Could not quarantine dead lock %s -> %s: %s", lock_path, tombstone, exc
                    )
                    return False
                time.sleep(min(_WIN_RETRY_POLL_S, remaining))
                continue
            except FileExistsError:
                return False
            except OSError as exc:
                log.debug("Could not quarantine dead lock %s -> %s: %s", lock_path, tombstone, exc)
                return False
            _touch_dir_nofollow(tombstone, deadline=effective_deadline)
            return True
    finally:
        _unlink_reclaim_guard(guard_path)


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
    lock_path: Path | str,
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    poll_interval: float = DEFAULT_POLL_INTERVAL_S,
    reclaim_dead: bool = True,
) -> DirLock:
    """Acquire an exclusive directory lock at *lock_path* and return a bound handle.

    Stages ``.<name>.stage-<token>/owner.json`` (with ``acquired_at`` stamped at
    staging time) and publishes it to *lock_path* in one atomic ``os.rename``
    syscall, refreshing *lock_path*'s mtime on commit. Relative paths are
    anchored at acquisition time without resolving symlinks.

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
    anchored_path = _validate_lock_path(lock_path)
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError(f"timeout must be a finite non-negative number, got {timeout!r}")
    if not math.isfinite(poll_interval) or poll_interval < 0:
        raise ValueError(
            f"poll_interval must be a finite non-negative number, got {poll_interval!r}"
        )
    anchored_path.parent.mkdir(parents=True, exist_ok=True)
    retention_s = max(QUARANTINE_RETENTION_S, timeout + QUARANTINE_RETENTION_S)
    deadline = time.monotonic() + timeout
    token = secrets.token_hex(12)
    stage_dir, stage_stat = _prepare_stage_dir(anchored_path, token)
    stage_consumed = False
    rename_attempted = False
    last_refresh_mono = time.monotonic()
    last_prune_mono: float | None = None
    post_deadline_quarantine_retries = 1

    def _timeout_err(insp: _LockInspection) -> LockTimeoutError:
        return LockTimeoutError(
            _format_timeout_message(
                anchored_path, timeout, insp, _probe_fs_now(anchored_path.parent)
            )
        )

    def _finish(dev: int, ino: int) -> DirLock:
        nonlocal stage_consumed
        stage_consumed = True
        lease = DirLock(lock_path=anchored_path, token=token, dev=dev, ino=ino)
        try:
            _touch_dir_nofollow(anchored_path)
            _prune_expired_sidecars(anchored_path, retention_s)
        except BaseException:
            with contextlib.suppress(OSError):
                lease.release()
            raise
        return lease

    try:
        while True:
            if (time.monotonic() - last_refresh_mono) >= _STAGE_REFRESH_INTERVAL_S:
                if not _touch_dir_nofollow(stage_dir):
                    token = secrets.token_hex(12)
                    stage_dir, stage_stat = _prepare_stage_dir(anchored_path, token)
                last_refresh_mono = time.monotonic()

            rename_attempted = True
            try:
                os.rename(stage_dir, anchored_path)
            except FileNotFoundError:
                if stage_dir.exists():
                    rename_attempted = False
                    raise
                # Lost NFSv3 RENAME reply recovery: check whether our rename committed.
                insp = _inspect_lock_path(anchored_path)
                if (
                    insp.kind == "valid"
                    and insp.owner is not None
                    and insp.owner.get("token") == token
                ):
                    return _finish(insp.dev, insp.ino)
                rename_attempted = False
                if time.monotonic() >= deadline:
                    raise _timeout_err(insp) from None
                token = secrets.token_hex(12)
                stage_dir, stage_stat = _prepare_stage_dir(anchored_path, token)
                last_refresh_mono = time.monotonic()
                continue
            except PermissionError as exc:
                if sys.platform != "win32":
                    raise
                rename_attempted = False
                insp = _inspect_lock_path(anchored_path)
                if insp.not_a_dir:
                    raise NotADirectoryError(
                        f"refusing to acquire lock path {anchored_path}: {insp.detail}"
                    ) from exc
                if (remaining := deadline - time.monotonic()) <= 0:
                    msg = f"could not acquire lock {anchored_path} within {timeout:g}s (transient permission error: {exc})"
                    raise LockTimeoutError(msg) from exc
                time.sleep(min(_WIN_RETRY_POLL_S, remaining))
                continue
            except NotADirectoryError:
                rename_attempted = False
                raise
            except OSError as exc:
                if not isinstance(exc, FileExistsError) and exc.errno not in {
                    errno.ENOTEMPTY,
                    errno.EEXIST,
                }:
                    raise
                rename_attempted = False
            else:
                return _finish(stage_stat.st_dev, stage_stat.st_ino)

            insp = _inspect_lock_path(anchored_path)
            if insp.not_a_dir:
                raise NotADirectoryError(
                    f"refusing to acquire lock path {anchored_path}: {insp.detail}"
                )
            if insp.kind == "absent":
                if time.monotonic() >= deadline:
                    raise _timeout_err(insp) from None
                continue
            if insp.kind == "unexpected":
                log.debug("Refusing to reclaim lock path %s: %s", anchored_path, insp.detail)
            elif (
                reclaim_dead
                and insp.owner is not None
                and _probe_owner_liveness(insp.owner) is False
            ):
                quarantined = _quarantine_dead_lock(anchored_path, insp, deadline=deadline)
                if not quarantined:
                    now = time.monotonic()
                    if (
                        last_prune_mono is None
                        or (now - last_prune_mono) >= _CONTENTION_PRUNE_INTERVAL_S
                    ):
                        _prune_expired_sidecars(
                            anchored_path,
                            retention_s,
                            exclude_names=frozenset({stage_dir.name}),
                        )
                        last_prune_mono = now
                        quarantined = _quarantine_dead_lock(anchored_path, insp, deadline=deadline)
                if quarantined:
                    if time.monotonic() < deadline:
                        continue
                    if post_deadline_quarantine_retries > 0:
                        post_deadline_quarantine_retries -= 1
                        continue

            if time.monotonic() >= deadline:
                raise _timeout_err(insp) from None
            remaining = deadline - time.monotonic()
            if remaining > 0 and poll_interval > 0:
                time.sleep(min(poll_interval, remaining))
    except BaseException:
        if rename_attempted and not stage_consumed:
            with contextlib.suppress(OSError):
                release_dir_lock(
                    anchored_path,
                    token=token,
                    expected_dev=stage_stat.st_dev if stage_stat.st_ino != 0 else None,
                    expected_ino=stage_stat.st_ino if stage_stat.st_ino != 0 else None,
                )
        raise
    finally:
        if not stage_consumed:
            with contextlib.suppress(OSError):
                _remove_verified_cleanup_dir(
                    stage_dir,
                    lock_name=anchored_path.name,
                    expected_token=token,
                    allow_empty=True,
                )


def release_dir_lock(
    lock_path: Path | str,
    *,
    token: str | None = None,
    expected_dev: int | None = None,
    expected_ino: int | None = None,
) -> bool:
    """Release *lock_path* via unified guarded, token-deterministic atomic rename.

    Every release (including self-release) publishes a ``.<name>.guard-<24hex>``
    hazard-pointer guard BEFORE final identity verification, renames *lock_path*
    to the deterministic tombstone ``.<name>.stale-<target_token>``, and
    immediately removes that tombstone via ``.<name>.clean-<24hex>`` only when
    a post-rename guard scan (excluding its own guard) confirms zero other
    guards targeting ``target_token`` and zero unreadable/malformed guards.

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
        ValueError: If *lock_path* has an invalid name.
        OSError: If *lock_path* is a symlink, non-directory, unreadable, hits an
            I/O error during verification/refresh/guard publication, or is a
            same-inode directory with missing/corrupt ``owner.json``.
    """
    anchored_path = _validate_lock_path(lock_path)
    with _serialize_in_process_release(anchored_path):
        effective_deadline = time.monotonic() + _WIN_RETRY_S
        insp = _inspect_lock_path(anchored_path, raise_on_error=True)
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
            raise OSError(f"refusing to release lock path {anchored_path}: {insp.detail}")
        if (
            expected_dev is not None
            and expected_ino is not None
            and (insp.dev, insp.ino) != (expected_dev, expected_ino)
        ):
            return False
        if token is not None and (insp.owner is None or insp.owner.get("token") != token):
            return False

        suffix = (
            token if (token is not None and _SAFE_TOKEN_RE.fullmatch(token)) else insp.safe_token
        )
        if suffix is None:
            raise OSError(f"refusing to release lock path {anchored_path}: invalid owner token")
        tombstone = anchored_path.parent / f".{anchored_path.name}{_STALE_TAG}{suffix}"
        target_dev = (
            expected_dev
            if (expected_dev is not None and expected_ino is not None)
            else (insp.dev if insp.ino != 0 else None)
        )
        target_ino = (
            expected_ino
            if (expected_dev is not None and expected_ino is not None)
            else (insp.ino if insp.ino != 0 else None)
        )

        # Unified guarded transition for EVERY release (both self and cross-process):
        # publish guard BEFORE final identity verification so any concurrent release
        # or reclaimer sees our guard and retains .stale-<suffix>.
        guard_path = _publish_reclaim_guard(anchored_path, suffix, deadline=effective_deadline)
        try:
            while True:
                cur_insp = _inspect_lock_path(anchored_path, raise_on_error=True)
                if cur_insp.kind == "absent":
                    return False
                if cur_insp.kind == "unexpected":
                    if (
                        target_dev is not None
                        and target_ino is not None
                        and cur_insp.ino != 0
                        and (cur_insp.dev, cur_insp.ino) != (target_dev, target_ino)
                    ):
                        return False
                    raise OSError(
                        f"refusing to release lock path {anchored_path}: {cur_insp.detail}"
                    )
                if cur_insp.safe_token != suffix:
                    return False
                if (
                    target_dev is not None
                    and target_ino is not None
                    and (cur_insp.dev, cur_insp.ino) != (target_dev, target_ino)
                ):
                    return False
                try:
                    os.lstat(tombstone)
                except FileNotFoundError:
                    pass
                else:
                    return False
                refresh = _refresh_verified_dead_dir_mtime(
                    anchored_path,
                    expected_dev=cur_insp.dev,
                    expected_ino=cur_insp.ino,
                    expected_token=suffix,
                    deadline=effective_deadline,
                    raise_on_error=True,
                )
                if refresh in {"absent", "changed"}:
                    return False
                if refresh != "ok":
                    raise OSError(f"failed to refresh lock directory mtime for {anchored_path}")
                try:
                    os.rename(anchored_path, tombstone)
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

                # Post-rename guard scan (excluding our own guard): only remove
                # .stale-<suffix> immediately when zero other guards target suffix
                # and no guard was unreadable/malformed.
                blocked_tokens, block_all_stale = _scan_reclaim_guards(
                    anchored_path.parent,
                    anchored_path.name,
                    exclude_names=frozenset({guard_path.name}),
                )
                if block_all_stale or suffix in blocked_tokens:
                    _touch_dir_nofollow(tombstone, deadline=effective_deadline)
                    return True

                cleanup_path = (
                    anchored_path.parent
                    / f".{anchored_path.name}{_CLEAN_TAG}{secrets.token_hex(12)}"
                )
                try:
                    _retry_win_permission(
                        functools.partial(os.rename, tombstone, cleanup_path),
                        deadline=effective_deadline,
                    )
                except FileNotFoundError:
                    return True
                except OSError:
                    log.warning(
                        "Failed to detach released lock directory %s", tombstone, exc_info=True
                    )
                    return True
                try:
                    if (
                        cur_insp.owner is not None
                        and cur_insp.owner.get("lock_name") == anchored_path.name
                    ):
                        _remove_verified_cleanup_dir(
                            cleanup_path,
                            lock_name=anchored_path.name,
                            expected_token=suffix,
                            allow_empty=False,
                        )
                    else:
                        _remove_released_legacy_cleanup_dir(
                            cleanup_path,
                            lock_name=anchored_path.name,
                            expected_token=suffix,
                        )
                except OSError:
                    log.warning(
                        "Failed to remove detached lock directory %s", cleanup_path, exc_info=True
                    )
                return True
        finally:
            _unlink_reclaim_guard(guard_path)


@contextlib.contextmanager
def dir_lock(
    lock_path: Path | str,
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
            log.debug("Could not release lock %s", lease.lock_path, exc_info=True)


# Compatibility aliases
MkdirLockTimeoutError = LockTimeoutError
MkdirLockLease = DirLock
acquire_mkdir_lock = acquire_dir_lock
release_mkdir_lock = release_dir_lock
mkdir_lock = dir_lock
