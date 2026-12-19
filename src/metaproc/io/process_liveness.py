"""Scoped process identity and liveness probes for cross-host lock and lease safety.

Never uses ``os.kill(pid, 0)`` (on Windows, CPython maps signal ``0`` to
``CTRL_C_EVENT``). Instead, probes local process liveness strictly through
``psutil`` after verifying that the recorded owner belongs to the local host,
boot session, and Linux PID namespace.

Process identity never depends on the current wall clock. On Linux a record
carries ``start_ticks``, the process start time in clock ticks since boot from
``/proc/<pid>/stat``, which a clock step cannot change. On macOS the start time
is the kernel's stored value rather than psutil's clock-adjusted one. Wall-clock
``create_time`` comparison remains only as the fallback for records and
platforms that have no clock-independent value.

A record from an earlier boot of this machine (same host name and machine id,
a different boot-session UUID) belongs to a process that no longer exists, so it
is proven dead. Records from another host, another PID namespace of this boot,
or an unprovable scope stay unknown and are never treated as dead.
"""

from __future__ import annotations

import functools
import math
import os
import platform
import re
import struct
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil

PROCESS_CREATE_TIME_TOLERANCE_S = 1.0
BOOT_TIME_FALLBACK_TOLERANCE_S = 5
_BOOT_FALLBACK_PREFIX = "boot:"
# Default host names that unrelated machines share, so a match proves nothing.
_GENERIC_HOST_NAMES = frozenset(
    {"localhost", "localhost.localdomain", "localhost6", "localhost6.localdomain6"}
)
_LINUX_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
_LINUX_MACHINE_ID_PATHS = (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id"))
_LINUX_MACHINE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_LINUX_PIDNS_PATH = "/proc/self/ns/pid"
# struct proc_bsdinfo from <sys/proc_info.h>: PROC_PIDTBSDINFO, 136 bytes on arm64 and
# x86_64, with pbi_status at offset 4 and pbi_start_tvsec/pbi_start_tvusec at 120.
_MACOS_PROC_PIDTBSDINFO = 3
_MACOS_PROC_BSDINFO_SIZE = 136
_MACOS_PBI_START_OFFSET = 120


@dataclass(frozen=True)
class ProcessIdentity:
    """Host- and boot-scoped identity of a process for lock/lease ownership."""

    host: str
    boot_id: str | None
    pidns: str | None
    pid: int
    create_time: float | None
    machine_id: str | None = None
    start_ticks: int | None = None


def local_host() -> str:
    """Return the local host node name."""
    return platform.node()


def _import_ctypes() -> Any | None:
    try:
        import ctypes  # noqa: PLC0415 -- keep module importable when _ctypes is absent
    except ImportError:
        return None
    return ctypes


def _detect_macos_boot_id() -> str | None:
    """Read ``kern.bootsessionuuid`` via ``sysctlbyname`` without spawning a subprocess."""
    ctypes = _import_ctypes()
    if ctypes is None:
        return None
    try:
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


def _detect_macos_host_uuid() -> str | None:
    """Read the hardware host UUID with ``gethostuuid(3)``, or ``None``."""
    ctypes = _import_ctypes()
    if ctypes is None:
        return None
    try:
        libc = ctypes.CDLL(None)
        gethostuuid = libc.gethostuuid
        gethostuuid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        gethostuuid.restype = ctypes.c_int
        buf = ctypes.create_string_buffer(16)
        wait = (ctypes.c_long * 2)(1, 0)  # struct timespec: wait at most 1 s
        if gethostuuid(buf, ctypes.byref(wait)) != 0:
            return None
        raw = bytes(buf.raw[:16])
    except Exception:  # noqa: BLE001 -- platform/ctypes probe falls back cleanly
        return None
    if raw == bytes(16):
        return None
    return str(uuid.UUID(bytes=raw))


def _detect_machine_id() -> str | None:
    """Return a stable per-machine identifier that survives reboots, or ``None``."""
    if sys.platform.startswith("linux"):
        for path in _LINUX_MACHINE_ID_PATHS:
            try:
                value = path.read_text(encoding="utf-8").strip().lower()
            except OSError:
                continue
            if _LINUX_MACHINE_ID_RE.fullmatch(value):
                return value
        return None
    if sys.platform == "darwin":
        return _detect_macos_host_uuid()
    return None


@functools.lru_cache(maxsize=1)
def _cached_machine_id() -> str | None:
    return _detect_machine_id()


def local_machine_id() -> str | None:
    """Return this machine's stable identifier (cached once per process).

    Linux reads ``/etc/machine-id`` (or the D-Bus copy); macOS reads the hardware
    host UUID. Other platforms, and machines without one, return ``None``.
    """
    return _cached_machine_id()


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


def is_previous_boot_of_local_machine(
    *,
    host: str | None,
    machine_id: str | None,
    boot_id: str | None,
) -> bool:
    """Return whether a record proves its process ran in an earlier boot of this machine.

    True only when the recorded host name equals this host's, the recorded machine
    id equals this machine's (two machines that both have none compare by host name
    alone), and both boot ids are boot-session UUIDs that differ. Every process of an
    earlier boot has exited, whatever its PID namespace. ``boot:<int>`` fallback ids
    are derived from the wall clock, so a mismatch between them proves nothing.
    Generic host names (``localhost`` and its variants) never qualify, as in strif's
    ``dir_lock``: unrelated machines share them.
    """
    current_boot = local_boot_id()
    if not host or host != local_host() or host.lower() in _GENERIC_HOST_NAMES:
        return False
    if machine_id != local_machine_id():
        return False
    if boot_id is None or current_boot is None:
        return False
    if boot_id.startswith(_BOOT_FALLBACK_PREFIX) or current_boot.startswith(_BOOT_FALLBACK_PREFIX):
        return False
    return boot_id != current_boot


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
    """Parse a finite float value, rejecting booleans, NaN, and infinities."""
    if value is None or isinstance(value, bool):
        return None
    parsed: float
    if isinstance(value, int | float):
        parsed = float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value)
        except ValueError:
            return None
    else:
        return None
    return parsed if math.isfinite(parsed) else None


