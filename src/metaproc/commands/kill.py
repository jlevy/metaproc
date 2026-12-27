"""metaproc kill — terminate a running pool or local orchestrator."""

from __future__ import annotations

import json
import logging
import signal as signal_mod
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import typer
from xflock import LockLostError

from metaproc.cli import app, get_output
from metaproc.io.orchestrator_lease import (
    LEASE_SCHEMA_VERSION,
    LeaseLockTimeoutError,
    clear_orchestrator_lease,
    clear_orchestrator_lease_in,
)
from metaproc.io.process_liveness import (
    is_local_pid_alive,
    owner_scope,
    parse_float,
    parse_pid,
    parse_start_ticks,
    process_identity_matches,
)
from metaproc.output import OutputFormat, terminal_safe
from metaproc.paths import ORCHESTRATOR_LEASE_FILE
from metaproc.runpool.kill import (
    MAX_PID,
    KillResult,
    RunDirectory,
    TargetVerdict,
    UntrustedRunRecordError,
    kill_pool,
    process_real_uid,
    signal_verified,
)

log = logging.getLogger(__name__)

_FORCE_HINT = (
    "Check the processes listed as unverified_owner or foreign_owner, then rerun with "
    "--force to send SIGKILL anyway."
)
_POOL_GONE_HINT = (
    "The pool process is gone, so --force signaled only the processes whose recorded "
    "start matches. Check the processes listed as unverified_owner, and stop any that "
    "belong to the pool by PID."
)


def _format_text(result: KillResult) -> str:
    """Format KillResult as a human-readable summary."""
    lines: list[str] = []

    lines.append(f"Pool: {terminal_safe(result.pool_id)}")
    lines.append(f"Kill requested at {result.requested_at:%Y-%m-%d %H:%M:%S}")
    lines.append("")

    if result.drain:
        lines.append(f"  Drain mode: {result.drained_pending} pending items will not be launched")
        lines.append("  Running processes left to finish naturally.")
    else:
        lines.append(
            f"  Signaled {result.signaled_count} of {len(result.killed_processes)} processes "
            f"({result.signal_sent})"
        )
        if result.drained_pending > 0:
            lines.append(
                f"  Drained: {result.drained_pending} pending items (will not be launched)"
            )

    if result.killed_processes:
        lines.append("")
        for kp in result.killed_processes:
            lines.append(f"  PID {kp.pid:<7} {terminal_safe(kp.label):<50} {kp.status}")
    if result.pool_signal is not None:
        lines.append(f"  Pool process: {result.pool_signal}")

    lines.append("")
    if result.pool_alive_after:
        lines.append("Pool still running (drain in progress or waiting for cleanup).")
    else:
        lines.append("Pool shutdown confirmed.")
    if result.left_unsignaled:
        lines.append(_POOL_GONE_HINT if result.pool_gone else _FORCE_HINT)

    return "\n".join(lines)


def _format_json(result: KillResult) -> dict[str, object]:
    """Serialize KillResult to a JSON-compatible dict."""
    d = asdict(result)
    d["requested_at"] = result.requested_at.isoformat()
    d["scope"] = "pool"
    d["left_unsignaled"] = result.left_unsignaled
    d["permission_denied"] = result.permission_denied
    return d


def _kill_local_orchestrator(run_dir: Path, *, sig: str, force: bool) -> dict[str, object] | None:
    """Terminate a local orchestrator when no runpool has initialized yet.

    Early code steps and bundle stages can be running under only the
    orchestrator lease. In that window there is no ``runpool-status.yaml`` for
    :func:`kill_pool` to target, but the lease still gives us a same-host owner
    PID. The lease is read through :class:`RunDirectory`, which refuses symbolic links,
    and a lease that a user other than the run directory's owner wrote is refused
    without ``--force``.
    """
    try:
        run = RunDirectory(run_dir)
    except FileNotFoundError, NotADirectoryError:
        return None
    with run:
        record = run.read(ORCHESTRATOR_LEASE_FILE)
        if record is None:
            return None
        run.check_record_owner(record, force=force)
        return _kill_lease_owner(
            run, record.data, record_uid=record.owner_uid, sig=sig, force=force
        )


