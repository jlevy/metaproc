"""metaproc resume-daemon — non-LLM checkpoint-driven re-dispatch loop.

plan-2026-04-21-auth-credential-pool.md §Components 10 (P2c.5).

Polls ``<runs_dir>/*/*/.state/retry_later.yaml`` for pending
checkpoints written by ``--auth-retry-later=signal`` dispatches.
When ``now >= checkpoint.cooling_until_ts`` the daemon shells out
``metaproc run-process --from <step_id>`` with the saved argv +
env snapshot, then archives the checkpoint.

Deliberately dumb: no classification, no judgment, no LLM call. A
~200-line polling daemon is what makes overnight runs actually
complete after quota exhaustion (G15 — code-based resume).

Per-operator scope (OQ19): one daemon per operator, polling their
own RUNS_DIR. Cross-user shared checkpoints are out of scope;
shared RUNS_DIR on NFS with one daemon for the team can be a
future revision (schema is version-1-locked already).
"""

from __future__ import annotations

import json as _json
import logging
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import typer
from strif import atomic_output_file
from xflock import (
    ForeignEntriesLeftoverError,
    LockTimeoutError,
    XfLock,
    XfLockError,
    acquire_xflock,
)

from metaproc.cli import app, get_output
from metaproc.dispatch.retry_later import (
    RETRY_LATER_EXIT_CODE,
    RetryLaterCheckpoint,
    read_checkpoint,
)

log = logging.getLogger(__name__)


def _find_pending_checkpoints(runs_dir: Path) -> list[Path]:
    """Return every ``retry_later.yaml`` under *runs_dir*.

    Skips checkpoints already archived (``retry_later.resumed.yaml`` /
    ``retry_later.exhausted.yaml``). Uses glob so the daemon's cost
    stays O(n runs × n processes) rather than walking the whole
    artifact tree.
    """
    if not runs_dir.exists():
        return []
    return sorted(runs_dir.glob("*/*/.state/retry_later.yaml"))


def _lock_path_for(checkpoint_path: Path) -> Path:
    """Per-checkpoint lock dir preventing double-re-dispatch."""
    return checkpoint_path.with_suffix(".yaml.lock")


def _archive_checkpoint(
    checkpoint_path: Path,
    *,
    archive_name: str,
    reason: str,
) -> Path:
    """Rename checkpoint to an archive variant; returns the archived path."""
    archived = checkpoint_path.parent / archive_name
    checkpoint_path.rename(archived)
    # Drop a tombstone so the next daemon scan doesn't re-pick-up.
    reason_path = checkpoint_path.parent / f"{archive_name}.reason"
    with atomic_output_file(reason_path) as tmp:
        tmp.write_text(reason, encoding="utf-8")
        tmp.chmod(0o600)
    return archived