def parse_start_ticks(value: object) -> int | None:
    """Parse a recorded ``start_ticks`` value: a non-negative ``int``, never a boolean."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _parse_linux_start_ticks(raw: str) -> int | None:
    """Return field 22 (``starttime``) of a ``/proc/<pid>/stat`` line, or ``None``."""
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    fields = raw[rparen + 2 :].split()
    if len(fields) < 20:
        return None
    try:
        ticks = int(fields[19])
    except ValueError:
        return None
    return ticks if ticks >= 0 else None


def process_start_ticks(pid: int | None) -> int | None:
    """Return a process's start time in clock ticks since boot (Linux only), or ``None``.

    The value comes from ``/proc/<pid>/stat`` and never changes for the life of the
    process, unlike ``psutil.Process.create_time()``, which adds the current
    ``btime`` and so moves when the wall clock is stepped.
    """
    if pid is None or isinstance(pid, bool) or pid <= 0:
        return None
    if not sys.platform.startswith("linux"):
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return _parse_linux_start_ticks(raw)


@functools.lru_cache(maxsize=1)
def _macos_libc() -> Any | None:
    ctypes = _import_ctypes()
    if ctypes is None:
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        libc.proc_pidinfo.restype = ctypes.c_int
    except OSError, AttributeError:
        return None
    return libc


def _macos_process_start_time(pid: int) -> float | None:
    """Return the kernel's stored start time for *pid* on macOS, or ``None``.

    psutil adjusts this value by any boot-time change it observed since it was
    imported, so the same process reads differently before and after a clock step.
    The stored value never changes.
    """
    ctypes = _import_ctypes()
    libc = _macos_libc()
    if ctypes is None or libc is None:
        return None
    try:
        buf = ctypes.create_string_buffer(_MACOS_PROC_BSDINFO_SIZE)
        size = int(
            libc.proc_pidinfo(pid, _MACOS_PROC_PIDTBSDINFO, 0, buf, _MACOS_PROC_BSDINFO_SIZE)
        )
        if size < _MACOS_PROC_BSDINFO_SIZE:
            return None
        sec, usec = struct.unpack_from("@QQ", buf, _MACOS_PBI_START_OFFSET)
    except Exception:  # noqa: BLE001 -- platform/ctypes probe falls back cleanly
        return None
    return float(sec) + float(usec) / 1_000_000.0


def process_create_time(pid: int | None) -> float | None:
    """Return a process's start time in seconds since the epoch, or ``None`` if unavailable.

    On macOS this is the kernel's stored start time, which a clock step cannot change.
    Elsewhere it is ``psutil.Process(pid).create_time()``; on Linux that value moves
    with the wall clock, so it is only the fallback for :func:`process_start_ticks`.
    """
    if pid is None or isinstance(pid, bool) or pid <= 0:
        return None
    if sys.platform == "darwin":
        stored = _macos_process_start_time(pid)
        if stored is not None:
            return stored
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
        machine_id=local_machine_id(),
        start_ticks=process_start_ticks(pid),
    )


def process_identity_matches(
    pid: int,
    *,
    create_time: object = None,
    start_ticks: object = None,
) -> bool | None:
    """Compare a recorded start identity with the process that now holds *pid*.

    Returns ``True`` when the identity matches (or nothing was recorded to compare),
    ``False`` when a later process has reused *pid*, and ``None`` when the record
    cannot belong to any process that held *pid*: a recorded start later than the
    live process's start, which only a corrupt record can produce.

    ``start_ticks`` is compared exactly when both sides have it. Otherwise
    ``create_time`` is compared within :data:`PROCESS_CREATE_TIME_TOLERANCE_S`.
    """
    expected_ticks = parse_start_ticks(start_ticks)
    if expected_ticks is not None:
        actual_ticks = process_start_ticks(pid)
        if actual_ticks is not None:
            if actual_ticks == expected_ticks:
                return True
            return False if expected_ticks < actual_ticks else None
    expected_create_time = parse_float(create_time)
    if expected_create_time is not None:
        actual_create_time = process_create_time(pid)
        if (
            actual_create_time is not None
            and abs(actual_create_time - expected_create_time) > PROCESS_CREATE_TIME_TOLERANCE_S
        ):
            return False
    return True


def probe_local_pid(
    pid: int,
    *,
    create_time: object = None,
    start_ticks: object = None,
) -> bool | None:
    """Probe a local PID: ``True`` alive, ``False`` proven dead or reused, ``None`` unknown."""
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
    except psutil.NoSuchProcess, psutil.ZombieProcess:
        return False
    except psutil.AccessDenied:
        return True
    except OSError:
        return True
    return process_identity_matches(pid, create_time=create_time, start_ticks=start_ticks)


def is_local_pid_alive(
    pid: object,
    *,
    create_time: float | None = None,
    start_ticks: int | None = None,
) -> bool:
    """Check whether a local PID is alive, failing closed on permission denial.

    - Booleans and ``pid <= 0`` return ``False``.
    - ``NoSuchProcess``, ``ZombieProcess``, or zombie status return ``False``.
    - ``AccessDenied`` returns ``True`` (the process exists; fail closed).
    - When *start_ticks* or *create_time* is supplied, a process that reused the PID
      returns ``False`` (see :func:`process_identity_matches`).
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    return probe_local_pid(pid, create_time=create_time, start_ticks=start_ticks) is not False


