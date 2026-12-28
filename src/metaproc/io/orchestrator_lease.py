"""Orchestrator lease — cross-host safety for concurrent orchestrators.

Prevents two orchestrators from operating on the same run simultaneously.
The lease file at ``{run_dir}/.state/orchestrator-lease.yaml`` records the
current owner (scoped by host, machine id, boot session, Linux PID and time
namespaces, PID, and process start time), and a heartbeat thread updates
``last_heartbeat_at`` and ``heartbeat_seq`` periodically.

A second orchestrator refuses to start if a live lease exists. A stale
lease can be taken over: one whose owner is provably dead in the current boot,
or whose heartbeat has expired when the owner cannot be probed here (another
host or namespace, or an earlier boot of this machine). A lease from an earlier
boot is taken over only once its heartbeat has also expired, so two machines
that share a host name and machine id never evict each other's live owner.
If an active orchestrator loses its lease, :class:`LeaseHeartbeat` signals loss
immediately so the displaced orchestrator aborts instead of continuing in
split-brain.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import secrets
import stat
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from frontmatter_format import from_yaml_string, read_yaml_file, to_yaml_string
from strif import atomic_write_text
from xflock import ForeignEntriesLeftoverError, LockLostError, LockTimeoutError, xflock

from metaproc.errors import CLIError
from metaproc.io._lock_fs import probe_fs_now
from metaproc.io.process_liveness import (
    current_process_identity,
    parse_float,
    parse_pid,
    parse_start_ticks,
    probe_process_liveness,
)
from metaproc.paths import ORCHESTRATOR_LEASE_FILE, STATE_DIR

log = logging.getLogger(__name__)

# Heartbeat interval and staleness threshold.
LEASE_SCHEMA_VERSION = 2
HEARTBEAT_INTERVAL_S = 30
STALE_THRESHOLD_S = 120  # 4x heartbeat — generous for NFS latency
LEASE_LOCK_TIMEOUT_S = 5.0
LEASE_LOCK_RETRY_S = 0.05

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)

_owned_lease_tokens: dict[Path, str] = {}
_owned_lease_tokens_lock = threading.Lock()


class OrchestratorLeaseLostError(CLIError):
    """Raised when an active orchestrator loses ownership of its run lease."""


class LeaseLockTimeoutError(CLIError):
    """Raised when the lease mutation lock is not free within ``LEASE_LOCK_TIMEOUT_S``."""


def _reset_after_fork() -> None:
    """Clear inherited lease ownership in a forked child process."""
    global _owned_lease_tokens_lock
    _owned_lease_tokens.clear()
    _owned_lease_tokens_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _now_iso() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S")


def _parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _lease_path(run_dir: Path) -> Path:
    return run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE


def _lease_key(path: Path) -> Path:
    return path.resolve()


def _parse_pid(value: object) -> int | None:
    return parse_pid(value)


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _lease_lock_path(run_dir: Path) -> Path:
    return _lease_path(run_dir).with_suffix(".lock")


def _remember_owned_lease(path: Path, owner_token: str) -> None:
    key = _lease_key(path)
    with _owned_lease_tokens_lock:
        _owned_lease_tokens[key] = owner_token


def _owned_lease_token(path: Path) -> str:
    key = _lease_key(path)
    with _owned_lease_tokens_lock:
        return _owned_lease_tokens.get(key, "")


def _forget_owned_lease(path: Path) -> None:
    key = _lease_key(path)
    with _owned_lease_tokens_lock:
        _owned_lease_tokens.pop(key, None)


def _is_v2_lease(lease: Mapping[str, object]) -> bool:
    raw_schema = lease.get("lease_schema")
    return (
        isinstance(raw_schema, int)
        and not isinstance(raw_schema, bool)
        and raw_schema >= LEASE_SCHEMA_VERSION
    )


def _probe_lease_owner(lease: Mapping[str, object]) -> bool | None:
    """Probe scoped owner liveness; returns True (alive), False (dead), or None (unknown).

    Schema v2 leases require the strict scope of
    :func:`~metaproc.io.process_liveness.owner_scope` (host, machine id, boot id,
    Linux PID and time namespaces), so missing or mismatched scope metadata fails
    closed. A lease from an earlier boot of this machine is unknown here, not dead:
    callers then require an expired heartbeat as well, because the earlier-boot
    inference is wrong for machines cloned with one machine id. Legacy v1 leases
    without ``lease_schema`` (metaproc v0.7.0) retain lenient single-host PID probing
    for backward compatibility. An ``owner_pid`` that is not a positive integer is
    unknown, never dead.
    """
    strict_scope = _is_v2_lease(lease)

    return probe_process_liveness(
        pid=_parse_pid(lease.get("owner_pid")),
        host=_text_or_none(lease.get("owner_host")),
        machine_id=_text_or_none(lease.get("owner_machine_id")),
        boot_id=_text_or_none(lease.get("owner_boot_id")),
        pidns=_text_or_none(lease.get("owner_pidns")),
        timens=_text_or_none(lease.get("owner_timens")),
        create_time=parse_float(lease.get("owner_create_time")),
        start_ticks=lease.get("owner_start_ticks"),
        require_host=True,
        require_boot_id=strict_scope,
        require_pidns=strict_scope,
        earlier_boot_proves_dead=False,
    )


def _has_start_identity(lease: Mapping[str, object]) -> bool:
    """Return whether a lease records its owner's process start (v0.7.0 leases do not)."""
    return (
        parse_start_ticks(lease.get("owner_start_ticks")) is not None
        or parse_float(lease.get("owner_create_time")) is not None
    )