def _re_dispatch(
    checkpoint: RetryLaterCheckpoint,
    *,
    env_snapshot: dict[str, str] | None,
    dry_run: bool,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Shell out ``metaproc run-process --from <step_id>``.

    ``runner`` is an injection seam for tests; defaults to
    ``subprocess.run``. Production swaps it only to intercept for
    logging.
    """
    argv = list(checkpoint.dispatch_argv) or [
        "metaproc",
        "run-process",
        "--from",
        checkpoint.from_step_arg or checkpoint.step_id,
    ]
    run_fn: Any = runner if runner is not None else subprocess.run
    if dry_run:
        log.info("resume-daemon: dry-run, would invoke: %s", argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    env = dict(os.environ)
    if env_snapshot:
        env.update(env_snapshot)
    # capture_output so the daemon's log shows what the re-dispatch
    # printed without losing the child's stdout to the console.
    return run_fn(argv, check=False, env=env, capture_output=True, text=True)


@app.command("resume-daemon")
def resume_daemon_cmd(
    runs_dir: Path = typer.Option(
        Path.cwd() / "runs",
        "--runs-dir",
        help="Base directory holding run artifacts (scans for retry_later.yaml).",
    ),
    poll_interval_s: int = typer.Option(
        60, "--poll-interval-s", help="Seconds between checkpoint scans."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Scan only — don't spawn re-dispatches."),
    once: bool = typer.Option(
        False, "--once", help="Scan a single time and exit (for cron / tests)."
    ),
    max_iters: int | None = typer.Option(
        None, "--max-iters", help="Stop after this many scans; default is forever."
    ),
) -> None:
    """Poll for retry_later.yaml checkpoints and re-dispatch when ready.

    One daemon per operator (per OQ19). Deliberately small: reads
    files, compares timestamps, shells out. No LLM in the loop
    (G15). Recovery for overnight deadline runs doesn't need
    judgment — it needs a process that runs.
    """
    out = get_output()
    out.progress(
        f"resume-daemon: runs_dir={runs_dir} poll={poll_interval_s}s dry_run={dry_run} once={once}"
    )
    iters = 0
    # Per-path warning dedup for stuck locks + retry map for transient release errors.
    stuck_locks: dict[Path, tuple[str | None, str]] = {}
    pending_releases: dict[Path, XfLock] = {}
    while True:
        iters += 1
        scanned = 0
        spawned = 0
        archived = 0
        for p_path, p_lease in list(pending_releases.items()):
            try:
                p_lease.release()
            except ForeignEntriesLeftoverError as exc:
                log.warning(
                    "resume-daemon: released lock %s (token %s), foreign entries remain (%s)",
                    p_path,
                    p_lease.token,
                    ", ".join(exc.entries),
                )
                pending_releases.pop(p_path, None)
            except XfLockError as exc:
                log.warning(
                    "resume-daemon: dropping unrecoverable release retry for %s (token %s): %s",
                    p_path,
                    p_lease.token,
                    exc,
                )
                pending_releases.pop(p_path, None)
            except OSError:
                log.debug("resume-daemon: retry release still failing for %s", p_path)
            else:
                pending_releases.pop(p_path, None)

        checkpoints = _find_pending_checkpoints(runs_dir)
        active_lock_paths = {_lock_path_for(cp) for cp in checkpoints}
        for stale_path in [p for p in stuck_locks if p not in active_lock_paths]:
            stuck_locks.pop(stale_path, None)

        for checkpoint_path in checkpoints:
            scanned += 1
            # Non-blocking idempotency so two daemon instances cannot both
            # re-dispatch the same checkpoint.
            lock_path = _lock_path_for(checkpoint_path)
            if lock_path in pending_releases:
                continue
            try:
                lock_lease = acquire_xflock(lock_path, timeout=0.0)
            except LockTimeoutError as exc:
                state_key = (exc.holder_token, exc.holder_state)
                if exc.holder_state in ("running", "contended"):
                    stuck_locks.pop(lock_path, None)
                    log.debug(
                        "resume-daemon: skipping %s (lock held by peer; holder_state=%s)",
                        checkpoint_path,
                        exc.holder_state,
                    )
                elif stuck_locks.get(lock_path) == state_key:
                    log.debug(
                        "resume-daemon: skipping %s (still held; holder_state=%s)",
                        checkpoint_path,
                        exc.holder_state,
                    )
                else:
                    stuck_locks[lock_path] = state_key
                    log.warning(
                        "resume-daemon: skipping %s until its lock is free (holder_state=%s): %s",
                        checkpoint_path,
                        exc.holder_state,
                        exc,
                    )
                continue
            except FileNotFoundError:
                stuck_locks.pop(lock_path, None)
                log.debug("resume-daemon: skipping %s (state directory removed)", checkpoint_path)
                continue
            except (XfLockError, OSError) as exc:
                log.warning("resume-daemon: skipping %s (lock error: %s)", checkpoint_path, exc)
                continue
            stuck_locks.pop(lock_path, None)
            try:
                try:
                    checkpoint = read_checkpoint(checkpoint_path)
                except (OSError, ValueError) as exc:
                    log.warning(
                        "resume-daemon: cannot read %s: %s",
                        checkpoint_path,
                        exc,
                    )
                    continue

                if (
                    checkpoint.cooling_until_ts is not None
                    and time.time() < checkpoint.cooling_until_ts
                ):
                    log.debug(
                        "resume-daemon: %s not yet ready (ts=%s, now=%s)",
                        checkpoint_path,
                        checkpoint.cooling_until_ts,
                        int(time.time()),
                    )
                    continue

                if checkpoint.retries_attempted >= checkpoint.max_retries:
                    # Out of retries — archive as exhausted so operators
                    # can see what happened without re-scanning every cycle.
                    _archive_checkpoint(
                        checkpoint_path,
                        archive_name="retry_later.exhausted.yaml",
                        reason=(
                            f"retries_attempted={checkpoint.retries_attempted} "
                            f">= max_retries={checkpoint.max_retries}"
                        ),
                    )
                    archived += 1
                    continue

                # Load env snapshot if one exists alongside the checkpoint.
                env_snapshot: dict[str, str] | None = None
                if checkpoint.env_snapshot_ref:
                    env_path = checkpoint_path.parent / checkpoint.env_snapshot_ref
                    if env_path.exists():
                        try:
                            env_snapshot = _json.loads(env_path.read_text())
                        except (OSError, _json.JSONDecodeError) as exc:
                            log.warning(
                                "resume-daemon: cannot read env snapshot %s: %s",
                                env_path,
                                exc,
                            )

                try:
                    result = _re_dispatch(checkpoint, env_snapshot=env_snapshot, dry_run=dry_run)
                    spawned += 1
                except Exception:
                    log.exception("resume-daemon: re-dispatch of %s raised", checkpoint_path)
                    continue

                if result.returncode == 0:
                    _archive_checkpoint(
                        checkpoint_path,
                        archive_name="retry_later.resumed.yaml",
                        reason=f"re-dispatch succeeded at {int(time.time())}",
                    )
                    archived += 1
                    log.info("resume-daemon: re-dispatched %s (ok)", checkpoint_path)
                elif result.returncode == RETRY_LATER_EXIT_CODE:
                    # Still waiting — leave the checkpoint in place, bump
                    # retries_attempted. Next scan will re-evaluate.
                    log.info("resume-daemon: %s re-deferred (exit 78)", checkpoint_path)
                else:
                    # Re-dispatch failed; don't archive, don't loop
                    # forever. Log and leave for the operator.
                    log.warning(
                        "resume-daemon: re-dispatch of %s failed exit=%s stderr=%s",
                        checkpoint_path,
                        result.returncode,
                        (result.stderr or "")[:200],
                    )
            finally:
                try:
                    released = lock_lease.release()
                except ForeignEntriesLeftoverError as exc:
                    log.warning(
                        "resume-daemon: released lock %s (token %s), but foreign entries "
                        "remain (%s); remove them so the next scan can acquire it",
                        lock_path,
                        lock_lease.token,
                        ", ".join(exc.entries),
                    )
                except XfLockError:
                    log.warning(
                        "resume-daemon: failed to release lock %s (token %s); "
                        "if it remains stuck after confirming no re-dispatch is active, run "
                        "xflock release --token %s -- %s",
                        lock_path,
                        lock_lease.token,
                        shlex.quote(lock_lease.token),
                        shlex.quote(str(lock_path)),
                        exc_info=True,
                    )
                except OSError:
                    pending_releases[lock_path] = lock_lease
                    log.warning(
                        "resume-daemon: failed to release lock %s (will retry on next scan); "
                        "if it remains stuck after confirming no re-dispatch is active, run "
                        "xflock release --token %s -- %s",
                        lock_path,
                        shlex.quote(lock_lease.token),
                        shlex.quote(str(lock_path)),
                        exc_info=True,
                    )
                else:
                    if not released:
                        log.warning(
                            "resume-daemon: lock %s (token %s) was no longer held at release; "
                            "another process released or reclaimed it",
                            lock_path,
                            lock_lease.token,
                        )

        out.progress(
            f"resume-daemon iter={iters}: scanned={scanned} spawned={spawned} archived={archived}"
        )
        if once:
            return
        if max_iters is not None and iters >= max_iters:
            return
        try:
            time.sleep(poll_interval_s)
        except KeyboardInterrupt:
            out.progress("resume-daemon: SIGINT; exiting")
            sys.exit(0)
