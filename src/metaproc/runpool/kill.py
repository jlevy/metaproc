"""Kill a running pool — write sentinel file and terminate child process groups.

This module is self-contained within the runpool package: it reads
``runpool-status.yaml``, writes a sentinel file, and sends OS signals.
No dependencies on metaproc engine or domain logic.

Records are read through :class:`RunDirectory`, which reaches the run directory
following only symbolic links that root or the caller owns, never follows a link inside
it, and reports who owns each record. A PID from a record is signaled only once
:func:`judge_target` has verified that the process holding it now is the one the record
names, and that it belongs to the record's owner.
"""

from __future__ import annotations

import contextlib
import errno
import io
import logging
import os
import secrets
import signal
import stat
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self

import psutil
from pydantic import ValidationError
from ruamel.yaml import YAMLError

from metaproc.io import atomic_output_file, from_yaml_string, new_dump_yaml, read_yaml_file
from metaproc.io.process_liveness import (
    OwnerScope,
    is_local_pid_alive,
    owner_scope,
    parse_float,
    parse_pid,
    parse_start_ticks,
    process_identity_matches,
)
from metaproc.output import terminal_safe
from metaproc.paths import POOL_KILL_SENTINEL_FILE, POOL_STATUS_FILE, STATE_DIR
from metaproc.runpool.status import ProcessStatus, RunPoolStatus

log = logging.getLogger(__name__)

TargetVerdict = Literal["verified", "already_exited", "unverified_owner", "foreign_owner"]
"""How :func:`judge_target` judged a recorded PID."""

NOT_SIGNALED_STATUSES = frozenset({"unverified_owner", "foreign_owner"})
"""Statuses of a process that was left alone because it could not be verified, or because
another user runs it. ``--force`` signals both, except a worker of a pool process that is
gone, which ``--force`` signals only when its recorded start matches."""

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_DIR_FD_OPS = bool(
    _O_NOFOLLOW
    and _O_DIRECTORY
    and os.open in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    and os.rename in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
)
# `open(O_NOFOLLOW)` on a symbolic link fails with ELOOP (Linux, macOS) or EMLINK (FreeBSD).
_LINK_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK})
# Walking to a run directory needs only search permission on each directory where
# `O_PATH` exists (Linux); elsewhere each directory on the path must also be readable.
_O_PATH = getattr(os, "O_PATH", 0)
_WALK_FLAGS = (_O_PATH or os.O_RDONLY) | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
_MAX_LINKS_FOLLOWED = 40  # Linux's MAXSYMLINKS
# The largest PID a platform can have (as in `metaproc.io.process_liveness`); `os.kill`
# and `os.pidfd_open` raise `OverflowError` above it.
MAX_PID = 0xFFFF_FFFF if sys.platform == "win32" else 0x7FFF_FFFF
# `pidfd_send_signal` flag (Linux 6.9): signal the process group of the pinned process.
_PIDFD_SIGNAL_PROCESS_GROUP = getattr(signal, "PIDFD_SIGNAL_PROCESS_GROUP", 4)


class UntrustedRunRecordError(RuntimeError):
    """A run-directory entry that ``metaproc kill`` refuses to act on."""


class MalformedRunRecordError(UntrustedRunRecordError):
    """A run record that cannot be decoded, parsed or validated."""

    def __init__(self, path: Path, reason: object) -> None:
        super().__init__(
            f"Cannot parse {terminal_safe(path)}: {terminal_safe(_one_line(reason))}. "
            "Nothing was signaled."
        )


@dataclass(frozen=True)
class RunRecord:
    """A record read from a run directory, with the uid that owns the file."""

    path: Path
    data: Any
    owner_uid: int | None
    """``None`` where the platform has no file owners (Windows)."""


def trusted_link_owners() -> frozenset[int]:
    """Return the uids whose symbolic links ``metaproc kill`` follows to a run directory."""
    return frozenset({0, os.geteuid()})


def _split_path(path: str) -> list[str]:
    return [part for part in path.split(os.sep) if part not in ("", ".")]