def _is_lease_stale(
    lease: Mapping[str, object],
    *,
    lease_path: Path | None = None,
    fs_now: float | None = None,
) -> bool:
    """Check if a lease has expired based on server mtime (v2) or heartbeat timestamp (v1)."""
    if _is_v2_lease(lease) and lease_path is not None and fs_now is not None:
        try:
            lease_mtime = lease_path.stat().st_mtime
        except FileNotFoundError:
            return True
        except OSError:
            pass
        else:
            return (fs_now - lease_mtime) > STALE_THRESHOLD_S

    last_hb = lease.get("last_heartbeat_at", "")
    if not last_hb:
        return True
    try:
        hb_time = _parse_iso(str(last_hb))
    except ValueError, TypeError:
        return True
    age = (datetime.now(tz=UTC) - hb_time).total_seconds()
    return age > STALE_THRESHOLD_S


def read_orchestrator_lease(run_dir: Path) -> dict[str, object] | None:
    """Best-effort read of ``run_dir/.state/orchestrator-lease.yaml`` for status callers."""
    return _read_yaml_mapping(_lease_path(run_dir))


def is_orchestrator_lease_alive(data: Mapping[str, object]) -> bool:
    """Return True if an already-loaded orchestrator lease mapping is live.

    A lease that records no process start (one written by metaproc v0.7.0) is dead
    once its heartbeat has expired, as v0.7.0 judged it, since a live process at its
    PID may be an unrelated one that reused the number.
    """
    if not _has_start_identity(data) and _is_lease_stale(data):
        return False
    owner_alive = _probe_lease_owner(data)
    if owner_alive is not None:
        return owner_alive
    return not _is_lease_stale(data)


def is_orchestrator_alive(run_dir: Path) -> bool:
    """Return True if ``run_dir`` has a live orchestrator lease.

    Reads ``run_dir/.state/orchestrator-lease.yaml``. For leases matching local
    scope (host, machine id, boot session, and Linux PID and time namespaces), probes
    process liveness directly (with the recorded process start identity to detect
    recycled PIDs). For remote, unknown-scope, and earlier-boot leases, checks
    ``last_heartbeat_at`` against :data:`STALE_THRESHOLD_S`.

    Intended as a lightweight liveness probe for consumers outside the
    lease-acquire path (e.g. ``metaproc status``, ``metaproc pulse``).
    """
    data = read_orchestrator_lease(run_dir)
    if data is None:
        return False
    return is_orchestrator_lease_alive(data)


