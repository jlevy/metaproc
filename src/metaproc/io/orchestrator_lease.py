"""Orchestrator lease — cross-host safety for concurrent orchestrators.

Prevents two orchestrators from operating on the same run simultaneously.
The lease file at ``{run_dir}/.state/orchestrator-lease.yaml`` records the
current owner (host, boot ID, PID namespace, PID, process create_time, token,
and heartbeat sequence), and a heartbeat thread updates ``last_heartbeat_at``
and ``heartbeat_seq`` periodically.

A second orchestrator refuses to start if a live lease exists. Same-scope
liveness is checked before age so a proven-live local owner is never evicted
by a slow heartbeat; remote leases use filesystem-clock staleness relative to
the freshly acquired ``xflock`` write lock to avoid cross-host wall-clock skew.
If the heartbeat thread detects that the lease was lost or displaced, it signals
the orchestrator to abort instead of continuing in split-brain.
"""

from __future__ import annotations

import contextlib
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from frontmatter_format import read_yaml_file, to_yaml_string
from strif import atomic_write_text
from xflock import ForeignEntriesLeftoverError, LockLostError, LockTimeoutError, xflock

from metaproc.errors import CLIError
from metaproc.io.process_liveness import (
    LivenessState,
    current_owner_scope,
    current_process_create_time,
    probe_owner_liveness,
)
from metaproc.paths import ORCHESTRATOR_LEASE_FILE, STATE_DIR

log = logging.getLogger(__name__)

# Heartbeat interval and staleness threshold.
HEARTBEAT_INTERVAL_S = 30
STALE_THRESHOLD_S = 120  # 4x heartbeat — generous for NFS latency
LEASE_LOCK_TIMEOUT_S = 5.0
LEASE_LOCK_RETRY_S = 0.05
LEASE_SCHEMA_VERSION = 2

_owned_lease_tokens: dict[Path, str] = {}
_owned_lease_tokens_lock = threading.Lock()


class LeaseLostError(CLIError):
    """Raised when an active orchestrator loses its lease to another owner."""


def _reset_owned_lease_tokens_in_child() -> None:
    """Clear inherited lease tokens after fork() so children never mutate parent leases."""
    global _owned_lease_tokens_lock
    _owned_lease_tokens_lock = threading.Lock()
    _owned_lease_tokens.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_owned_lease_tokens_in_child)


def _now_iso() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S")


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=UTC)


def _lease_path(run_dir: Path) -> Path:
    return run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE


