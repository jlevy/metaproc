"""Scoped local process-liveness probes for leases and host admission slots.

Uses ``psutil`` rather than ``os.kill(pid, 0)`` so Windows and POSIX share one
safe probe, zombies count as dead, and ``AccessDenied`` fails closed (alive) so
a permission boundary never breaks an active lease or pool check.
"""

from __future__ import annotations

import functools
import os
import platform
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import psutil

LivenessState = Literal["alive", "dead", "unknown"]
DEFAULT_CREATE_TIME_TOLERANCE_S = 2.0


@dataclass(frozen=True)
class ProcessOwnerScope:
    """Identity of the local host, boot, and PID namespace."""

    host: str
    boot_id: str | None
    pidns: str | None


def _read_boot_id() -> str | None:
    if sys.platform.startswith("linux"):
        try:
            value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
            if value:
                return value
        except OSError:
            pass
    elif sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
                check=False,
                capture_output=True,
                text=True,
                timeout=1.0,
            )
            value = proc.stdout.strip()
            if proc.returncode == 0 and value:
                return value
        except OSError, subprocess.SubprocessError:
            pass
    try:
        return f"boottime-{int(psutil.boot_time())}"
    except Exception:  # noqa: BLE001
        return None


def _read_pidns() -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return None


@functools.lru_cache(maxsize=1)
def current_owner_scope() -> ProcessOwnerScope:
    """Return this process's host, boot ID, and PID namespace."""
    return ProcessOwnerScope(
        host=platform.node(),
        boot_id=_read_boot_id(),
        pidns=_read_pidns(),
    )


def process_create_time(pid: int | None) -> float | None:
    """Return ``psutil`` create_time for *pid*, or ``None`` if unavailable."""
    if pid is None or pid <= 0:
        return None
    try:
        return float(psutil.Process(pid).create_time())
    except psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess:
        return None


def current_process_create_time() -> float | None:
    """Return the current process's ``create_time``."""
    return process_create_time(os.getpid())


def is_local_pid_alive(
    pid: int,
    *,
    expected_create_time: float | None = None,
    tolerance_s: float = DEFAULT_CREATE_TIME_TOLERANCE_S,
) -> bool:
    """Return True if *pid* is running on this host (fail-closed on AccessDenied)."""
    if pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if expected_create_time is not None:
            actual = float(proc.create_time())
            return abs(actual - expected_create_time) <= tolerance_s
        return True
    except psutil.AccessDenied:
        # Process exists, but this user cannot inspect it; fail closed.
        return True
    except psutil.NoSuchProcess, psutil.ZombieProcess:
        return False


def probe_owner_liveness(
    *,
    host: str | None,
    pid: int | None,
    boot_id: str | None = None,
    pidns: str | None = None,
    create_time: float | None = None,
    tolerance_s: float = DEFAULT_CREATE_TIME_TOLERANCE_S,
    treat_prior_boot_as_dead: bool = False,
) -> LivenessState:
    """Probe whether an owner record refers to a live local process.

    Returns ``"alive"`` or ``"dead"`` only when the record is provably scoped to
    this host, boot, and PID namespace (or a strictly earlier local boot when
    ``treat_prior_boot_as_dead=True``). Otherwise returns ``"unknown"`` so callers
    fail closed instead of evicting remote or unprovable owners.
    """
    if pid is None or pid <= 0:
        return "unknown"
    local = current_owner_scope()
    if not host or host != local.host:
        return "unknown"
    if pidns is not None and pidns != local.pidns:
        return "unknown"
    if boot_id is not None and local.boot_id is not None and boot_id != local.boot_id:
        if treat_prior_boot_as_dead and create_time is not None:
            try:
                if create_time < float(psutil.boot_time()):
                    return "dead"
            except Exception:  # noqa: BLE001
                pass
        return "unknown"
    return (
        "alive"
        if is_local_pid_alive(pid, expected_create_time=create_time, tolerance_s=tolerance_s)
        else "dead"
    )
