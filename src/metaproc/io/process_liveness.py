"""Scoped process identity and liveness probes for cross-host lock and lease safety.

Probes local process liveness through ``psutil``, only after verifying that the
recorded owner belongs to the local scope. On Linux and macOS, a PID that psutil
cannot see is confirmed with ``os.kill(pid, 0)``, because ``/proc`` can hide another
user's live process (``hidepid=2``). Windows never uses ``os.kill(pid, 0)``: CPython
maps signal ``0`` to ``CTRL_C_EVENT`` there.

The rule is the one strif's ``mkdir_locking`` applies to lock owners (``mkdir_lock/v1.0``,
rule 6 of its reference), so locks, orchestrator leases, and host slots judge one
owner the same way:

- **Current boot.** A record is judged by PID and start time only when its host
  name, machine id, boot id, Linux PID namespace, and Linux time namespace all
  equal this process's, and ``/proc`` belongs to this process's own PID
  namespace. Anything else is unknown, never dead.
- **Earlier boot.** A record is proven dead without probing its PID only when its
  host name equals this host's and is neither empty nor generic, its machine id is
  known and equal, its PID namespace matches as above and on Linux is the initial
  one (the host's own, never a container's or a WSL2 distribution's), and both boot
  ids are exact kernel boot ids that differ. A boot id is exact only in the form the
  platform's kernel reports it: a lower-case hyphenated UUID on Linux, an upper-case
  one on macOS. Any other boot mismatch is unknown.
- **Process probe.** A PID that no process has, or a zombie, is dead, except that on
  Linux a thread-group leader that exited while its other threads still run belongs
  to a live process. A process that exists but cannot be inspected is alive.
- **Instance id.** A deployment may set strif's ``STRIF_LOCK_INSTANCE_ID``, under the
  contract in strif's reference (Instance IDs):
  https://github.com/jlevy/strif/blob/master/docs/mkdir-lock-reference.md#instance-ids
  Records then carry the id. A record under the reader's own id is in scope by that id
  alone (host name and machine id are not compared), and is dead without a probe when
  it names another exact boot id or another PID namespace: an earlier run of the
  reader's instance. Without an id on both sides, the id plays no part.

Process identity never depends on the current wall clock. On Linux a record
carries ``start_ticks``, the process start time in clock ticks since boot from
``/proc/<pid>/stat``, which a clock step cannot change but which is shown relative
to the reader's time namespace, so ticks are compared only within one. On macOS
the start time is the kernel's stored value rather than psutil's clock-adjusted
one. Wall-clock ``create_time`` comparison remains only as the fallback for
records and platforms that have no clock-independent value.

The machine id is never recorded raw (``machine-id(5)`` asks applications not to
expose it): records hold the first 32 hex digits of HMAC-SHA256 keyed by the
platform identifier, the same derivation as strif's ``mkdir_locking``.

Records written by metaproc v0.7.0 carry none of the scope fields. Callers probe
them leniently (``require_*=False``), as v0.7.0 did, by PID and wall-clock start time.
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import logging
import math
import os
import platform
import re
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import psutil
from strif import LOCK_INSTANCE_ID_ENV

log = logging.getLogger(__name__)

PROCESS_CREATE_TIME_TOLERANCE_S = 1.0
BOOT_TIME_FALLBACK_TOLERANCE_S = 5
_BOOT_FALLBACK_PREFIX = "boot:"
# Node names that unrelated machines share, so a match proves nothing: the localhost
# names, and `(none)`, the name the Linux kernel reports until something sets one.
_GENERIC_HOST_NAMES = frozenset(
    {"localhost", "localhost.localdomain", "localhost6", "localhost6.localdomain6", "(none)"}
)
# An exact boot id is the kernel's own text: a hyphenated 8-4-4-4-12 UUID, in lower case on
# Linux (`/proc/sys/kernel/random/boot_id`) and in upper case on macOS
# (`kern.bootsessionuuid`). The same boot written any other way is not exact.
_LINUX_BOOT_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_MACOS_BOOT_ID_RE = re.compile(r"[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}")
# The largest PID a platform can have; `os.kill` raises `OverflowError` above the POSIX one.
_MAX_POSIX_PID = 0x7FFF_FFFF
_MAX_WINDOWS_PID = 0xFFFF_FFFF
_LINUX_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
_LINUX_MACHINE_ID_PATHS = (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id"))
_LINUX_MACHINE_ID_RE = re.compile(rb"^[0-9a-f]{32}$")
_LINUX_PIDNS_PATH = "/proc/self/ns/pid"
# The kernel's initial PID namespace (PROC_PID_INIT_INO), the host's own. Only records
# written and read there can prove an earlier boot on Linux: containers started from one
# image share a machine id, and a container recreated after a reboot can show the same
# namespace inode number, so a container's host name would be the only proof left.
_LINUX_INITIAL_PIDNS = "pid:[4026531836]"
_LINUX_TIMENS_PATH = "/proc/self/ns/time"
_LINUX_SELF_STATUS_PATH = "/proc/self/status"
# The recorded machine id: an application-specific keyed hash of the platform's machine
# identifier, never the identifier itself (the construction of systemd's
# sd_id128_get_machine_app_specific). The key and message are strif's `mkdir_locking` ones, so
# a lease, a slot, and a strif lock written on one machine record the same value.
_MACHINE_ID_HMAC_MESSAGE = b"strif.mkdir_lock/v1.0 machine_id"
_MACHINE_ID_HEX_CHARS = 32
_WIN_MACHINE_GUID_KEY = r"SOFTWARE\Microsoft\Cryptography"
# strif's rule for an instance id (`mkdir_lock/v1.0` owner schema and Instance IDs): its
# text rule (1 to 255 code points, none of them a C0 or C1 control, DEL, surrogate, line or
# paragraph separator, or bidirectional formatting control), not blank, and no unexpanded
# Kubernetes `$(NAME)` or shell `${NAME}` reference.
_MAX_INSTANCE_ID_CHARS = 255
_FORBIDDEN_TEXT_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)
_UNEXPANDED_REFERENCE_RE = re.compile(r"\$\([A-Za-z_][A-Za-z0-9_]*\)|\$\{[A-Za-z_][A-Za-z0-9_]*\}")

OwnerScope = Literal["local", "earlier_boot", "earlier_run", "unknown"]
"""Where a recorded owner ran, as far as this process can tell (see :func:`owner_scope`)."""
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
    timens: str | None = None
    instance_id: str | None = None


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


def _detect_macos_host_uuid() -> bytes | None:
    """Read the hardware UUID (``IOPlatformUUID``) with ``gethostuuid(3)``, or ``None``.

    Returned as strif does: the uppercase hyphenated UUID, ASCII-encoded.
    """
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
    h = raw.hex().upper()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}".encode("ascii")


def _platform_machine_id() -> bytes | None:
    """Return this machine's platform identifier as read, stripped, or ``None``.

    Linux reads ``/etc/machine-id``, else ``/var/lib/dbus/machine-id``, and skips an
    uninitialized (empty, ``uninitialized``, or all-zero) value; macOS reads the
    hardware UUID (``gethostuuid()``) as an uppercase hyphenated UUID; Windows reads
    ``MachineGuid``. Other platforms return ``None``. These bytes are only ever used as
    an HMAC key (:func:`hash_machine_id`) and are never recorded.
    """
    if sys.platform.startswith("linux"):
        for path in _LINUX_MACHINE_ID_PATHS:
            try:
                value = path.read_bytes().strip()
            except OSError:
                continue
            if _LINUX_MACHINE_ID_RE.fullmatch(value) and value.strip(b"0"):
                return value
        return None
    if sys.platform == "darwin":
        return _detect_macos_host_uuid()
    if sys.platform == "win32":
        return _detect_windows_machine_guid()
    return None


def _detect_windows_machine_guid() -> bytes | None:
    """Read ``MachineGuid`` from the 64-bit registry view, UTF-8 encoded, or ``None``.

    metaproc does not support Windows; this keeps the derivation identical to strif's on
    every platform, so the two record the same machine id.
    """
    if sys.platform != "win32":
        return None
    try:
        import winreg  # noqa: PLC0415 -- Windows-only module

        access = winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _WIN_MACHINE_GUID_KEY, 0, access) as key:
            value, _kind = winreg.QueryValueEx(key, "MachineGuid")
    except ImportError, OSError:
        return None
    if isinstance(value, str) and (stripped := value.strip()):
        return stripped.encode("utf-8")
    return None


def hash_machine_id(platform_id: bytes) -> str:
    """Return the recorded machine id for a platform identifier.

    The first 32 hex digits of HMAC-SHA256 keyed by *platform_id* over
    ``strif.mkdir_lock/v1.0 machine_id``: equal identifiers give equal values, and the
    value does not reveal the identifier.
    """
    digest = hmac.digest(platform_id, _MACHINE_ID_HMAC_MESSAGE, hashlib.sha256)
    return digest.hex()[:_MACHINE_ID_HEX_CHARS]


@functools.lru_cache(maxsize=1)
def _cached_machine_id() -> str | None:
    platform_id = _platform_machine_id()
    return hash_machine_id(platform_id) if platform_id else None


def local_machine_id() -> str | None:
    """Return this machine's recorded machine id (cached once per process).

    A keyed hash of ``/etc/machine-id`` (or the D-Bus copy) on Linux and of the
    hardware UUID on macOS (``MachineGuid`` on Windows; see :func:`hash_machine_id`).
    Other platforms, and machines without an initialized identifier, return ``None``.
    """
    return _cached_machine_id()


def local_instance_id() -> str | None:
    """Return this process's instance id from ``STRIF_LOCK_INSTANCE_ID``, or ``None``.

    The variable is strif's (``strif.LOCK_INSTANCE_ID_ENV``), so one deployment setting
    reaches strif's locks and metaproc's leases and slots alike. Unset or empty means no
    instance id. Read on every call, as strif does, and validated by strif's rule
    (:func:`_validate_instance_id`): an invalid value raises ``ValueError``, so a writer
    fails before it records anything.
    """
    raw = os.environ.get(LOCK_INSTANCE_ID_ENV) or None
    return None if raw is None else _validate_instance_id(raw)


# Errors for invalid ids this process has already warned about (`_judging_instance_id`).
_warned_instance_ids: set[str] = set()


def _judging_instance_id() -> str | None:
    """Return this process's instance id for judging a record; an invalid one counts as unset.

    Judging only reads, so an invalid ``STRIF_LOCK_INSTANCE_ID`` in an operator's shell
    must not crash ``metaproc status``, ``pulse`` or ``pool host-slots``. It is reported
    once per value with a warning and treated as unset, the stricter default. A writer
    still fails before it records anything, through :func:`current_process_identity`.
    """
    try:
        return local_instance_id()
    except ValueError as exc:
        if str(exc) not in _warned_instance_ids:
            _warned_instance_ids.add(str(exc))
            log.warning("%s; judging lock, lease and slot records as if it were unset", exc)
        return None


def _validate_instance_id(value: str) -> str:
    """Return *value* if strif would record it as an instance id, else raise ``ValueError``.

    strif's rule (``strif.mkdir_locking._resolve_instance_id``): 1 to 255 code points with no
    C0 or C1 control, DEL, surrogate, line or paragraph separator, or bidirectional
    formatting control; not blank (empty after ``str.strip()``); and no unexpanded
    ``$(NAME)`` or ``${NAME}`` reference, which a template leaves when its variable is
    undefined and which every replica would then share. The value is returned as given:
    ids compare exactly, with no trimming or case folding.
    """
    shown = repr(value[:64]) + ("..." if len(value) > 64 else "")
    if not value or len(value) > _MAX_INSTANCE_ID_CHARS or _FORBIDDEN_TEXT_RE.search(value):
        why = (
            f"an instance id is a string of 1 to {_MAX_INSTANCE_ID_CHARS} characters with no "
            "control, line or paragraph separator, or bidirectional formatting characters"
        )
    elif not value.strip():
        why = "an instance id must not be blank"
    elif ref := _UNEXPANDED_REFERENCE_RE.search(value):
        why = (
            f"it contains the unexpanded reference {ref.group()}, which every replica would "
            "share: define that variable first, or set the id another way"
        )
    else:
        return value
    msg = f"invalid ${LOCK_INSTANCE_ID_ENV}: {shown} ({why})"
    raise ValueError(msg)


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


def _is_linux() -> bool:
    return sys.platform.startswith("linux")


def _nstgid_lists_only(status: str, pid: int) -> bool | None:
    """Return whether the ``NStgid:`` line of a ``/proc/self/status`` text lists exactly *pid*.

    ``None`` when the line is missing (kernels before 4.1).
    """
    for line in status.splitlines():
        if line.startswith("NStgid:"):
            return line.split()[1:] == [str(pid)]
    return None


def procfs_is_own_pidns() -> bool:
    """Return whether ``/proc`` was mounted from this process's own PID namespace.

    After ``unshare --pid --fork`` without ``--mount-proc``, or under a bind-mounted
    host ``/proc``, procfs numbers the processes of another namespace, so
    ``/proc/<pid>`` (and psutil) describes an unrelated process. ``NStgid:`` in
    ``/proc/self/status`` lists this process's PID in every namespace from the procfs's
    own down to ours, so a single entry equal to ``os.getpid()`` means procfs is ours.
    Kernels without ``NStgid`` fall back to ``readlink("/proc/self")``. Always ``True``
    off Linux.
    """
    if not _is_linux():
        return True
    pid = os.getpid()
    try:
        with open(_LINUX_SELF_STATUS_PATH, encoding="utf-8", errors="replace") as handle:
            status = handle.read(1 << 16)
        own = _nstgid_lists_only(status, pid)
        return own if own is not None else os.readlink("/proc/self") == str(pid)
    except OSError:
        return False


def local_pidns() -> str | None:
    """Return the Linux PID namespace symlink target, or ``None``.

    ``None`` off Linux, and on Linux when ``/proc`` belongs to another PID namespace
    (:func:`procfs_is_own_pidns`), since its process table then cannot be used.
    """
    if _is_linux() and not procfs_is_own_pidns():
        return None
    try:
        value = os.readlink(_LINUX_PIDNS_PATH)
    except OSError:
        return None
    return value or None


def local_timens() -> str | None:
    """Return the Linux time namespace symlink target, or ``None``.

    ``None`` off Linux and on kernels without time namespaces (before 5.6). Start
    ticks in ``/proc/<pid>/stat`` are shown relative to the reader's time namespace,
    so they are comparable only within one.
    """
    if not _is_linux():
        return None
    try:
        value = os.readlink(_LINUX_TIMENS_PATH)
    except OSError:
        return None
    return value or None


def _pidns_in_scope(recorded: str | None, current: str | None) -> bool:
    """Linux needs both PID namespaces known and equal; elsewhere both are ``None``."""
    if _is_linux():
        return recorded is not None and current is not None and recorded == current
    return recorded == current


def _is_exact_boot_id(value: str) -> bool:
    """Return whether *value* is a boot id in the form this platform's kernel reports it.

    A lower-case hyphenated UUID on Linux, an upper-case one on macOS. A ``boot:<int>``
    fallback, or the same UUID in another letter case, without hyphens, or with a
    prefix, is not exact. Windows has no exact boot id.
    """
    if _is_linux():
        return _LINUX_BOOT_ID_RE.fullmatch(value) is not None
    if sys.platform == "darwin":
        return _MACOS_BOOT_ID_RE.fullmatch(value) is not None
    return False


def is_previous_boot_of_local_machine(
    *,
    host: str | None,
    machine_id: str | None,
    boot_id: str | None,
    pidns: str | None,
) -> bool:
    """Return whether a record proves its process ran in an earlier boot of this machine.

    True only when the recorded host name equals this host's and is neither empty nor
    generic (``localhost`` and its variants, and ``(none)``, the Linux kernel's default,
    which unrelated machines share), the recorded machine id is known and equals this
    machine's, the recorded PID namespace matches this process's as in the current-boot
    scope and, on Linux, both are the initial PID namespace, and both boot ids are exact
    kernel boot ids (:func:`_is_exact_boot_id`) that differ. ``boot:<int>`` fallback ids
    are derived from the wall clock, so a mismatch between them proves nothing, and a
    boot id written in another form may name this very boot. This is strif
    ``mkdir_locking``'s earlier-boot rule (rule 6.2).

    Containers started from one image share a machine id, and a container recreated
    after a reboot can show the same PID namespace inode, so a record from any PID
    namespace but the initial one is unknown across a reboot. The rule also assumes
    that machines sharing a run, lock, or slot directory do not share both a host name
    and a machine id (images cloned without regenerating ``/etc/machine-id``), and that
    the boot id is the kernel's: a container shown a private boot id in the host's PID
    namespace would look like an earlier boot.
    """
    if not host or host != local_host() or host.lower() in _GENERIC_HOST_NAMES:
        return False
    current_machine = local_machine_id()
    if machine_id is None or current_machine is None or machine_id != current_machine:
        return False
    if not _pidns_in_scope(pidns, local_pidns()):
        return False
    if _is_linux() and pidns != _LINUX_INITIAL_PIDNS:
        return False
    current_boot = local_boot_id()
    if boot_id is None or current_boot is None:
        return False
    if not (_is_exact_boot_id(boot_id) and _is_exact_boot_id(current_boot)):
        return False
    return boot_id != current_boot


def _is_earlier_run_of_this_instance(*, boot_id: str | None, pidns: str | None) -> bool:
    """Return whether a record under this process's own instance id is from an earlier run.

    True when both boot ids are exact kernel boot ids (:func:`_is_exact_boot_id`) that
    differ, or both PID namespaces are known and differ. Under strif's instance-id
    contract the processes holding one id at the same time share one boot and one PID
    namespace, so a holder outside ours belongs to a run that is over. Host name and
    machine id are not compared: a pod can come back on another node. This is strif
    ``mkdir_locking``'s instance-id branch of rule 6.2.
    """
    current_boot = local_boot_id()
    if (
        boot_id is not None
        and current_boot is not None
        and _is_exact_boot_id(boot_id)
        and _is_exact_boot_id(current_boot)
        and boot_id != current_boot
    ):
        return True
    current_pidns = local_pidns()
    return pidns is not None and current_pidns is not None and pidns != current_pidns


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

    The value comes from ``/proc/<pid>/stat``. Within one time namespace it never
    changes for the life of the process, unlike ``psutil.Process.create_time()``,
    which adds the current ``btime`` and so moves when the wall clock is stepped. It
    is shown relative to the reader's time namespace (a boottime offset shifts it), so
    values read in different time namespaces are not comparable (:func:`local_timens`).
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
    """Capture the current process's scoped ownership identity.

    Where ``/proc`` belongs to another PID namespace (:func:`procfs_is_own_pidns`), the
    PID namespace and start identity read from it would describe another process, so
    they are recorded as ``None`` and every reader treats the owner as unknown.

    Raises ``ValueError`` if ``STRIF_LOCK_INSTANCE_ID`` is set to an invalid instance id
    (:func:`local_instance_id`), before a caller records anything.
    """
    instance_id = local_instance_id()
    pid = os.getpid()
    pidns: str | None = None
    create_time: float | None = None
    start_ticks: int | None = None
    if procfs_is_own_pidns():
        pidns = local_pidns()
        create_time = process_create_time(pid)
        start_ticks = process_start_ticks(pid)
    return ProcessIdentity(
        host=local_host(),
        boot_id=local_boot_id(),
        pidns=pidns,
        pid=pid,
        create_time=create_time,
        machine_id=local_machine_id(),
        start_ticks=start_ticks,
        timens=local_timens(),
        instance_id=instance_id,
    )


def process_identity_matches(
    pid: int,
    *,
    create_time: object = None,
    start_ticks: object = None,
    require_evidence: bool = False,
) -> bool | None:
    """Compare a recorded start identity with the process that now holds *pid*.

    Returns ``True`` when the identity matches, ``False`` when a later process has
    reused *pid* (the recorded start is earlier than the live process's), and
    ``None`` when the record cannot belong to any process that held *pid*: a recorded
    start later than the live process's start, which only a corrupt or foreign record
    can produce.

    ``start_ticks`` is compared exactly when both sides have it; callers pass it only
    when it was recorded in this process's time namespace. Otherwise ``create_time``
    is compared with a tolerance of :data:`PROCESS_CREATE_TIME_TOLERANCE_S` in each
    direction. When nothing can be compared (no recorded start, or the live start
    cannot be read), the result is ``True``, or ``None`` with *require_evidence*, for
    callers that may act only on a verified identity, such as ``metaproc kill``.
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
        if actual_create_time is not None:
            delta = actual_create_time - expected_create_time
            if delta > PROCESS_CREATE_TIME_TOLERANCE_S:
                return False
            if delta < -PROCESS_CREATE_TIME_TOLERANCE_S:
                return None
            return True
    return None if require_evidence else True


def _confirm_no_such_process(pid: int) -> bool | None:
    """Confirm psutil's ``NoSuchProcess`` for *pid*: ``False`` gone, ``True`` alive, ``None``.

    Where ``/proc`` hides other users' processes (``hidepid=2``, or systemd's
    ``ProtectProc=invisible``), psutil cannot see another user's live process, so on
    Linux and macOS ``kill(pid, 0)`` decides: ``ESRCH`` is gone, ``EPERM`` is a process
    that exists, and any other error is unknown. Windows keeps psutil's answer, since
    ``os.kill(pid, 0)`` there sends ``CTRL_C_EVENT``.
    """
    if sys.platform == "win32":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _zombie_is_live_process(pid: int) -> bool | None:
    """Judge a zombie *pid*: ``True`` alive, ``False`` dead, ``None`` unknown.

    A zombie is dead, except on Linux, where state ``Z`` describes only the
    thread-group leader: a leader that exited while other threads still run (field 20
    of ``/proc/<pid>/stat``, ``num_threads``, above 1) belongs to a live process.
    """
    if not _is_linux():
        return False
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError, ProcessLookupError:
        return False  # reaped since psutil looked
    except OSError:
        return None
    rparen = raw.rfind(")")
    fields = raw[rparen + 2 :].split() if rparen >= 0 else []
    if len(fields) < 20:
        return None
    if fields[0] != "Z":
        return False  # dead (X), or reaped since psutil looked and the PID reused
    try:
        return int(fields[17]) > 1
    except ValueError:
        return None


def probe_local_pid(
    pid: int,
    *,
    create_time: object = None,
    start_ticks: object = None,
) -> bool | None:
    """Probe a local PID: ``True`` alive, ``False`` proven dead or reused, ``None`` unknown.

    A PID that no process has, or a zombie, is dead (but see
    :func:`_zombie_is_live_process` for a Linux thread-group leader whose threads still
    run). Before a PID that psutil cannot see is called dead, ``kill(pid, 0)`` confirms
    it (:func:`_confirm_no_such_process`). A process that exists but cannot be inspected
    is alive. A PID above the platform's largest is unknown. A live PID is then compared
    with the recorded start (:func:`process_identity_matches`).
    """
    if pid > (_MAX_WINDOWS_PID if sys.platform == "win32" else _MAX_POSIX_PID):
        return None
    try:
        proc = psutil.Process(pid)
        if not proc.is_running():
            return False
        zombie = proc.status() == psutil.STATUS_ZOMBIE
    except psutil.ZombieProcess:  # a subclass of NoSuchProcess: a zombie, not a missing PID
        zombie = True
    except psutil.NoSuchProcess:
        return _confirm_no_such_process(pid)
    except psutil.AccessDenied:
        return True
    except OSError:
        return True
    if zombie:
        live = _zombie_is_live_process(pid)
        if live is not True:
            return live
    return process_identity_matches(pid, create_time=create_time, start_ticks=start_ticks)


def is_local_pid_alive(
    pid: object,
    *,
    create_time: float | None = None,
    start_ticks: int | None = None,
) -> bool:
    """Check whether a local PID is alive, failing closed on permission denial.

    - Booleans and ``pid <= 0`` return ``False``.
    - A PID that no process has, or a zombie, returns ``False`` (see
      :func:`probe_local_pid`, which also confirms a PID psutil cannot see).
    - A process that exists but cannot be inspected returns ``True`` (fail closed), and
      so does any probe that cannot decide.
    - When *start_ticks* or *create_time* is supplied, a process that reused the PID
      returns ``False`` (see :func:`process_identity_matches`).
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    return probe_local_pid(pid, create_time=create_time, start_ticks=start_ticks) is not False


def owner_scope(
    *,
    host: str | None,
    machine_id: str | None = None,
    boot_id: str | None = None,
    pidns: str | None = None,
    timens: str | None = None,
    instance_id: str | None = None,
    require_host: bool = True,
    require_boot_id: bool = True,
    require_pidns: bool = True,
) -> OwnerScope:
    """Return where a recorded owner ran, as far as this process can tell.

    - ``"local"``: this host, machine, boot, PID namespace, and time namespace, with
      ``/proc`` belonging to this process's PID namespace, so the owner's PID and start
      time can be probed here. A record whose *instance_id* equals this process's
      (:func:`local_instance_id`; an invalid one counts as unset, with a warning) stands
      in for this host and machine.
    - ``"earlier_boot"``: an earlier boot of this machine
      (:func:`is_previous_boot_of_local_machine`); the owner cannot still be running.
    - ``"earlier_run"``: a record under this process's own instance id from another
      exact boot or another PID namespace (:func:`_is_earlier_run_of_this_instance`);
      under the instance-id contract the owner cannot still be running.
    - ``"unknown"``: anything else, including a foreign ``/proc``.

    Strict scope (the default) needs every field recorded: a missing or different
    host, machine id, boot id, PID namespace, or time namespace is unknown (machine
    id and time namespace may both be ``None`` where the platform has none). Records
    written by metaproc v0.7.0 carry no scope fields; callers probe them with
    ``require_boot_id=False, require_pidns=False`` (and, for slots,
    ``require_host=False``), which compares only the fields that were recorded.
    *instance_id* is the recorded one; the reader's own is read only when it is given.
    """
    same_instance = instance_id is not None and instance_id == _judging_instance_id()
    if same_instance and _is_earlier_run_of_this_instance(boot_id=boot_id, pidns=pidns):
        return "earlier_run"

    # The instance id, when it is the reader's own, replaces the host and machine checks.
    if not same_instance and (host != local_host() if host else require_host):
        return "unknown"

    if _is_linux() and not procfs_is_own_pidns():
        return "unknown"

    if (
        not same_instance
        and (machine_id is not None or require_boot_id)
        and machine_id != local_machine_id()
    ):
        return "unknown"

    current_pidns = local_pidns()
    if pidns is not None or require_pidns:
        if not _pidns_in_scope(pidns, current_pidns):
            return "unknown"

    current_boot = local_boot_id()
    if boot_id is not None:
        if not boot_ids_match(boot_id, current_boot):
            earlier = is_previous_boot_of_local_machine(
                host=host, machine_id=machine_id, boot_id=boot_id, pidns=pidns
            )
            return "earlier_boot" if earlier else "unknown"
    elif require_boot_id:
        return "unknown"

    if (timens is not None or require_pidns) and timens != local_timens():
        return "unknown"
    return "local"


def probe_process_liveness(
    *,
    pid: object,
    host: str | None,
    boot_id: str | None = None,
    pidns: str | None = None,
    create_time: float | None = None,
    machine_id: str | None = None,
    start_ticks: object = None,
    timens: str | None = None,
    instance_id: str | None = None,
    require_host: bool = True,
    require_boot_id: bool = True,
    require_pidns: bool = True,
    earlier_run_proves_dead: bool = True,
) -> bool | None:
    """Probe whether a recorded process is alive within the local scope.

    The scope rules are those of :func:`owner_scope`. Within the local scope the PID is
    probed with the recorded start identity; ``start_ticks`` is used only when the
    record's time namespace was compared (strict scope, or a recorded *timens*),
    otherwise ``create_time``.

    Returns:
        - ``True`` when the process matches local scope and is alive (or fails
          closed on ``AccessDenied``).
        - ``False`` when the process is proven dead: it matches local scope and is
          gone or its PID was reused, or the record comes from an earlier boot of
          this machine or an earlier run of this process's instance (unless
          *earlier_run_proves_dead* is ``False``, for callers that want other
          evidence first, such as a stale lease heartbeat).
        - ``None`` ("unknown", never "dead") when the scope is unknown, when the
          recorded start is later than the live process's, or when *pid* is not a
          positive integer.
    """
    scope = owner_scope(
        host=host,
        machine_id=machine_id,
        boot_id=boot_id,
        pidns=pidns,
        timens=timens,
        instance_id=instance_id,
        require_host=require_host,
        require_boot_id=require_boot_id,
        require_pidns=require_pidns,
    )
    if scope in ("earlier_boot", "earlier_run"):
        return False if earlier_run_proves_dead else None
    if scope == "unknown":
        return None

    parsed_pid = parse_pid(pid) if isinstance(pid, int) else None
    if parsed_pid is None:
        return None
    ticks_comparable = require_pidns or timens is not None
    return probe_local_pid(
        parsed_pid,
        create_time=create_time,
        start_ticks=start_ticks if ticks_comparable else None,
    )