def clear_orchestrator_lease(run_dir: Path, *, owner_token: str | None = None) -> bool:
    """Remove the orchestrator lease if it still matches ``owner_token``.

    This is intentionally narrower than ``release_lease()``: it is used by
    operator tooling after terminating an orchestrator process that cannot run
    its own ``finally`` block. If ``owner_token`` is supplied and the lease has
    changed owners, the file is left alone. Does not recreate a missing ``.state/``.
    """
    path = _lease_path(run_dir)
    try:
        with _LeaseWriteLock(run_dir):
            if owner_token is None:
                try:
                    path.unlink()
                except FileNotFoundError:
                    return False
                return True
            raw = _read_lease_mapping_strict(path, allow_corrupt=False)
            if raw is None:
                return False
            if raw.get("owner_token") != owner_token:
                return False
            path.unlink(missing_ok=True)
    except FileNotFoundError:
        return False
    return True


def clear_orchestrator_lease_in(
    run_dir: Path, state_fd: int, state_dir: Path, *, owner_token: str
) -> bool:
    """Remove *run_dir*'s lease through its opened ``.state/`` if it still carries *owner_token*.

    ``metaproc kill`` uses this on runs that another user may be able to write. Every
    operation on the lease file goes through *state_fd*, so a ``.state`` swapped for a
    link after it was opened cannot point the removal at another run's lease.
    *state_dir* names the same directory for the lease lock: ``/proc/self/fd/<state_fd>``
    on Linux, which follows the opened directory too (off Linux, *state_dir* is a path
    name, so a racing rename/symlink swap of ``.state`` by the same user before lock
    entry is a residual path-based limitation). Because ``xflock`` requires every writer
    of a lock's parent directory to be mutually trusted, this refuses with
    :class:`PermissionError` when ``fstat(state_fd).st_uid != geteuid()`` rather than
    creating lock directories inside another user's writable ``.state/``. Under the
    lock, the lease is read without following links, its token is compared, and the same
    file (by device and inode) is unlinked. A lease without a token is never removed.
    Raises :class:`LeaseLockTimeoutError`, naming the lock as ``<run_dir>/.state/...``,
    when the lock is not free in time.
    """
    if not owner_token:
        return False
    if hasattr(os, "geteuid"):
        state_st = os.fstat(state_fd)
        euid = os.geteuid()
        if state_st.st_uid != euid:
            raise PermissionError(
                errno.EACCES,
                (
                    f"refusing to acquire lease lock in directory owned by uid "
                    f"{state_st.st_uid} (caller euid is {euid}); clear the lease "
                    "as the run directory owner"
                ),
                str(run_dir / STATE_DIR),
            )
    lock_path = (state_dir / ORCHESTRATOR_LEASE_FILE).with_suffix(".lock")
    with _LeaseWriteLock(run_dir, lock_path=lock_path):
        try:
            fd = os.open(
                ORCHESTRATOR_LEASE_FILE,
                os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC,
                dir_fd=state_fd,
            )
        except FileNotFoundError:
            return False
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.EMLINK}:  # a link: not a lease to clear
                return False
            raise
        try:
            read = os.fstat(fd)
            if not stat.S_ISREG(read.st_mode):
                return False
            with os.fdopen(os.dup(fd), "rb") as handle:
                raw = handle.read()
        finally:
            os.close(fd)
        try:
            lease = from_yaml_string(raw.decode("utf-8"))
        except Exception:
            log.debug("Not clearing an unreadable orchestrator lease", exc_info=True)
            return False
        if not isinstance(lease, dict) or lease.get("owner_token") != owner_token:
            return False
        current = os.stat(ORCHESTRATOR_LEASE_FILE, dir_fd=state_fd, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (read.st_dev, read.st_ino):
            return False
        os.unlink(ORCHESTRATOR_LEASE_FILE, dir_fd=state_fd)
    return True


def _can_take_over(
    lease: dict[str, object],
    *,
    lease_path: Path | None = None,
    lock_path: Path | None = None,
) -> tuple[bool, str]:
    """Determine if the current process can take over a lease.

    Checks scoped same-host process liveness *before* age-based takeover so a
    live paused local orchestrator is never evicted by age. Two exceptions decide by
    the heartbeat alone: a lease that records no process start (metaproc v0.7.0),
    whose PID may have been reused, and a lease from an earlier boot of this machine,
    which is taken over only once its heartbeat has also expired.
    """
    fs_now: float | None = None
    probe_dir = (
        lease_path.parent
        if lease_path is not None
        else (lock_path.parent if lock_path is not None else None)
    )
    if probe_dir is not None:
        fs_now = probe_fs_now(probe_dir)

    if not _has_start_identity(lease) and _is_lease_stale(
        lease, lease_path=lease_path, fs_now=fs_now
    ):
        return True, "heartbeat expired, and the lease records no process start to probe"

    owner_alive = _probe_lease_owner(lease)
    if owner_alive is True:
        return False, "owner process is alive on this host"
    if owner_alive is False:
        return True, f"owner PID {lease.get('owner_pid')} is dead on this host"

    if _is_lease_stale(lease, lease_path=lease_path, fs_now=fs_now):
        return True, "heartbeat expired"

    return False, "lease is live"


def _read_yaml_mapping(path: Path) -> dict[str, object] | None:
    try:
        raw = read_yaml_file(path)
    except FileNotFoundError:
        return None
    except Exception:
        log.debug("Could not read YAML mapping at %s", path, exc_info=True)
        return None
    return raw if isinstance(raw, dict) else None


def _read_lease_mapping_strict(
    path: Path,
    *,
    allow_corrupt: bool = False,
) -> dict[str, object] | None:
    """Read an orchestrator lease mapping, treating ONLY ``FileNotFoundError`` as absent.

    Propagates ``OSError`` (e.g., NFS ``ESTALE``, ``EIO``, ``EACCES``) so
    read-modify-write paths never mistake transient I/O errors for an absent
    lease, and raises :class:`CLIError` on malformed/non-mapping YAML unless
    *allow_corrupt* is ``True``.
    """
    try:
        raw = read_yaml_file(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise
    except Exception as exc:
        if allow_corrupt:
            log.warning("Ignoring malformed orchestrator lease at %s: %s", path, exc)
            return None
        msg = (
            f"Malformed orchestrator lease at {path}: {exc}. "
            "Inspect the lease file or use --force to take over."
        )
        raise CLIError(msg) from exc
    if not isinstance(raw, dict):
        if allow_corrupt:
            log.warning("Ignoring non-mapping orchestrator lease at %s", path)
            return None
        msg = (
            f"Malformed orchestrator lease at {path}: expected a YAML mapping. "
            "Inspect the lease file or use --force to take over."
        )
        raise CLIError(msg)
    return raw


class _LeaseWriteLock:
    """Serialize lease mutations across hosts with ``xflock.xflock``.

    *lock_path* takes the lock by another name for the same directory, such as
    ``/proc/self/fd/<fd>/...``; errors still name the run's own lock path. A timeout
    becomes a :class:`LeaseLockTimeoutError` that names xflock's ``holder_state``.
    Teardown is xflock's: after a normal exit, a release failure raises ``OSError``
    (or ``ForeignEntriesLeftoverError``) and a lost lock raises ``LockLostError``,
    since a takeover and a heartbeat could then have interleaved their
    read-check-write of the lease file; when the body raised, xflock logs the
    release problem and the body's exception propagates.
    """

    def __init__(
        self,
        run_dir: Path,
        *,
        lock_path: Path | None = None,
        make_parents: bool = False,
    ) -> None:
        self._shown = _lease_lock_path(run_dir)
        self._path = self._shown if lock_path is None else lock_path
        self._make_parents = make_parents
        self._held = contextlib.ExitStack()

    @property
    def lock_path(self) -> Path:
        return self._path

    def __enter__(self) -> Self:
        try:
            self._held.enter_context(
                xflock(
                    self._path,
                    timeout=LEASE_LOCK_TIMEOUT_S,
                    poll_interval=LEASE_LOCK_RETRY_S,
                    make_parents=self._make_parents,
                )
            )
        except LockTimeoutError as exc:
            # The CLIError drops xflock's attributes, so the message keeps its holder state.
            msg = (
                f"Timed out waiting for lease lock {self._shown} "
                f"(holder_state={exc.holder_state}): {self._describe(exc)}"
            )
            raise LeaseLockTimeoutError(msg) from exc
        except (LockLostError, ForeignEntriesLeftoverError, OSError) as exc:
            if self._path != self._shown:
                raise self._rewrite_alias_error(exc) from exc
            raise
        return self

    def _describe(self, exc: Exception) -> str:
        """Return *exc*'s text, naming the run's own lock path where it names the alias."""
        return self._scrub_text(str(exc))

    def _scrub_text(self, text: str) -> str:
        result = text.replace(str(self._path), str(self._shown))
        path_parent = str(self._path.parent)
        shown_parent = str(self._shown.parent)
        if path_parent != shown_parent and path_parent not in ("", "/", "."):
            result = result.replace(path_parent, shown_parent)
        return result

    def _rewrite_alias_error(
        self, exc: LockLostError | ForeignEntriesLeftoverError | OSError
    ) -> LockLostError | ForeignEntriesLeftoverError | OSError:
        """Rewrite an xflock/OS error so ephemeral alias paths never leak to callers."""
        rewritten: LockLostError | ForeignEntriesLeftoverError | OSError
        if isinstance(exc, LockLostError):
            rewritten = LockLostError(
                self._scrub_text(str(exc)),
                lock_path=self._shown,
                token=exc.token,
            )
        elif isinstance(exc, ForeignEntriesLeftoverError):
            rewritten = ForeignEntriesLeftoverError(
                exc.errno,
                self._scrub_text(exc.strerror or str(exc)),
                lock_path=self._shown,
                entries=exc.entries,
            )
        elif exc.errno is not None:
            strerror = self._scrub_text(exc.strerror) if exc.strerror is not None else None
            filename = (
                self._scrub_text(exc.filename) if isinstance(exc.filename, str) else exc.filename
            )
            filename2 = (
                self._scrub_text(exc.filename2) if isinstance(exc.filename2, str) else exc.filename2
            )
            if filename2 is not None:
                rewritten = type(exc)(exc.errno, strerror, filename, None, filename2)
            elif filename is not None:
                rewritten = type(exc)(exc.errno, strerror, filename)
            else:
                rewritten = type(exc)(exc.errno, strerror)
        else:
            rewritten = type(exc)(
                *(self._scrub_text(arg) if isinstance(arg, str) else arg for arg in exc.args)
            )
        for note in getattr(exc, "__notes__", ()):
            rewritten.add_note(self._scrub_text(note))
        return rewritten

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            self._held.__exit__(exc_type, exc, tb)
        except (LockLostError, ForeignEntriesLeftoverError, OSError) as exit_exc:
            if self._path != self._shown:
                raise self._rewrite_alias_error(exit_exc) from exit_exc
            raise


def _owns_current_lease(path: Path, lease: dict[str, object]) -> bool:
    owner_token = _owned_lease_token(path)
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

    owner_token = secrets.token_hex(16)
    ident = current_process_identity()
    with _LeaseWriteLock(run_dir, make_parents=True) as lock:
        if not force:
            raw = _read_lease_mapping_strict(path, allow_corrupt=False)
            if raw is not None:
                can_take, reason = _can_take_over(
                    raw,
                    lease_path=path,
                    lock_path=lock.lock_path,
                )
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
            "owner_host": ident.host,
            "owner_boot_id": ident.boot_id,
            "owner_pidns": ident.pidns,
            "owner_pid": ident.pid,
            "owner_create_time": ident.create_time,
            "owner_machine_id": ident.machine_id,
            "owner_start_ticks": ident.start_ticks,
            "owner_timens": ident.timens,
            "owner_token": owner_token,
            "started_at": now,
            "last_heartbeat_at": now,
            "heartbeat_seq": 0,
            "command_summary": command_summary,
        }

        atomic_write_text(path, to_yaml_string(data), make_parents=True)

    _remember_owned_lease(path, owner_token)
    log.info("Acquired orchestrator lease: %s (PID %d)", path, ident.pid)
    return path


def update_heartbeat(run_dir: Path) -> bool:
    """Update the heartbeat timestamp and sequence counter in the lease file.

    Returns ``True`` when the lease is still owned by this process and was
    refreshed, or ``False`` when the lease is missing or owned by another token.
    """
    path = _lease_path(run_dir)
    try:
        with _LeaseWriteLock(run_dir):
            raw = _read_lease_mapping_strict(path, allow_corrupt=False)
            if raw is None or not _owns_current_lease(path, raw):
                return False

            raw["last_heartbeat_at"] = _now_iso()
            prev_seq = raw.get("heartbeat_seq", 0)
            if isinstance(prev_seq, int) and not isinstance(prev_seq, bool):
                raw["heartbeat_seq"] = prev_seq + 1
            else:
                raw["heartbeat_seq"] = 1
            atomic_write_text(path, to_yaml_string(raw), make_parents=False)
            return True
    except FileNotFoundError:
        return False


def release_lease(run_dir: Path) -> None:
    """Remove the lease file when the orchestrator finishes."""
    path = _lease_path(run_dir)
    try:
        with _LeaseWriteLock(run_dir):
            raw = _read_lease_mapping_strict(path, allow_corrupt=False)
            if raw is None or not _owns_current_lease(path, raw):
                return
            path.unlink(missing_ok=True)
            log.info("Released orchestrator lease: %s", path)
    except FileNotFoundError:
        return
    finally:
        _forget_owned_lease(path)


class LeaseHeartbeat:
    """Background thread that updates the lease heartbeat and detects lease loss.

    Usage::

        with LeaseHeartbeat(run_dir, on_lease_lost=abort_callback) as hb:
            # ... orchestration work ...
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
        self._interval = float(interval)
        self._stale_threshold_s = float(stale_threshold_s)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._callback_lock = threading.Lock()
        self._on_lease_lost: Callable[[str], None] | None = on_lease_lost
        self._callback_invoked = False
        self.lost_event = threading.Event()
        self.lost_reason: str | None = None
        self._last_success_mono: float = time.monotonic()

    def set_on_lease_lost(self, callback: Callable[[str], None] | None) -> None:
        """Register or clear the lease-loss callback.

        If the lease was already lost before *callback* was installed, invokes
        *callback* immediately so no early loss is missed.
        """
        invoke_reason: str | None = None
        with self._callback_lock:
            self._on_lease_lost = callback
            if callback is not None and self.lost_event.is_set() and not self._callback_invoked:
                self._callback_invoked = True
                invoke_reason = self.lost_reason or "orchestrator lease lost"
        if callback is not None and invoke_reason is not None:
            self._invoke_callback(callback, invoke_reason)

    def start(self) -> None:
        self._last_success_mono = time.monotonic()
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

    def _invoke_callback(self, callback: Callable[[str], None], reason: str) -> None:
        try:
            callback(reason)
        except Exception:
            log.exception("Lease-loss callback failed for %s", self._run_dir)

    def _mark_lost(self, reason: str) -> None:
        callback: Callable[[str], None] | None = None
        with self._callback_lock:
            if self.lost_event.is_set():
                return
            self.lost_reason = reason
            self.lost_event.set()
            if self._on_lease_lost is not None and not self._callback_invoked:
                self._callback_invoked = True
                callback = self._on_lease_lost
        log.error("Orchestrator lease lost for %s: %s", self._run_dir, reason)
        if callback is not None:
            self._invoke_callback(callback, reason)

    def _heartbeat_loop(self) -> None:
        max_failure_window = max(self._interval, self._stale_threshold_s - self._interval)
        retry_delay = min(self._interval, max(0.05, self._interval / 4.0))
        in_retry = False

        while not self._stop.wait(retry_delay if in_retry else self._interval):
            try:
                still_owned = update_heartbeat(self._run_dir)
            except LockLostError as exc:
                self._mark_lost(f"lease mutation lock lost during heartbeat refresh: {exc}")
                return
            except Exception as exc:
                elapsed = time.monotonic() - self._last_success_mono
                if elapsed >= max_failure_window:
                    self._mark_lost(
                        f"heartbeat refresh failed for {elapsed:.1f}s (last error: {exc})"
                    )
                    return
                log.warning(
                    "Failed to update lease heartbeat for %s (retrying; %.1fs since last success)",
                    self._run_dir,
                    elapsed,
                    exc_info=True,
                )
                in_retry = True
                continue

            if not still_owned:
                self._mark_lost("orchestrator lease was removed or taken over by another process")
                return
            self._last_success_mono = time.monotonic()
            in_retry = False

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()