def _kill_lease_owner(
    run: RunDirectory, raw: object, *, record_uid: int | None, sig: str, force: bool
) -> dict[str, object] | None:
    """Signal the process that the lease *raw* names, once it is verified.

    The lease's owner is signaled only when its scope is this host, machine, boot and
    namespaces, its recorded start matches the process that holds the PID, and that
    process runs as the user who owns the lease file; ``--force`` skips the last two.
    """
    if not isinstance(raw, dict):
        return None

    owner_host = str(raw.get("owner_host") or "")
    owner_pid = _parse_pid(raw.get("owner_pid"))
    owner_token = str(raw.get("owner_token") or "")
    owner_create_time = parse_float(raw.get("owner_create_time"))
    raw_schema = raw.get("lease_schema")
    is_v2 = (
        isinstance(raw_schema, int)
        and not isinstance(raw_schema, bool)
        and raw_schema >= LEASE_SCHEMA_VERSION
    )
    raw_timens = _text_or_none(raw.get("owner_timens"))
    scope = owner_scope(
        host=owner_host or None,
        machine_id=_text_or_none(raw.get("owner_machine_id")),
        boot_id=_text_or_none(raw.get("owner_boot_id")),
        pidns=_text_or_none(raw.get("owner_pidns")),
        timens=raw_timens,
        require_host=True,
        require_boot_id=is_v2,
        require_pidns=is_v2,
    )
    # Start ticks are comparable only within the time namespace `owner_scope` compared.
    owner_start_ticks = (
        parse_start_ticks(raw.get("owner_start_ticks")) if is_v2 or raw_timens is not None else None
    )

    effective_sig = "SIGKILL" if force else sig
    if scope != "local":
        return {
            "scope": "orchestrator",
            "status": "remote_orchestrator",
            "owner_host": owner_host,
            "owner_pid": owner_pid,
            "signal_sent": effective_sig,
            "lease_cleared": False,
            "message": (
                "No local runpool exists, and the orchestrator lease belongs to a different "
                "host, machine, boot session, PID namespace, or time namespace."
            ),
        }
    if owner_pid is None or owner_pid > MAX_PID:
        return {
            "scope": "orchestrator",
            "status": "missing_owner_pid",
            "owner_host": owner_host,
            "owner_pid": owner_pid,
            "signal_sent": effective_sig,
            "lease_cleared": False,
            "message": (
                "No local runpool exists, and the orchestrator lease has no PID."
                if owner_pid is None
                else (
                    f"No local runpool exists, and the orchestrator lease names PID "
                    f"{owner_pid}, which is out of range for a process ID. Nothing was "
                    "signaled."
                )
            ),
        }

    # Signal only a process whose recorded start identity is verified. `start_ticks` does
    # not move when the wall clock is stepped; `create_time` is only the fallback for
    # leases without it. A recycled PID is skipped and its stale lease cleared, and so is
    # a PID that no process has any more. A recorded start that cannot be verified against
    # a process that exists (its start cannot be read, or the recorded start is later than
    # the live process's) is left alone unless `--force` is given. A lease written by
    # v0.7.0 records no start at all and is signaled by PID, as v0.7.0 did.
    identity = process_identity_matches(
        owner_pid,
        create_time=owner_create_time,
        start_ticks=owner_start_ticks,
        require_evidence=owner_create_time is not None or owner_start_ticks is not None,
    )
    if identity is False:
        lease_cleared, lease_error = _clear_lease(run, owner_token)
        return _with_lease_error(
            {
                "scope": "orchestrator",
                "status": "already_exited",
                "owner_host": owner_host,
                "owner_pid": owner_pid,
                "signal_sent": effective_sig,
                "lease_cleared": lease_cleared,
                "message": (
                    "Orchestrator PID was recycled by a newer process; skipped signaling and "
                    + ("cleared the stale lease." if lease_cleared else _lease_kept(lease_error))
                ),
            },
            lease_error,
        )
    if identity is None and not force and not is_local_pid_alive(owner_pid):
        # The usual reason a start cannot be read: the orchestrator already exited
        # (SIGKILL, OOM kill, or a crash) and left its lease behind.
        lease_cleared, lease_error = _clear_lease(run, owner_token)
        return _with_lease_error(
            {
                "scope": "orchestrator",
                "status": "already_exited",
                "owner_host": owner_host,
                "owner_pid": owner_pid,
                "signal_sent": effective_sig,
                "lease_cleared": lease_cleared,
                "message": (
                    f"No process has PID {owner_pid}: the orchestrator already exited. "
                    "Nothing was signaled, and "
                    + (
                        "its stale lease was cleared."
                        if lease_cleared
                        else _lease_kept(lease_error)
                    )
                ),
            },
            lease_error,
        )
    if identity is None and not force:
        return {
            "scope": "orchestrator",
            "status": "unverified_owner",
            "owner_host": owner_host,
            "owner_pid": owner_pid,
            "signal_sent": effective_sig,
            "lease_cleared": False,
            "message": (
                f"The orchestrator lease's recorded process start cannot be verified against "
                f"PID {owner_pid}, so nothing was signaled and the lease was left in place. "
                "Check the process, then rerun with --force to send SIGKILL anyway."
            ),
        }
    owner_uid = None if force or record_uid is None else process_real_uid(owner_pid)
    if owner_uid is not None and owner_uid != record_uid:
        return {
            "scope": "orchestrator",
            "status": "foreign_owner",
            "owner_host": owner_host,
            "owner_pid": owner_pid,
            "signal_sent": effective_sig,
            "lease_cleared": False,
            "message": (
                f"PID {owner_pid} runs as uid {owner_uid}, but the lease is owned by uid "
                f"{record_uid}, so nothing was signaled and the lease was left in place. "
                "Check the process, then rerun with --force to send SIGKILL anyway."
            ),
        }

    os_sig = signal_mod.SIGKILL if force else _parse_signal(effective_sig)

    def judge() -> TargetVerdict:
        # Run after the PID is pinned: the pinned process must still be the one judged.
        again = process_identity_matches(
            owner_pid,
            create_time=owner_create_time,
            start_ticks=owner_start_ticks,
            require_evidence=owner_create_time is not None or owner_start_ticks is not None,
        )
        if again is False or not is_local_pid_alive(owner_pid):
            return "already_exited"
        return "verified"

    status = signal_verified(owner_pid, os_sig, judge, group=False)
    if status == "killed":
        status = "signaled"
    if status == "signaled":
        status = _wait_for_exit(
            owner_pid, create_time=owner_create_time, start_ticks=owner_start_ticks
        )
    lease_cleared, lease_error = False, None
    if status in {"terminated", "already_exited"}:
        lease_cleared, lease_error = _clear_lease(run, owner_token)
    message = "No runpool exists; targeted the local orchestrator lease owner."
    if lease_error is not None:
        message += f" Could not confirm that its lease was cleared: {lease_error}"

    return _with_lease_error(
        {
            "scope": "orchestrator",
            "status": status,
            "owner_host": owner_host,
            "owner_pid": owner_pid,
            "signal_sent": effective_sig,
            "lease_cleared": lease_cleared,
            "message": message,
        },
        lease_error,
    )