def _parse_pid(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return None
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def _parse_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if not isinstance(value, str):
        return None
    try:
        return float(value)
    except TypeError, ValueError:
        return None


def _parse_str(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _lease_lock_path(run_dir: Path) -> Path:
    return _lease_path(run_dir).with_suffix(".lock")


def _remember_owned_lease(path: Path, owner_token: str) -> None:
    with _owned_lease_tokens_lock:
        _owned_lease_tokens[path] = owner_token


def _owned_lease_token(path: Path) -> str:
    with _owned_lease_tokens_lock:
        return _owned_lease_tokens.get(path, "")


def _forget_owned_lease(path: Path) -> None:
    with _owned_lease_tokens_lock:
        _owned_lease_tokens.pop(path, None)


def _probe_lease_owner(lease: dict[str, object]) -> LivenessState:
    return probe_owner_liveness(
        host=_parse_str(lease.get("owner_host")),
        pid=_parse_pid(lease.get("owner_pid")),
        boot_id=_parse_str(lease.get("owner_boot_id")),
        pidns=_parse_str(lease.get("owner_pidns")),
        create_time=_parse_float(lease.get("owner_create_time")),
    )


def _is_lease_stale(lease: dict[str, object]) -> bool:
    """Check if a lease has expired based on its ISO heartbeat timestamp."""
    last_hb = lease.get("last_heartbeat_at", "")
    if not last_hb:
        return True
    try:
        hb_time = _parse_iso(str(last_hb))
    except ValueError, TypeError:
        return True
    age = (datetime.now(tz=UTC) - hb_time).total_seconds()
    return age > STALE_THRESHOLD_S


def _is_remote_lease_stale(
    lease: dict[str, object],
    *,
    lease_path: Path,
    lock_path: Path | None = None,
) -> bool:
    """Determine staleness for a lease whose owner cannot be probed locally.

    For schema-2 leases held inside ``_LeaseWriteLock``, compares ``lease_path``
    mtime against ``lock_path`` mtime so both timestamps come from the same
    filesystem clock (avoiding cross-host wall-clock skew in either direction).
    Fails closed (not stale) if ``stat()`` fails on a schema-2 lease.
    Legacy schema-1 leases fall back to ISO ``last_heartbeat_at``.
    """
    schema_version = _parse_pid(lease.get("lease_schema")) or 1
    if schema_version >= LEASE_SCHEMA_VERSION:
        try:
            lease_mtime = lease_path.stat().st_mtime
            if lock_path is not None:
                fs_now = lock_path.stat().st_mtime
                return (fs_now - lease_mtime) > STALE_THRESHOLD_S
            # Read-only caller without a fresh lock: fail closed if either ISO
            # timestamp or filesystem mtime looks recent.
            if not _is_lease_stale(lease):
                return False
            return (time.time() - lease_mtime) > STALE_THRESHOLD_S
        except OSError:
            return False
    return _is_lease_stale(lease)


def is_orchestrator_alive(run_dir: Path) -> bool:
    """Return True if ``run_dir`` has a live orchestrator lease.

    Checks scoped same-host process liveness first so a proven-live local
    orchestrator counts as alive even if its last heartbeat was delayed, and a
    dead local PID counts as dead immediately. For remote or cross-namespace
    leases, falls back to heartbeat staleness.
    """
    path = _lease_path(run_dir)
    if not path.exists():
        return False
    data = _read_yaml_mapping(path)
    if data is None:
        return False

    liveness = _probe_lease_owner(data)
    if liveness == "alive":
        return True
    if liveness == "dead":
        return False
    return not _is_remote_lease_stale(data, lease_path=path)


def clear_orchestrator_lease(run_dir: Path, *, owner_token: str | None = None) -> bool:
    """Remove the orchestrator lease if it still matches ``owner_token``.

    This is intentionally narrower than ``release_lease()``: it is used by
    operator tooling after terminating an orchestrator process that cannot run
    its own ``finally`` block. If ``owner_token`` is supplied and the lease has
    changed owners, the file is left alone.
    """
    path = _lease_path(run_dir)
    removed = False
    try:
        with _LeaseWriteLock(run_dir, make_parents=False):
            raw = _read_yaml_mapping(path)
            if raw is None:
                return False
            if owner_token is not None and raw.get("owner_token") != owner_token:
                return False
            path.unlink()
            removed = True
    except FileNotFoundError:
        return False
    except LockLostError, ForeignEntriesLeftoverError, OSError:
        log.warning(
            "Orchestrator lease write lock %s failed during lease clear",
            _lease_lock_path(run_dir),
            exc_info=True,
        )
    return removed


def _can_take_over(
    lease: dict[str, object],
    *,
    lease_path: Path,
    lock_path: Path | None = None,
) -> tuple[bool, str]:
    """Determine if the current process can take over a lease.

    Scoped same-host liveness is checked before age so a proven-live local
    owner is never evicted due to a delayed heartbeat or host sleep.
    """
    liveness = _probe_lease_owner(lease)
    if liveness == "alive":
        return False, "owner process is alive on this host"
    if liveness == "dead":
        owner_pid = _parse_pid(lease.get("owner_pid"))
        return True, f"owner PID {owner_pid} is dead on this host"

    if _is_remote_lease_stale(lease, lease_path=lease_path, lock_path=lock_path):
        return True, "heartbeat expired"
    return False, "lease is live"


def _read_lease_mapping(path: Path) -> dict[str, object] | None:
    """Read a lease YAML mapping, returning None only when absent.

    Non-``FileNotFoundError`` I/O and parse failures propagate so callers fail
    closed or retry instead of treating an unreadable lease as absent.
    """
    try:
        raw = read_yaml_file(path)
    except FileNotFoundError:
        return None
    if not isinstance(raw, dict):
        msg = f"Invalid orchestrator lease mapping at {path}"
        raise ValueError(msg)
    return raw


def _read_yaml_mapping(path: Path) -> dict[str, object] | None:
    try:
        return _read_lease_mapping(path)
    except Exception:
        log.debug("Could not read YAML mapping at %s", path, exc_info=True)
        return None


class _LeaseWriteLock:
    """Serialize lease mutations across hosts using an xflock directory lock."""

    def __init__(self, run_dir: Path, *, make_parents: bool = True) -> None:
        self._path = _lease_lock_path(run_dir)
        self._make_parents = make_parents
        self._stack: contextlib.ExitStack | None = None

    @property
    def path(self) -> Path:
        return self._path

    def __enter__(self) -> Self:
        stack = contextlib.ExitStack()
        try:
            stack.enter_context(
                xflock(
                    self._path,
                    timeout=LEASE_LOCK_TIMEOUT_S,
                    poll_interval=LEASE_LOCK_RETRY_S,
                    make_parents=self._make_parents,
                )
            )
        except LockTimeoutError as exc:
            stack.close()
            msg = f"Timed out waiting for lease lock: {self._path}: {exc}"
            raise CLIError(msg) from exc
        except BaseException:
            stack.close()
            raise
        self._stack = stack
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        stack = self._stack
        self._stack = None
        if stack is not None:
            stack.__exit__(exc_type, exc_val, exc_tb)


def _owns_current_lease(
    path: Path, lease: dict[str, object], *, expected_token: str | None = None
) -> bool:
    owner_token = expected_token if expected_token is not None else _owned_lease_token(path)
    return bool(owner_token) and lease.get("owner_token") == owner_token


def acquire_lease(
    run_dir: Path,
    *,
    owner_type: str = "local",
    command_summary: str = "",
    force: bool = False,
) -> Path:
    """Acquire the orchestrator lease for a run directory.

    Raises CLIError if another orchestrator holds a live lease.
    Set ``force=True`` to take over regardless.
    """
    path = _lease_path(run_dir)
    scope = current_owner_scope()
    owner_token = secrets.token_hex(16)

    with _LeaseWriteLock(run_dir) as write_lock:
        try:
            raw = _read_lease_mapping(path)
        except Exception as exc:
            if not force:
                raise CLIError(
                    f"Cannot read existing orchestrator lease {path}: {exc}. "
                    f"Use --force to take over."
                ) from exc
            log.warning("Taking over unreadable lease %s (--force): %s", path, exc)
            raw = None
        if raw is not None and not force:
            can_take, reason = _can_take_over(raw, lease_path=path, lock_path=write_lock.path)
            if not can_take:
                owner_desc = (
                    f"{raw.get('owner_type', '?')} on {raw.get('owner_host', '?')} "
                    f"(PID {raw.get('owner_pid', '?')})"
                )
                raise CLIError(
                    f"Another orchestrator holds the lease: {owner_desc}. "
                    f"Last heartbeat: {raw.get('last_heartbeat_at', 'unknown')}. "
                    f"Use --force to take over."
                )
            log.info("Taking over stale lease (%s)", reason)

        now = _now_iso()
        data: dict[str, object] = {
            "lease_schema": LEASE_SCHEMA_VERSION,
            "owner_type": owner_type,
            "owner_host": scope.host,
            "owner_boot_id": scope.boot_id,
            "owner_pidns": scope.pidns,
            "owner_pid": os.getpid(),
            "owner_create_time": current_process_create_time(),
            "owner_token": owner_token,
            "started_at": now,
            "last_heartbeat_at": now,
            "heartbeat_seq": 0,
            "command_summary": command_summary,
        }

        atomic_write_text(path, to_yaml_string(data), make_parents=True)

    _remember_owned_lease(path, owner_token)

    log.info("Acquired orchestrator lease: %s (PID %d)", path, os.getpid())
    return path


def update_heartbeat(run_dir: Path, *, expected_token: str | None = None) -> bool:
    """Update the heartbeat timestamp and sequence in the lease file.

    Returns ``True`` when the owned lease was updated, or ``False`` when the
    lease file is missing or owned by another token. Transient I/O or parse
    errors propagate so :class:`LeaseHeartbeat` can retry within its threshold.
    """
    path = _lease_path(run_dir)
    try:
        with _LeaseWriteLock(run_dir, make_parents=False):
            raw = _read_lease_mapping(path)
            if raw is None or not _owns_current_lease(path, raw, expected_token=expected_token):
                return False

            raw["last_heartbeat_at"] = _now_iso()
            prev_seq = _parse_pid(raw.get("heartbeat_seq")) or 0
            raw["heartbeat_seq"] = prev_seq + 1
            atomic_write_text(path, to_yaml_string(raw), make_parents=False)
            return True
    except FileNotFoundError:
        return False


def release_lease(run_dir: Path) -> None:
    """Remove the lease file when the orchestrator finishes."""
    path = _lease_path(run_dir)
    if not _owned_lease_token(path):
        return
    try:
        with _LeaseWriteLock(run_dir, make_parents=False):
            raw = _read_yaml_mapping(path)
            if raw is None or not _owns_current_lease(path, raw):
                return
            path.unlink()
            log.info("Released orchestrator lease: %s", path)
    except FileNotFoundError:
        return
    except LockLostError, ForeignEntriesLeftoverError, OSError:
        log.warning(
            "Orchestrator lease write lock %s failed during lease release",
            _lease_lock_path(run_dir),
            exc_info=True,
        )
    finally:
        _forget_owned_lease(path)


class LeaseHeartbeat:
    """Background thread that updates the lease heartbeat periodically.

    Detects lease displacement (missing lease, changed owner token, ``LockLostError``,
    or continuous heartbeat failures past ``STALE_THRESHOLD_S``), sets
    ``lost_event``, and invokes ``on_lease_lost(reason)`` so the orchestrator can
    abort instead of continuing in split-brain.
    """

    def __init__(
        self,
        run_dir: Path,
        interval: float = HEARTBEAT_INTERVAL_S,
        *,
        on_lease_lost: Callable[[str], None] | None = None,
        stale_threshold_s: float = STALE_THRESHOLD_S,
    ) -> None:
        self._run_dir = run_dir
        self._interval = interval
        self._on_lease_lost = on_lease_lost
        self._stale_threshold_s = stale_threshold_s
        self._owner_token = _owned_lease_token(_lease_path(run_dir)) or None
        self._stop = threading.Event()
        self.lost_event = threading.Event()
        self.lost_reason: str | None = None
        self._thread: threading.Thread | None = None

    @property
    def lost(self) -> bool:
        """Return True if the heartbeat thread detected lease loss."""
        return self.lost_event.is_set()

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._heartbeat_loop,
            daemon=True,
            name="lease-heartbeat",
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    @property
    def is_running(self) -> bool:
        """Return whether the heartbeat thread is alive."""
        return self._thread is not None and self._thread.is_alive()

    def _signal_lease_lost(self, reason: str) -> None:
        self.lost_reason = reason
        path = _lease_path(self._run_dir)
        with _owned_lease_tokens_lock:
            if self._owner_token is None or _owned_lease_tokens.get(path) == self._owner_token:
                _owned_lease_tokens.pop(path, None)
        self.lost_event.set()
        log.error("Orchestrator lease lost for %s: %s", self._run_dir, reason)
        if self._on_lease_lost is not None:
            try:
                self._on_lease_lost(reason)
            except Exception:
                log.exception("on_lease_lost callback failed for %s", self._run_dir)

    def _heartbeat_loop(self) -> None:
        last_ok = time.monotonic()
        wait_s = self._interval
        while not self._stop.wait(wait_s):
            attempt_started = time.monotonic()
            try:
                updated = update_heartbeat(self._run_dir, expected_token=self._owner_token)
            except LockLostError as exc:
                self._signal_lease_lost(f"lease write lock lost: {exc}")
                return
            except Exception as exc:  # noqa: BLE001
                elapsed = time.monotonic() - last_ok
                remaining = self._stale_threshold_s - elapsed
                if remaining <= 0:
                    self._signal_lease_lost(
                        f"heartbeat failed for {elapsed:.1f}s (last error: {exc})"
                    )
                    return
                log.warning(
                    "Failed to update lease heartbeat for %s (retrying): %s",
                    self._run_dir,
                    exc,
                )
                wait_s = min(self._interval, 5.0, remaining)
                continue

            if not updated:
                self._signal_lease_lost(
                    "lease file was removed or taken over by another orchestrator"
                )
                return
            last_ok = attempt_started
            wait_s = self._interval

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
