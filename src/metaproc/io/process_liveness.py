"""Scoped process identity and liveness probes for cross-host lock and lease safety.

Never uses ``os.kill(pid, 0)`` (on Windows, CPython maps signal ``0`` to
``CTRL_C_EVENT``). Instead, probes local process liveness strictly through
``psutil`` after verifying that the recorded owner belongs to the local host,
boot session, and Linux PID namespace.
"""

from __future__ import annotations

import functools
import math
import os
import platform
import sys
from dataclasses import dataclass
from pathlib import Path

import psutil

PROCESS_CREATE_TIME_TOLERANCE_S = 1.0
BOOT_TIME_FALLBACK_TOLERANCE_S = 5
_BOOT_FALLBACK_PREFIX = "boot:"
_LINUX_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
_LINUX_PIDNS_PATH = "/proc/self/ns/pid"


@dataclass(frozen=True)
class ProcessIdentity:
    """Host- and boot-scoped identity of a process for lock/lease ownership."""

    host: str
    boot_id: str | None
    pidns: str | None
    pid: int
    create_time: float | None


def local_host() -> str:
    """Return the local host node name."""
    return platform.node()


def _detect_macos_boot_id() -> str | None:
    """Read ``kern.bootsessionuuid`` via ``sysctlbyname`` without spawning a subprocess."""
    try:
        import ctypes  # noqa: PLC0415 -- keep module importable when _ctypes is absent

        libc = ctypes.CDLL(None)
        sysctlbyname = libc.sysctlbyname
        sysctlbyname.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        sysctlbyname.restype = ctypes.c_int

        name = b"kern.bootsessionuuid"
        size = ctypes.c_size_t(0)
        if sysctlbyname(name, None, ctypes.byref(size), None, 0) != 0 or size.value == 0:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if sysctlbyname(name, buf, ctypes.byref(size), None, 0) != 0:
            return None
        value = buf.value.decode("utf-8", errors="replace").strip()
        return value or None
    except Exception:  # noqa: BLE001 -- platform/ctypes probe falls back cleanly
        return None


def _detect_boot_id() -> str | None:
    """Determine a boot-session identifier for this host."""
    try:
        if _LINUX_BOOT_ID_PATH.is_file():
            boot_id = _LINUX_BOOT_ID_PATH.read_text(encoding="utf-8").strip()
            if boot_id:
                return boot_id
    except OSError:
        pass

    if sys.platform == "darwin":
        macos_boot_id = _detect_macos_boot_id()
        if macos_boot_id:
            return macos_boot_id

    try:
        return f"{_BOOT_FALLBACK_PREFIX}{int(psutil.boot_time())}"
    except Exception:  # noqa: BLE001 -- defensive fallback when boot_time is unavailable
        return None


@functools.lru_cache(maxsize=1)
def _cached_boot_id() -> str | None:
    return _detect_boot_id()


def local_boot_id() -> str | None:
    """Return this host's boot-session identifier (cached once per process)."""
    return _cached_boot_id()


def boot_ids_match(recorded: str | None, current: str | None) -> bool:
    """Compare boot-session identifiers, tolerating ±5s jitter on ``boot:<int>`` fallbacks.

    UUID boot IDs (Linux ``/proc/sys/kernel/random/boot_id`` and macOS
    ``kern.bootsessionuuid``) require exact string equality. Fallback tokens
    derived from ``psutil.boot_time()`` (used on Windows) can jitter by ±1s
    across processes or small NTP slews, so they match within
    :data:`BOOT_TIME_FALLBACK_TOLERANCE_S`.
    """
    if recorded is None or current is None:
        return False
    if recorded == current:
        return True
    if recorded.startswith(_BOOT_FALLBACK_PREFIX) and current.startswith(_BOOT_FALLBACK_PREFIX):
        try:
            rec_ts = int(recorded[len(_BOOT_FALLBACK_PREFIX) :])
            cur_ts = int(current[len(_BOOT_FALLBACK_PREFIX) :])
        except ValueError:
            return False
        return abs(rec_ts - cur_ts) <= BOOT_TIME_FALLBACK_TOLERANCE_S
    return False