_LEASE_KEPT = "left the lease in place: it has no token, or it changed or moved since it was read."


def _lease_kept(lease_error: str | None) -> str:
    # An error can come after the lease was unlinked (a failed or lost lock release),
    # so it is reported as an unconfirmed clear, not as a lease left in place.
    if lease_error is None:
        return _LEASE_KEPT
    return f"could not confirm that the lease was cleared: {lease_error}"


def _with_lease_error(result: dict[str, object], lease_error: str | None) -> dict[str, object]:
    """Add ``lease_error`` to *result* when clearing the lease failed, not just declined."""
    if lease_error is not None:
        result["lease_error"] = lease_error
    return result


def _clear_lease(run: RunDirectory, owner_token: str) -> tuple[bool, str | None]:
    """Clear the lease that was judged, by its token, in the ``.state/`` that was opened.

    Returns whether the lease was cleared, and why not when an error prevented it (the
    lease lock was not free in time, or the file system refused). A lease without a
    token, or one that changed or moved since it was read, is left in place without an
    error. Where ``.state/`` cannot be held open (no ``dir_fd`` support), the lease is
    cleared by path only while ``<run>/.state`` still names the directory it was read
    from.
    """
    if not owner_token:
        return False, None
    try:
        handle = run.state_dir_handle()
        if handle is not None:
            state_fd, state_dir = handle
            cleared = clear_orchestrator_lease_in(
                run.path, state_fd, state_dir, owner_token=owner_token
            )
            return cleared, None
        if run.opened_by_fd or not run.state_dir_unchanged():
            return False, None
        return clear_orchestrator_lease(run.path, owner_token=owner_token), None
    except LeaseLockTimeoutError as exc:
        # The message names the run's own lock path, not the `/proc/self/fd` alias the
        # lock was taken by, which means nothing once `kill` has exited.
        log.warning("Could not clear the orchestrator lease in %s: %s", run.path, exc)
        return False, str(exc)
    except (OSError, LockLostError) as exc:
        # xflock reports the lease lock lost when the path it was taken by no longer
        # names it, as when `.state` is swapped where the lock is taken by path.
        log.warning("Could not clear the orchestrator lease in %s: %s", run.path, exc)
        return False, _error_text(exc)