def open_run_dir(run_dir: Path) -> int:
    """Open *run_dir* as a directory, following only symbolic links that root or the caller own.

    Each component is opened with ``O_NOFOLLOW`` relative to the directory before it,
    so no directory on the way can be swapped for a link between two steps. A symbolic
    link on the way is followed only when root or the caller owns it; any other link
    raises :class:`UntrustedRunRecordError`, because whoever owns it chooses which run the
    path names, and ``metaproc kill`` run by root would then act on a run of root's
    choosing.

    Where ``O_PATH`` exists (Linux), a link's owner and its target are read from one
    descriptor of the link itself (:func:`_open_component`), so both always describe the
    same link. Elsewhere (macOS) they are read by name in two lookups, and whoever can
    rename entries in the directory that holds a trusted link can swap in a link of
    their own between the two. The operator reference asks that no directory on the
    path be writable by others unless it is sticky, which closes that window too.
    """
    path = os.fspath(run_dir)
    parts = deque(_split_path(path))
    shown = Path("/" if os.path.isabs(path) else ".")
    fd = os.open("/" if os.path.isabs(path) else ".", _WALK_FLAGS)
    links_followed = 0
    try:
        while parts:
            name = parts.popleft()
            opened = _open_component(name, fd)
            if isinstance(opened, int):
                os.close(fd)
                fd = opened
                shown /= name
                continue
            link_owner, target = opened
            if link_owner not in trusted_link_owners():
                raise UntrustedRunRecordError(
                    f"{terminal_safe(shown / name)} is a symbolic link (to "
                    f"{terminal_safe(target)}) owned by uid {link_owner}. metaproc kill "
                    "follows only links that root or you own on the way to a run "
                    "directory, since whoever owns a link chooses which run it names. "
                    "Name the run directory itself. Nothing was signaled."
                )
            links_followed += 1
            if links_followed > _MAX_LINKS_FOLLOWED:
                raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), path)
            parts.extendleft(reversed(_split_path(target)))
            if os.path.isabs(target):
                os.close(fd)
                fd = os.open("/", _WALK_FLAGS)
                shown = Path("/")
        return os.open(".", os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC, dir_fd=fd)
    finally:
        os.close(fd)