def probe_process_liveness(
    *,
    pid: object,
    host: str | None,
    boot_id: str | None = None,
    pidns: str | None = None,
    create_time: float | None = None,
    machine_id: str | None = None,
    start_ticks: object = None,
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
        - ``False`` when the process is proven dead: it matches local scope and is
          gone or its PID was reused, or the record comes from an earlier boot of
          this machine (:func:`is_previous_boot_of_local_machine`).
        - ``None`` ("unknown", never "dead") when host, boot session, or PID
          namespace is missing (under strict scope) or mismatches local scope
          without proving an earlier boot, or when *pid* is not a positive
          integer.
    """
    if host:
        if host != local_host():
            return None
    elif require_host:
        return None

    current_boot = local_boot_id()
    if boot_id is not None:
        if not boot_ids_match(boot_id, current_boot):
            if is_previous_boot_of_local_machine(host=host, machine_id=machine_id, boot_id=boot_id):
                return False
            return None
    elif require_boot_id and current_boot is not None:
        return None

    current_pidns = local_pidns()
    if pidns is not None:
        if current_pidns is None or pidns != current_pidns:
            return None
    elif require_pidns and current_pidns is not None:
        return None

    parsed_pid = parse_pid(pid) if isinstance(pid, int) else None
    if parsed_pid is None:
        return None
    return probe_local_pid(parsed_pid, create_time=create_time, start_ticks=start_ticks)