def _parse_pid(value: Any) -> int | None:
    return parse_pid(value)


def _text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _parse_signal(value: str) -> signal_mod.Signals:
    try:
        return signal_mod.Signals[value]
    except KeyError:
        raise ValueError("Signal must be SIGTERM or SIGKILL") from None


def _wait_for_exit(
    pid: int, *, create_time: float | None = None, start_ticks: int | None = None
) -> str:
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not is_local_pid_alive(pid, create_time=create_time, start_ticks=start_ticks):
            return "terminated"
        time.sleep(0.2)
    return "still_running"


def _format_orchestrator_text(result: dict[str, object]) -> str:
    lines = [
        "No runpool status file found; targeted the orchestrator lease instead.",
        f"Orchestrator: {terminal_safe(result.get('owner_host'))} PID {result.get('owner_pid')}",
        f"Signal: {result.get('signal_sent')}",
        f"Status: {result.get('status')}",
        f"Lease cleared: {result.get('lease_cleared')}",
    ]
    message = result.get("message")
    if message:
        # A lease error can quote a lock owner's record, which another user may write.
        lines.append(terminal_safe(message))
    return "\n".join(lines)


@app.command()
def kill(
    run_dir: Path = typer.Argument(..., help="Path to the run directory"),
    variant: str | None = typer.Option(
        None, "--variant", help="Kill only processes for a specific variant"
    ),  # noqa: UP007
    signal: str = typer.Option(
        "SIGTERM", "--signal", help="Signal to send: SIGTERM (default) or SIGKILL"
    ),
    drain: bool = typer.Option(
        False, "--drain", help="Don't kill running processes, just prevent new launches"
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help=(
            "SIGKILL immediately, skip graceful SIGTERM phase; also signal a process whose "
            "recorded start or owner cannot be verified, and act on records that a user "
            "other than the run directory's owner wrote"
        ),
    ),
    format: str | None = typer.Option(  # noqa: UP007
        None, "--format", help="Output format: text or json"
    ),
) -> None:
    """Terminate a running pool, or the local orchestrator before pool startup."""
    out = get_output()
    use_json = (format == "json") or (out.format == OutputFormat.JSON)

    try:
        result = kill_pool(run_dir, variant=variant, sig=signal, drain=drain, force=force)
    except FileNotFoundError as pool_error:
        error: Exception = pool_error
        try:
            orchestrator_result = _kill_local_orchestrator(run_dir, sig=signal, force=force)
        except (ValueError, UntrustedRunRecordError, OSError) as orchestrator_error:
            orchestrator_result = None
            error = orchestrator_error
        if orchestrator_result is not None:
            if use_json:
                json.dump(orchestrator_result, sys.stdout, default=str, indent=2)
                sys.stdout.write("\n")
            else:
                out.data(_format_orchestrator_text(orchestrator_result))
            if orchestrator_result["status"] in {
                "permission_denied",
                "remote_orchestrator",
                "missing_owner_pid",
                "still_running",
                "unverified_owner",
                "foreign_owner",
            }:
                raise SystemExit(1) from None
            return
        _report_error(error, use_json=use_json)
        raise SystemExit(1) from error
    except (RuntimeError, OSError) as e:
        _report_error(e, use_json=use_json)
        raise SystemExit(1) from e

    if use_json:
        json.dump(_format_json(result), sys.stdout, default=str, indent=2)
        sys.stdout.write("\n")
    else:
        out.data(_format_text(result))
    if result.left_unsignaled or result.permission_denied:
        raise SystemExit(1)


def _error_text(error: Exception) -> str:
    """Describe *error* in one line; an ``OSError`` without a message of its own is
    described by its reason and path, so none ends ``metaproc kill`` in a traceback."""
    if isinstance(error, OSError) and error.strerror and not isinstance(error, FileNotFoundError):
        path = f": {terminal_safe(error.filename)}" if error.filename is not None else ""
        return f"{error.strerror}{path}"
    return str(error)


def _report_error(error: Exception, *, use_json: bool) -> None:
    message = _error_text(error)
    if use_json:
        json.dump({"error": message}, sys.stdout)
        sys.stdout.write("\n")
    else:
        get_output().error(message)