def local_pidns() -> str | None:
    """Return the Linux PID namespace symlink target, or ``None`` off Linux."""
    try:
        value = os.readlink(_LINUX_PIDNS_PATH)
    except OSError:
        return None
    return value or None


def parse_pid(value: object) -> int | None:
    """Parse a positive integer PID, rejecting booleans and non-positive values."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = int(stripped)
        except ValueError:
            return None
        return parsed if parsed > 0 else None
    return None


def parse_float(value: object) -> float | None:
    """Parse a finite float value, rejecting booleans, NaN, infinities, and overflow."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float | str):
        try:
            parsed = float(value)
        except ValueError, OverflowError:
            return None
    else:
        return None
    return parsed if math.isfinite(parsed) else None


def process_create_time(pid: int | None) -> float | None:
    """Return ``psutil.Process(pid).create_time()`` or ``None`` if unavailable."""
    if pid is None or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        return float(psutil.Process(pid).create_time())
    except psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied, OSError:
        return None


def current_process_identity() -> ProcessIdentity:
    """Capture the current process's scoped ownership identity."""
    pid = os.getpid()
    return ProcessIdentity(
        host=local_host(),
        boot_id=local_boot_id(),
        pidns=local_pidns(),
        pid=pid,
        create_time=process_create_time(pid),
    )


def is_local_pid_alive(pid: object, *, create_time: float | None = None) -> bool:
    """Check whether a local PID is alive, failing closed on permission denial.

    - Booleans and ``pid <= 0`` return ``False``.
    - ``NoSuchProcess``, ``ZombieProcess``, or zombie status return ``False``.
    - ``AccessDenied`` returns ``True`` (the process exists; fail closed).
    - When *create_time* is supplied, requires the process's start timestamp to
      match within :data:`PROCESS_CREATE_TIME_TOLERANCE_S` so recycled PIDs
      return ``False``.
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    expected_create_time = parse_float(create_time)
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if expected_create_time is not None:
            actual_create_time = float(proc.create_time())
            if abs(actual_create_time - expected_create_time) > PROCESS_CREATE_TIME_TOLERANCE_S:
                return False
        return True
    except psutil.NoSuchProcess, psutil.ZombieProcess:
        return False
    except psutil.AccessDenied:
        return True
    except OSError:
        return True


def probe_process_liveness(
    *,
    pid: object,
    host: str | None,
    boot_id: str | None = None,
    pidns: str | None = None,
    create_time: float | None = None,
    require_host: bool = True,
    require_boot_id: bool = True,
    require_pidns: bool = True,
) -> bool | None:
    """Probe whether a recorded process is alive within the local scope.

    By default, strict scope checks fail closed (returning ``None``) whenever
    *host*, *boot_id* (when :func:`local_boot_id` is available), or *pidns*
    (when :func:`local_pidns` is available on Linux) is missing or does not
    match the local scope. Callers reading legacy v1 records that predate
    boot/pidns metadata may pass ``require_boot_id=False, require_pidns=False``.

    Returns:
        - ``True`` when the process matches local scope and is alive (or fails
          closed on ``AccessDenied``).
        - ``False`` when the process matches local scope and is proven dead (or
          has a boolean / non-positive PID).
        - ``None`` ("unknown", never "dead") when host, boot session, or PID
          namespace is missing (under strict scope) or mismatches local scope,
          or when *pid* is ``None``.
    """
    if host:
        if host != local_host():
            return None
    elif require_host:
        return None

    current_boot = local_boot_id()
    if boot_id is not None:
        if not boot_ids_match(boot_id, current_boot):
            return None
    elif require_boot_id and current_boot is not None:
        return None

    current_pidns = local_pidns()
    if pidns is not None:
        if current_pidns is None or pidns != current_pidns:
            return None
    elif require_pidns and (sys.platform.startswith("linux") or current_pidns is not None):
        return None

    if isinstance(pid, bool):
        return False
    if pid is None:
        return None
    if not isinstance(pid, int) or pid <= 0:
        return False
    return is_local_pid_alive(pid, create_time=create_time)