def _open_component(name: str, dir_fd: int) -> int | tuple[int, str]:
    """Open the directory *name* in *dir_fd*, or read the symbolic link *name* there.

    Returns a descriptor for a directory, or a link's owner and target. With ``O_PATH``
    the entry is opened once without following it, and a link's owner (``fstat``) and
    target (``readlinkat`` with an empty path) both come from that descriptor, so a
    rename between the two cannot pair one link's owner with another link's target.
    Anything else raises ``NotADirectoryError``.
    """
    if _O_PATH:
        entry = os.open(name, _O_PATH | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=dir_fd)
        keep = False
        try:
            st = os.fstat(entry)
            if stat.S_ISDIR(st.st_mode):
                keep = True
                return entry
            if not stat.S_ISLNK(st.st_mode):
                raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), name)
            return st.st_uid, os.readlink("", dir_fd=entry)
        finally:
            if not keep:
                os.close(entry)
    try:
        return os.open(name, _WALK_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno not in _LINK_ERRNOS | {errno.ENOTDIR}:
            raise
        # Without O_PATH a link cannot be opened itself: its owner and target are read by
        # name, so the residual race in `open_run_dir`'s docstring remains here.
        link = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if not stat.S_ISLNK(link.st_mode):
            raise
        return link.st_uid, os.readlink(name, dir_fd=dir_fd)


class RunDirectory:
    """A run directory opened for ``metaproc kill``.

    The run directory is reached through :func:`open_run_dir`, which follows only
    symbolic links that root or the caller owns, and ``.state/`` and the records are
    opened without following symbolic links (``O_NOFOLLOW``, relative to the opened
    directory), so a link planted on the way to the run or inside it cannot redirect a
    read, a signal or the kill sentinel to another run or file. Where the platform lacks
    ``O_NOFOLLOW`` and ``dir_fd`` support (Windows, which has no file owners for these
    checks), the run directory is opened as named and the refusal inside it is made with
    ``lstat`` before each access.
    """

    def __init__(self, run_dir: Path) -> None:
        self.path = run_dir
        self._run_fd: int | None = None
        self._state_fd: int | None = None
        self._state_stat: os.stat_result | None = None
        if _DIR_FD_OPS:
            self._run_fd = open_run_dir(run_dir)
            try:
                run_stat = os.fstat(self._run_fd)
                self._open_state(create=False)
            except BaseException:
                self.close()
                raise
        else:
            run_stat = os.stat(run_dir)
            if not stat.S_ISDIR(run_stat.st_mode):
                raise NotADirectoryError(errno.ENOTDIR, "Not a directory", str(run_dir))
            self._check_state_path()
        self.owner_uid: int | None = run_stat.st_uid if sys.platform != "win32" else None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        for fd in (self._state_fd, self._run_fd):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        self._state_fd = None
        self._run_fd = None

    def _link_error(self, path: Path) -> UntrustedRunRecordError:
        return UntrustedRunRecordError(
            f"{terminal_safe(path)} is a symbolic link or not a regular entry; metaproc kill "
            "does not follow links inside a run directory. Nothing was signaled."
        )

    def _open_state(self, *, create: bool) -> None:
        assert self._run_fd is not None
        flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
        try:
            fd = os.open(STATE_DIR, flags, dir_fd=self._run_fd)
        except FileNotFoundError:
            if not create:
                return
            with contextlib.suppress(FileExistsError):
                os.mkdir(STATE_DIR, dir_fd=self._run_fd)
            try:
                fd = os.open(STATE_DIR, flags, dir_fd=self._run_fd)
            except OSError as exc:
                if exc.errno in _LINK_ERRNOS | {errno.ENOTDIR}:
                    raise self._link_error(self.path / STATE_DIR) from exc
                raise
        except OSError as exc:
            if exc.errno in _LINK_ERRNOS | {errno.ENOTDIR}:
                raise self._link_error(self.path / STATE_DIR) from exc
            raise
        self._state_fd = fd
        self._state_stat = os.fstat(fd)

    def _check_state_path(self) -> None:
        """Refuse a ``.state`` that is a link or not a directory (path fallback)."""
        try:
            st = os.lstat(self.path / STATE_DIR)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(st.st_mode) or _is_link_or_reparse_point(st):
            raise self._link_error(self.path / STATE_DIR)
        self._state_stat = st

    def read(self, name: str, *, in_state: bool = True) -> RunRecord | None:
        """Read and parse the YAML record *name*, or return ``None`` when it is absent.

        *name* is looked up in ``.state/``, or with ``in_state=False`` in the run directory
        itself (the legacy status location). A symbolic link or anything other than a
        regular file raises :class:`UntrustedRunRecordError`.
        """
        path = self.path / STATE_DIR / name if in_state else self.path / name
        if not _DIR_FD_OPS:
            return self._read_by_path(path)
        dir_fd = self._state_fd if in_state else self._run_fd
        if dir_fd is None:
            return None
        try:
            fd = os.open(name, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in _LINK_ERRNOS:
                raise self._link_error(path) from exc
            raise
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise self._link_error(path)
            with os.fdopen(os.dup(fd), "rb") as handle:
                raw = handle.read()
        finally:
            os.close(fd)
        return RunRecord(path=path, data=_parse_record(path, raw), owner_uid=_owner_uid_of(st))

    def _read_by_path(self, path: Path) -> RunRecord | None:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(st.st_mode) or _is_link_or_reparse_point(st):
            raise self._link_error(path)
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        return RunRecord(path=path, data=_parse_record(path, raw), owner_uid=_owner_uid_of(st))

    def check_record_owner(self, record: RunRecord, *, force: bool) -> None:
        """Refuse a record that someone other than the run directory's owner wrote.

        Whoever can write a run's records can name any process in them, so a record
        owned by another uid is trusted only with ``--force``.
        """
        if force or record.owner_uid is None or self.owner_uid is None:
            return
        if record.owner_uid != self.owner_uid:
            raise UntrustedRunRecordError(
                f"{terminal_safe(record.path)} is owned by uid {record.owner_uid}, but the "
                f"run directory is owned by uid {self.owner_uid}. Nothing was signaled. "
                "If you trust whoever wrote it, rerun with --force."
            )

    @property
    def opened_by_fd(self) -> bool:
        """Whether the run directory is held open (``dir_fd`` support), not used by path."""
        return self._run_fd is not None

    def state_dir_handle(self) -> tuple[int, Path] | None:
        """Return the opened ``.state/`` as a descriptor and a path that names it.

        On Linux the path is ``/proc/self/fd/<fd>``, which keeps naming the opened
        directory after ``.state`` is renamed or replaced by a link, so a lock taken by
        that path is the opened directory's lock. Elsewhere it is ``<run>/.state`` while
        that still names the opened directory, which a racing writer of the run directory
        can change afterwards. ``None`` without an opened ``.state/`` (no ``dir_fd``
        support, or no ``.state/``), or when ``<run>/.state`` no longer names it.
        """
        if self._state_fd is None or self._state_stat is None:
            return None
        opened = (self._state_stat.st_dev, self._state_stat.st_ino)
        by_fd = Path(f"/proc/self/fd/{self._state_fd}")
        with contextlib.suppress(OSError):
            st = os.stat(by_fd)
            if (st.st_dev, st.st_ino) == opened:
                return self._state_fd, by_fd
        if self.state_dir_unchanged():
            return self._state_fd, self.path / STATE_DIR
        return None

    def state_dir_unchanged(self) -> bool:
        """Return whether ``<run>/.state`` still names the directory that was opened.

        Where ``.state/`` cannot be held open (no ``dir_fd`` support), callers that must
        act on a record by path check this first.
        """
        if self._state_stat is None:
            return False
        try:
            current = os.lstat(self.path / STATE_DIR)
        except OSError:
            return False
        return (
            stat.S_ISDIR(current.st_mode)
            and not _is_link_or_reparse_point(current)
            and (current.st_dev, current.st_ino)
            == (self._state_stat.st_dev, self._state_stat.st_ino)
        )

    def write_state_file(self, name: str, content: str) -> Path:
        """Atomically write *content* to ``.state/<name>`` without following links."""
        path = self.path / STATE_DIR / name
        if not _DIR_FD_OPS:
            self._check_state_path()
            if path.is_symlink():
                raise self._link_error(path)
            with atomic_output_file(path, make_parents=True) as tmp:
                Path(tmp).write_text(content, encoding="utf-8")
            return path
        if self._state_fd is None:
            self._open_state(create=True)
        state_fd = self._state_fd
        assert state_fd is not None
        tmp_name = f".{name}.{secrets.token_hex(8)}.tmp"
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC,
            0o644,
            dir_fd=state_fd,
        )
        try:
            # write-contract: private-staging -- a fresh O_EXCL temp file, published below
            # by renaming it within the same opened directory.
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.rename(tmp_name, name, src_dir_fd=state_fd, dst_dir_fd=state_fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=state_fd)
            raise
        return path


def _is_link_or_reparse_point(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    attributes = getattr(st, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _owner_uid_of(st: os.stat_result) -> int | None:
    return st.st_uid if sys.platform != "win32" else None


def _parse_record(path: Path, raw: bytes) -> Any:
    """Parse the YAML record read from *path*, or raise :class:`MalformedRunRecordError`."""
    try:
        return from_yaml_string(raw.decode("utf-8"))
    except (ValueError, YAMLError) as exc:  # ValueError: UnicodeDecodeError
        raise MalformedRunRecordError(path, exc) from exc


def _one_line(reason: object) -> str:
    """Collapse *reason*'s text (a parser's message spans lines) into one line."""
    return " ".join(str(reason).split())


@dataclass
class KilledProcess:
    """Result of attempting to kill one child process."""

    pid: int
    label: str
    status: str  # "killed", "already_exited", "permission_denied", or a NOT_SIGNALED status


@dataclass
class KillResult:
    """Summary returned by `kill_pool()`."""

    pool_id: str
    requested_at: datetime
    signal_sent: str
    drain: bool
    killed_processes: list[KilledProcess] = field(default_factory=list)
    drained_pending: int = 0
    pool_alive_after: bool = False
    pool_signal: str | None = None
    """How the backup ``SIGTERM`` to the pool process went (``None`` in drain mode):
    ``signaled``, ``already_exited``, ``permission_denied``, or a NOT_SIGNALED status."""
    pool_gone: bool = False
    """Whether the pool process was gone, so that ``--force`` judged its running workers
    on their recorded starts alone and left those without one as ``unverified_owner``."""

    @property
    def signaled_count(self) -> int:
        """How many of the targeted processes were signaled."""
        return sum(1 for kp in self.killed_processes if kp.status == "killed")

    @property
    def left_unsignaled(self) -> bool:
        """Whether a recorded process was left alone with a NOT_SIGNALED status."""
        return self.pool_signal in NOT_SIGNALED_STATUSES or any(
            kp.status in NOT_SIGNALED_STATUSES for kp in self.killed_processes
        )

    @property
    def permission_denied(self) -> bool:
        """Whether signaling the pool or a targeted process was refused by the OS."""
        return self.pool_signal == "permission_denied" or any(
            kp.status == "permission_denied" for kp in self.killed_processes
        )


def _render_sentinel(*, reason: str, sig: str, variant: str | None, drain: bool) -> str:
    data = {
        "requested_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "reason": reason,
        "signal": sig,
        "variant": variant,
        "drain": drain,
    }
    # Operators expect every sentinel field present (including `variant: null`
    # when no variant filter was set); disable None suppression.
    buf = io.StringIO()
    new_dump_yaml(suppress_vals=lambda _v: False).dump(data, buf)
    return buf.getvalue()


def _write_sentinel(
    state_dir: Path,
    *,
    reason: str,
    sig: str,
    variant: str | None,
    drain: bool,
) -> Path:
    """Atomically write the kill sentinel file."""
    content = _render_sentinel(reason=reason, sig=sig, variant=variant, drain=drain)
    sentinel_path = state_dir / POOL_KILL_SENTINEL_FILE

    with atomic_output_file(sentinel_path, make_parents=True) as tmp:
        Path(tmp).write_text(content, encoding="utf-8")

    return sentinel_path


def process_real_uid(pid: int) -> int | None:
    """Return the real uid of *pid*, or ``None`` where it cannot be read."""
    try:
        return int(psutil.Process(pid).uids().real)
    except psutil.Error, OSError, AttributeError:  # AttributeError: no uids() on Windows
        return None


def judge_target(
    pid: int,
    *,
    scope_local: bool,
    start_ticks: object,
    create_time: object,
    record_uid: int | None,
    force: bool,
    require_identity: bool = False,
) -> TargetVerdict:
    """Decide whether ``metaproc kill`` may signal the recorded process *pid*.

    - ``already_exited``: the process the record names is gone: no process has *pid*,
      or a later one reuses it.
    - ``unverified_owner``: a process has *pid*, but the record's scope is not this
      host, machine, boot and namespaces, or records no start, or the start cannot be
      read. ``--force`` signals it anyway, unless *require_identity* is set: then only a
      recorded start that matches lets ``--force`` signal it.
    - ``foreign_owner``: the process runs as a different user from the one who owns the
      record. Whoever can write a run directory could otherwise point a more privileged
      operator at any process. ``--force`` signals it anyway.
    - ``verified``: signal it.

    A process that reuses *pid* is never signaled, even with ``--force``.
    """
    if not is_local_pid_alive(pid):
        return "already_exited"
    recorded = parse_start_ticks(start_ticks) is not None or parse_float(create_time) is not None
    identity: bool | None = None
    if scope_local and recorded:
        identity = process_identity_matches(
            pid, create_time=create_time, start_ticks=start_ticks, require_evidence=True
        )
    if identity is False:
        return "already_exited"
    if identity is None and (require_identity or not force):
        return "unverified_owner"
    if force:
        return "verified"
    if record_uid is None or sys.platform == "win32":
        return "verified"
    uid = process_real_uid(pid)
    if uid is None:
        return "unverified_owner"
    return "verified" if uid == record_uid else "foreign_owner"


def _open_pidfd(pid: int) -> int | None:
    pidfd_open = getattr(os, "pidfd_open", None)
    if pidfd_open is None:
        return None
    try:
        return int(pidfd_open(pid))
    except OSError:
        return None


def _send_signal(pid: int, sig: int, pidfd: int | None) -> str:
    """Signal *pid* (through *pidfd* when given) and return a status string."""
    try:
        if pidfd is not None:
            signal.pidfd_send_signal(pidfd, sig)  # pyright: ignore[reportAttributeAccessIssue]
        else:
            os.kill(pid, sig)
    except ProcessLookupError:
        return "already_exited"
    except PermissionError:
        return "permission_denied"
    return "killed"


def _signal_group(pid: int, sig: int, pidfd: int | None) -> str:
    """Signal the process group that *pid* leads and return a status string.

    Through *pidfd* (``PIDFD_SIGNAL_PROCESS_GROUP``, Linux 6.9 and later) the signal
    reaches the group of the pinned process, whose number cannot be reused while the
    group has members, and never a newer process that has taken the number since. On
    an older kernel, which rejects the flag with ``EINVAL``, or where there are no
    pidfds, the group is signaled by number with ``os.killpg`` after the pinned process
    is checked to be alive: the number could then be reused only if the verified process
    was its group's last member and exited in between.
    """
    if pidfd is not None:
        try:
            signal.pidfd_send_signal(pidfd, sig, None, _PIDFD_SIGNAL_PROCESS_GROUP)  # pyright: ignore[reportAttributeAccessIssue]
        except ProcessLookupError:
            return "already_exited"
        except PermissionError:
            return "permission_denied"
        except OSError as exc:
            if exc.errno != errno.EINVAL:
                raise
            if _send_signal(pid, 0, pidfd) == "already_exited":
                return "already_exited"
        else:
            return "killed"
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        return "already_exited"
    except PermissionError:
        return "permission_denied"
    return "killed"


def signal_verified(
    pid: int,
    sig: int,
    judge: Callable[[], TargetVerdict],
    *,
    group: bool,
) -> str:
    """Signal *pid* only if *judge* verifies it; return a :class:`KilledProcess` status.

    On Linux the PID is pinned with a pidfd before *judge* runs and signaled through it
    afterwards, so the check and the signal see the same process. With *group*, a
    verified process that leads its own process group (a pool child, which is started in
    a new session) is signaled with its whole group, through the same pidfd where the
    kernel supports it (see :func:`_signal_group`). A process that has joined another
    group is signaled alone. Without pidfds (macOS) the PID is signaled by number right
    after *judge* verifies it.

    A PID above the platform's largest names no process and is ``already_exited``.
    """
    if isinstance(pid, bool) or pid <= 0 or pid > MAX_PID:
        return "already_exited"
    pidfd = _open_pidfd(pid)
    try:
        verdict = judge()
        if verdict != "verified":
            return verdict
        if group and hasattr(os, "killpg"):
            try:
                leads_group = os.getpgid(pid) == pid
            except ProcessLookupError:
                return "already_exited"
            except PermissionError:
                return "permission_denied"
            if leads_group:
                return _signal_group(pid, sig, pidfd)
        return _send_signal(pid, sig, pidfd)
    finally:
        if pidfd is not None:
            with contextlib.suppress(OSError):
                os.close(pidfd)


def _kill_with_escalation(pid: int, judge: Callable[[], TargetVerdict]) -> str:
    """SIGTERM → wait(3s) → SIGKILL if the same process is still alive."""
    status = signal_verified(pid, signal.SIGTERM, judge, group=True)
    if status != "killed":
        return status

    # Brief wait for graceful exit, then escalate.
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if judge() != "verified":
            return "killed"
        time.sleep(0.2)

    # Still alive — escalate, judging the PID again first.
    log.warning("Process %d did not exit after SIGTERM; sending SIGKILL", pid)
    signal_verified(pid, signal.SIGKILL, judge, group=True)
    return "killed"


PoolVerdict = Literal["verified", "exited", "unverified", "remote"]


def _pool_scope(status: RunPoolStatus) -> OwnerScope | Literal["absent"]:
    owner = status.owner
    if owner is None:
        return "absent"
    return owner_scope(
        host=owner.host,
        machine_id=owner.machine_id,
        boot_id=owner.boot_id,
        pidns=owner.pidns,
        timens=owner.timens,
    )


def _judge_pool(status: RunPoolStatus, scope: str) -> PoolVerdict:
    """Judge the pool PID: verified, exited, unverified (a live PID), or remote."""
    if scope in ("earlier_boot", "earlier_run"):
        return "exited"
    if scope == "unknown":
        return "remote"
    owner = status.owner
    identity: bool | None = None
    if scope == "local" and owner is not None:
        identity = process_identity_matches(
            status.pid,
            create_time=owner.create_time,
            start_ticks=owner.start_ticks,
            require_evidence=True,
        )
    if identity is True:
        return "verified"
    if identity is False or not is_local_pid_alive(status.pid):
        return "exited"
    return "unverified"


def kill_pool(
    run_dir: Path,
    *,
    variant: str | None = None,
    sig: str = "SIGTERM",
    drain: bool = False,
    force: bool = False,
) -> KillResult:
    """
    Kill a running pool by writing a sentinel and terminating child processes.

    The sentinel file tells the pool's monitor loop to shut down cleanly.
    Direct process kills provide immediate relief even if the pool is sluggish.

    Only processes whose identity :func:`judge_target` verifies are signaled: the pool
    and its running children must still be the processes the status file recorded
    (scope, PID and start), and must run as the user who owns the status file. A
    status file from an earlier release records no identity, so its processes are
    reported as ``unverified_owner`` and signaled only with ``force``.

    `force` sends SIGKILL immediately (no SIGTERM grace period), and also signals a
    process that cannot be verified or that another user owns. When the pool process is
    gone but its status, written in this scope, lists running children, `force` also
    signals those whose recorded start matches, and reports the rest as
    ``unverified_owner``; without it the pool is reported as not running.
    `drain` writes the sentinel but does not kill running processes.

    Raises :class:`FileNotFoundError` when no status file exists,
    :class:`UntrustedRunRecordError` for a symlinked entry, a run directory reached
    through another user's symbolic link, a PID out of range, (without ``force``) a
    record that another user wrote, or (:class:`MalformedRunRecordError`) a record that
    cannot be parsed or validated, and :class:`RuntimeError` when the pool is not
    running or ran elsewhere, or the sentinel cannot be written.
    """
    now = datetime.now(UTC)
    missing = FileNotFoundError(f"No pool status file at {run_dir / STATE_DIR / POOL_STATUS_FILE}")
    try:
        run = RunDirectory(run_dir)
    except FileNotFoundError, NotADirectoryError:
        raise missing from None
    with run:
        # Locate and read pool status, falling back to the legacy location
        # (run_dir / filename) for compat.
        record = run.read(POOL_STATUS_FILE) or run.read(POOL_STATUS_FILE, in_state=False)
        if record is None:
            raise missing
        run.check_record_owner(record, force=force)
        try:
            pool_status = RunPoolStatus.model_validate(record.data)
        except ValidationError as exc:
            raise MalformedRunRecordError(record.path, _validation_reason(exc)) from exc
        return _kill_recorded_pool(
            run, record, pool_status, now=now, variant=variant, sig=sig, drain=drain, force=force
        )


def _validation_reason(exc: ValidationError) -> str:
    """Name the first field that failed validation, and why, without pydantic's URL."""
    errors = exc.errors(include_url=False)
    if not errors:
        return str(exc)
    first = errors[0]
    where = ".".join(str(part) for part in first["loc"]) or "the record"
    more = f" (and {len(errors) - 1} more)" if len(errors) > 1 else ""
    return f"{where}: {first['msg']}{more}"


def _kill_recorded_pool(
    run: RunDirectory,
    record: RunRecord,
    pool_status: RunPoolStatus,
    *,
    now: datetime,
    variant: str | None,
    sig: str,
    drain: bool,
    force: bool,
) -> KillResult:
    pool_name = f"Pool {terminal_safe(pool_status.pool_id)} (pid {pool_status.pid})"
    targets = _select_targets(pool_status.processes, variant)
    for pid in (pool_status.pid, *(parse_pid(p.pid) for p in targets)):
        if pid is not None and pid > MAX_PID:
            raise UntrustedRunRecordError(
                f"{terminal_safe(record.path)} names PID {pid}, which is out of range for a "
                "process ID. Nothing was signaled."
            )
    scope = _pool_scope(pool_status)
    verdict = "exited" if pool_status.stopped_at is not None else _judge_pool(pool_status, scope)
    # Children run in their own sessions, so they can outlive a pool that was SIGKILLed
    # or OOM-killed. With `force`, a child is signaled only when its start, recorded in
    # this scope, matches: with the pool gone nothing else vouches for the status, so
    # `force` does not stand in for a missing or unreadable start (`require_identity`).
    orphans = (
        verdict == "exited"
        and pool_status.stopped_at is None
        and scope == "local"
        and not drain
        and bool(targets)
    )
    if verdict == "exited" and not (orphans and force):
        hint = (
            f"; its status lists {len(targets)} running processes that may have outlived it. "
            "Rerun with --force to stop those that can still be verified"
            if orphans
            else ""
        )
        raise RuntimeError(f"{pool_name} is not running{hint}")
    if verdict == "remote":
        raise RuntimeError(
            f"{pool_name} ran on a different host, machine, boot session, PID namespace, or "
            "time namespace, so its processes cannot be signaled from here. Nothing was "
            "signaled."
        )

    # Write sentinel file.
    effective_sig = "SIGKILL" if force else sig
    try:
        sentinel = run.write_state_file(
            POOL_KILL_SENTINEL_FILE,
            _render_sentinel(
                reason="user_requested", sig=effective_sig, variant=variant, drain=drain
            ),
        )
    except OSError as exc:
        raise RuntimeError(
            f"Cannot write the kill sentinel in {terminal_safe(run.path / STATE_DIR)}: "
            f"{exc.strerror or exc}. Nothing was signaled."
        ) from exc
    log.info("Kill sentinel written to %s", sentinel)

    result = KillResult(
        pool_id=pool_status.pool_id,
        requested_at=now,
        signal_sent=effective_sig,
        drain=drain,
        drained_pending=pool_status.pending_count,
    )

    if drain:
        # Drain mode — don't kill processes, just let the pool wind down.
        result.pool_alive_after = True
        return result

    scope_local = scope == "local"

    # Kill child process groups directly.
    os_sig = signal.SIGKILL if force else signal.SIGTERM

    for proc_status in targets:
        pid = parse_pid(proc_status.pid)
        if pid is None:
            continue

        def judge(pid: int = pid, proc_status: ProcessStatus = proc_status) -> TargetVerdict:
            return judge_target(
                pid,
                scope_local=scope_local,
                start_ticks=proc_status.start_ticks,
                create_time=proc_status.create_time,
                record_uid=record.owner_uid,
                force=force,
                require_identity=orphans,
            )

        if force:
            status = signal_verified(pid, os_sig, judge, group=True)
        else:
            status = _kill_with_escalation(pid, judge)
        result.killed_processes.append(
            KilledProcess(
                pid=pid,
                label=proc_status.label,
                status=status,
            )
        )

    if orphans:
        result.pool_signal = "already_exited"
        result.pool_gone = True
        return result

    owner = pool_status.owner

    def judge_pool() -> TargetVerdict:
        return judge_target(
            pool_status.pid,
            scope_local=scope_local,
            start_ticks=None if owner is None else owner.start_ticks,
            create_time=None if owner is None else owner.create_time,
            record_uid=record.owner_uid,
            force=force,
        )

    # Send SIGTERM to the pool process itself as a backup.
    pool_signal = signal_verified(pool_status.pid, signal.SIGTERM, judge_pool, group=False)
    result.pool_signal = "signaled" if pool_signal == "killed" else pool_signal

    # Brief poll to check if a signaled pool exited.
    deadline = time.monotonic() + 3.0
    while pool_signal == "killed" and time.monotonic() < deadline:
        if judge_pool() == "already_exited":
            break
        time.sleep(0.5)

    result.pool_alive_after = judge_pool() != "already_exited"
    return result


def _select_targets(processes: list[ProcessStatus], variant: str | None) -> list[ProcessStatus]:
    """Filter to running processes, optionally by variant label prefix."""
    running = [p for p in processes if p.status == "running"]
    if variant is None:
        return running
    return [p for p in running if p.label.startswith(variant)]


def read_sentinel(run_dir: Path) -> dict[str, object] | None:
    """Read the kill sentinel file if it exists. Returns parsed YAML or None."""
    sentinel_path = run_dir / STATE_DIR / POOL_KILL_SENTINEL_FILE
    if not sentinel_path.exists():
        # Fall back to legacy location.
        sentinel_path = run_dir / POOL_KILL_SENTINEL_FILE
    if not sentinel_path.exists():
        return None
    return read_yaml_file(sentinel_path)


def reap_subprocess_tree(parent_pid: int | None = None) -> dict[str, int]:
    """SIGKILL every descendant of the given process (default: current process).

    Walks the process tree using psutil and sends SIGKILL to every descendant
    in one pass. Used as a hard-stop subprocess cleanup on orchestrator exit
    paths (signal handlers, atexit hooks) that the cooperative
    ``RunPool.shutdown()`` does not run for — i.e., when the orchestrator is
    SIGTERM'd by an external operator and Python's default SIGTERM behavior
    skips cleanup.

    This is a complement to ``RunPool.shutdown()``, not a replacement: the
    cooperative shutdown writes status, releases leases, and tears down
    monitors cleanly. This function is the safety net that ensures no
    adapter-CLI / adapter-cli / vite-node grandchildren survive the orchestrator
    process tree on an unclean exit.

    Returns a dict with counts of killed / not-found / permission-denied
    descendants, for logging by the caller.

    See this regression + the incident analysis for the
    motivating incident: 25 orphan adapter-cli processes from SIGTERM'd T1
    orchestrators consumed 30-90% CPU each for 6+ hours on a single batch.
    """

    target_pid = parent_pid if parent_pid is not None else os.getpid()
    counts = {"killed": 0, "not_found": 0, "permission_denied": 0, "errors": 0}

    try:
        parent = psutil.Process(target_pid)
    except psutil.NoSuchProcess:
        counts["not_found"] += 1
        return counts

    try:
        # recursive=True returns the full descendant tree (children of
        # children of children…). This is what we need — orphan adapter-cli /
        # claude --print / etc. are typically grandchildren.
        descendants = parent.children(recursive=True)
    except psutil.NoSuchProcess, psutil.AccessDenied:
        counts["errors"] += 1
        return counts

    # Kill descendants depth-first (children before parents) so the
    # immediate-child processes don't see their grandchildren spawning new
    # work during the kill window.
    descendants.sort(key=lambda p: -len(p.parents()))

    for proc in descendants:
        try:
            proc.kill()  # SIGKILL; no grace period
            counts["killed"] += 1
        except psutil.NoSuchProcess:
            counts["not_found"] += 1
        except psutil.AccessDenied:
            counts["permission_denied"] += 1
        except Exception:
            log.warning("Failed to kill descendant PID %d", proc.pid, exc_info=True)
            counts["errors"] += 1

    return counts


def install_subprocess_reaper_signal_handlers(*, include_sigint: bool = True) -> None:
    """Install hard-reaper signal handlers for uncooperative process exit.

    Without this, when an operator runs ``kill -TERM <orchestrator_pid>``,
    Python's default SIGTERM behavior is to exit immediately without running
    any cleanup. Any subprocess children spawned by the orchestrator
    (adapter CLIs, adapter-cli, vite-node, etc.) survive as orphans and burn
    CPU until they hit their own timeouts (which can be hours).

    This handler:
    1. Reaps the subprocess tree synchronously (SIGKILL all descendants).
    2. Re-raises the default signal so the orchestrator exits normally.

    ``run-process`` passes ``include_sigint=False`` so ``asyncio.Runner`` owns Ctrl-C
    and can drain run-owned resources cooperatively. SIGTERM remains the hard-stop
    backstop for environments that terminate the orchestrator externally.

    Idempotent — calling twice is a no-op (signal handlers are replaced,
    not stacked).

    Call this once at orchestrator startup, BEFORE any subprocess work
    begins. See this regression + the incident analysis.
    """

    def _handler(signum: int, _frame: object) -> None:
        sig_name = signal.Signals(signum).name
        log.warning("Orchestrator received %s; reaping subprocess tree", sig_name)
        counts = reap_subprocess_tree()
        log.warning(
            "Subprocess tree reaped on %s: killed=%d not_found=%d permission_denied=%d errors=%d",
            sig_name,
            counts["killed"],
            counts["not_found"],
            counts["permission_denied"],
            counts["errors"],
        )
        # Re-raise with default handler so the orchestrator exits.
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    signal.signal(signal.SIGTERM, _handler)
    if include_sigint:
        signal.signal(signal.SIGINT, _handler)
