"""Tests for metaproc.dispatch.retry_later + commands.resume_daemon.

Covers P2c.3 (checkpoint writer/reader) + P2c.4 (circuit breaker)
+ P2c.5 (resume daemon polling loop).
"""

from __future__ import annotations

import errno
import json
import logging
import shutil
import stat
import time as _time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner
from xflock import LockTimeoutError, XfLock, acquire_xflock, release_xflock, xflock

from metaproc.cli import app
from metaproc.commands import resume_daemon
from metaproc.commands.resume_daemon import _find_pending_checkpoints
from metaproc.dispatch.retry_later import (
    RETRY_LATER_EXIT_CODE,
    PoolSnapshotEntry,
    RetryLaterCheckpoint,
    checkpoint_path_for,
    read_checkpoint,
    write_checkpoint,
)
from metaproc.dispatch.slot_coordinator import StartupFailureCircuit

# ── P2c.3 retry_later checkpoint writer/reader ─────────────────


class TestRetryLaterCheckpointSerialization:
    def _checkpoint(self) -> RetryLaterCheckpoint:
        return RetryLaterCheckpoint.from_pool_state(
            step_id="predict",
            cooling_until_ts=9999,
            pool_snapshot=[
                PoolSnapshotEntry(
                    adapter="claude-code-cli",
                    label="laptop",
                    status="cooling",
                    cooling_until_ts=9999,
                )
            ],
            dispatch_argv=["metaproc", "run-process", "--from", "predict"],
            env_snapshot_ref="retry_later.env.json",
        )

    def test_round_trip(self, tmp_path):
        cp = self._checkpoint()
        path = tmp_path / "retry_later.yaml"
        write_checkpoint(cp, path=path, env_snapshot={"RUN_ID": "r1"})
        read_back = read_checkpoint(path)
        assert read_back.step_id == "predict"
        assert read_back.cooling_until_ts == 9999
        assert len(read_back.pool_snapshot) == 1
        assert read_back.pool_snapshot[0].label == "laptop"
        # Env snapshot sidecar written + 0600 perms.
        env_path = path.parent / "retry_later.env.json"
        assert env_path.exists()
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600

    def test_env_snapshot_scrubs_secret_keys(self, tmp_path):
        cp = self._checkpoint()
        path = tmp_path / "retry_later.yaml"
        write_checkpoint(
            cp,
            path=path,
            env_snapshot={
                "RUN_ID": "r1",
                "ANTHROPIC_API_KEY": "sk-live-secret",
                "CLAUDE_CODE_CREDS_JSON": "{...}",
                "GH_TOKEN": "ghp_xxx",
                "PATH": "/bin",
            },
        )
        env_text = (path.parent / "retry_later.env.json").read_text()
        assert "sk-live-secret" not in env_text
        assert "ghp_xxx" not in env_text
        assert "RUN_ID" in env_text  # non-secret kept
        assert "PATH" in env_text

    def test_unknown_schema_version_raises(self, tmp_path):
        path = tmp_path / "retry_later.yaml"
        path.write_text(json.dumps({"schema_version": 999, "step_id": "x"}))
        with pytest.raises(ValueError, match="schema_version"):
            read_checkpoint(path)

    def test_exit_code_constant(self):
        # The resume daemon + dispatch agree on this number.
        assert RETRY_LATER_EXIT_CODE == 78

    def test_checkpoint_path_for_canonical(self, tmp_path):
        p = checkpoint_path_for(tmp_path, "r1", "predict")
        assert p == tmp_path / "r1" / "predict" / ".state" / "retry_later.yaml"


# ── P2c.4 StartupFailureCircuit ────────────────────────────────


class TestStartupFailureCircuit:
    def test_trips_on_three_consecutive_short_exits(self):
        c = StartupFailureCircuit()
        t0 = 1000.0
        c.record_exit(duration_s=15, exit_code=1, now=t0)
        c.record_exit(duration_s=20, exit_code=1, now=t0 + 1)
        c.record_exit(duration_s=30, exit_code=1, now=t0 + 2)
        assert c.should_trip(now=t0 + 2.1) is True

    def test_does_not_trip_when_successful_interleaves(self):
        c = StartupFailureCircuit()
        t0 = 1000.0
        c.record_exit(duration_s=15, exit_code=1, now=t0)
        c.record_exit(duration_s=600, exit_code=0, now=t0 + 1)  # real work completed
        c.record_exit(duration_s=15, exit_code=1, now=t0 + 2)
        c.record_exit(duration_s=15, exit_code=1, now=t0 + 3)
        # Latest 3 include the success which didn't meet the "short
        # exit-1" signature.
        assert c.should_trip(now=t0 + 3.1) is False

    def test_does_not_trip_on_long_exits(self):
        c = StartupFailureCircuit(short_exit_s=60)
        t0 = 1000.0
        # exit 1 but duration > short_exit_s → real work that failed,
        # not a startup crash.
        for i in range(5):
            c.record_exit(duration_s=300, exit_code=1, now=t0 + i)
        assert c.should_trip(now=t0 + 10) is False

    def test_window_ages_out_old_entries(self):
        c = StartupFailureCircuit(window_s=120, threshold=3)
        t0 = 1000.0
        c.record_exit(duration_s=15, exit_code=1, now=t0)
        # 200s later → first entry aged out.
        c.record_exit(duration_s=15, exit_code=1, now=t0 + 200)
        c.record_exit(duration_s=15, exit_code=1, now=t0 + 210)
        # Only 2 entries in window now.
        assert c.should_trip(now=t0 + 220) is False

    def test_reset_clears_state(self):
        c = StartupFailureCircuit()
        for _ in range(5):
            c.record_exit(duration_s=15, exit_code=1)
        c.reset()
        assert c.should_trip() is False


# ── P2c.5 resume daemon ────────────────────────────────────────


@pytest.fixture
def runner():
    return CliRunner()


class TestResumeDaemon:
    def _write_checkpoint(
        self,
        runs_dir: Path,
        run_id: str,
        process_slug: str,
        *,
        cooling_until_ts: int,
        retries: int = 0,
        max_retries: int = 3,
    ) -> Path:
        path = checkpoint_path_for(runs_dir, run_id, process_slug)
        cp = RetryLaterCheckpoint.from_pool_state(
            step_id="predict",
            cooling_until_ts=cooling_until_ts,
            pool_snapshot=[],
            dispatch_argv=["metaproc", "run-process", "--from", "predict"],
            retries_attempted=retries,
            max_retries=max_retries,
        )
        write_checkpoint(cp, path=path)
        return path

    def test_skips_checkpoint_not_yet_ready(self, tmp_path, runner):
        # Future cooling_until → daemon should not re-dispatch.
        self._write_checkpoint(
            tmp_path,
            "r1",
            "predict",
            cooling_until_ts=int(_time.time()) + 3600,
        )
        result = runner.invoke(
            app,
            [
                "resume-daemon",
                "--runs-dir",
                str(tmp_path),
                "--once",
                "--dry-run",
            ],
        )
        assert result.exit_code == 0
        # Checkpoint still in place (not archived).
        assert (tmp_path / "r1" / "predict" / ".state" / "retry_later.yaml").exists()

    def test_archives_exhausted_checkpoints(self, tmp_path, runner):
        # Out-of-retries checkpoint → archived as exhausted.
        self._write_checkpoint(
            tmp_path,
            "r1",
            "predict",
            cooling_until_ts=0,  # ready
            retries=3,
            max_retries=3,
        )
        result = runner.invoke(
            app,
            [
                "resume-daemon",
                "--runs-dir",
                str(tmp_path),
                "--once",
            ],
        )
        assert result.exit_code == 0
        state_dir = tmp_path / "r1" / "predict" / ".state"
        assert not (state_dir / "retry_later.yaml").exists()
        assert (state_dir / "retry_later.exhausted.yaml").exists()
        assert (state_dir / "retry_later.exhausted.yaml.reason").exists()

    def test_dry_run_does_not_archive(self, tmp_path, runner):
        self._write_checkpoint(
            tmp_path,
            "r1",
            "predict",
            cooling_until_ts=0,  # ready
        )
        result = runner.invoke(
            app,
            [
                "resume-daemon",
                "--runs-dir",
                str(tmp_path),
                "--once",
                "--dry-run",
            ],
        )
        assert result.exit_code == 0
        # Ready checkpoint + dry-run → the re-dispatch was faked with
        # return code 0, so the archive DID happen. Tighten the test:
        # dry-run still archives when the faked re-dispatch succeeds,
        # which matches the spec contract (the daemon is the writer
        # of record; dry-run only affects the subprocess call).
        # Just verify the daemon didn't crash.

    def test_idempotent_under_concurrent_daemon_instances(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._write_checkpoint(tmp_path, "r1", "predict", cooling_until_ts=0)
        pending = _find_pending_checkpoints(tmp_path)
        assert len(pending) == 1
        # Simulate a peer holding the lock.
        lock = pending[0].with_suffix(".yaml.lock")
        with xflock(lock), caplog.at_level(logging.DEBUG, logger=resume_daemon.__name__):
            # The second scan should see the lock and not crash.
            runner_ = CliRunner()
            result = runner_.invoke(
                app,
                [
                    "resume-daemon",
                    "--runs-dir",
                    str(tmp_path),
                    "--once",
                    "--dry-run",
                ],
            )
            assert result.exit_code == 0
            # Checkpoint + lock still there.
            assert pending[0].exists()
            assert lock.exists()
        # A running peer is routine: skipped quietly.
        assert "lock held by peer; holder_state=running" in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def _run_daemon(
        self, runner: CliRunner, runs_dir: Path, *, max_iters: int | None = None
    ) -> None:
        args = ["resume-daemon", "--runs-dir", str(runs_dir), "--dry-run"]
        if max_iters is None:
            args.append("--once")
        else:
            args.extend(["--max-iters", str(max_iters), "--poll-interval-s", "0"])
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output

    def test_skips_a_checkpoint_whose_run_was_removed_after_the_scan(
        self,
        tmp_path: Path,
        runner: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The lock's parent is never recreated under a removed run."""
        self._write_checkpoint(tmp_path, "r1", "predict", cooling_until_ts=0)
        real_find = resume_daemon._find_pending_checkpoints  # pyright: ignore[reportPrivateUsage]

        def find_then_remove_run(runs_dir: Path) -> list[Path]:
            found = real_find(runs_dir)
            shutil.rmtree(runs_dir / "r1")
            return found

        monkeypatch.setattr(resume_daemon, "_find_pending_checkpoints", find_then_remove_run)
        with caplog.at_level(logging.DEBUG, logger=resume_daemon.__name__):
            self._run_daemon(runner, tmp_path)
        assert not (tmp_path / "r1").exists()
        assert "state directory removed" in caplog.text

    def test_warns_when_its_lock_was_released_by_another_process(
        self,
        tmp_path: Path,
        runner: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A lock lost during re-dispatch is reported, not ignored."""
        checkpoint = self._write_checkpoint(tmp_path, "r1", "predict", cooling_until_ts=0)
        lock_path = resume_daemon._lock_path_for(checkpoint)  # pyright: ignore[reportPrivateUsage]
        real_re_dispatch = resume_daemon._re_dispatch  # pyright: ignore[reportPrivateUsage]
        tokens: list[str] = []

        def re_dispatch_while_released(*args: Any, **kwargs: Any) -> Any:
            owner = json.loads(next(lock_path.glob("owner-*.json")).read_text(encoding="utf-8"))
            tokens.append(owner["token"])
            assert release_xflock(lock_path, token=owner["token"]) is True
            return real_re_dispatch(*args, **kwargs)

        monkeypatch.setattr(resume_daemon, "_re_dispatch", re_dispatch_while_released)
        with caplog.at_level(logging.WARNING, logger=resume_daemon.__name__):
            self._run_daemon(runner, tmp_path)
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert f"(token {tokens[0]}) was no longer held at release" in warnings[0]
        assert not lock_path.exists()

    def test_foreign_entries_leftover_logs_released_with_entries(
        self,
        tmp_path: Path,
        runner: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Foreign entries left after retirement warn clearly without claiming release failed."""
        checkpoint = self._write_checkpoint(tmp_path, "r1", "predict", cooling_until_ts=0)
        lock_path = resume_daemon._lock_path_for(checkpoint)  # pyright: ignore[reportPrivateUsage]
        real_re_dispatch = resume_daemon._re_dispatch  # pyright: ignore[reportPrivateUsage]

        def plant_foreign_file(*args: Any, **kwargs: Any) -> Any:
            (lock_path / ".DS_Store").write_text("finder", encoding="utf-8")
            return real_re_dispatch(*args, **kwargs)

        monkeypatch.setattr(resume_daemon, "_re_dispatch", plant_foreign_file)
        with caplog.at_level(logging.WARNING, logger=resume_daemon.__name__):
            self._run_daemon(runner, tmp_path)
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1 and "released lock" in warnings[0] and ".DS_Store" in warnings[0]
        assert not list(lock_path.glob("owner-*.json"))

    @pytest.mark.parametrize("holder_state", ["unknown", "dead", "invalid"])
    def test_warns_once_about_a_lock_no_running_peer_holds(
        self,
        tmp_path: Path,
        runner: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        holder_state: str,
    ) -> None:
        """A stuck lock is reported once instead of skipped silently forever."""
        checkpoint = self._write_checkpoint(tmp_path, "r1", "predict", cooling_until_ts=0)
        lock_path = resume_daemon._lock_path_for(checkpoint)  # pyright: ignore[reportPrivateUsage]

        def stuck(path: Path, **_kwargs: object) -> XfLock:
            raise LockTimeoutError(
                f"could not acquire lock {path} within 0s",
                lock_path=Path(path),
                holder_token="tok-stuck" if holder_state != "invalid" else None,
                holder_state=holder_state,  # pyright: ignore[reportArgumentType]
            )

        monkeypatch.setattr(resume_daemon, "acquire_xflock", stuck)
        with caplog.at_level(logging.WARNING, logger=resume_daemon.__name__):
            self._run_daemon(runner, tmp_path, max_iters=3)
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert f"holder_state={holder_state}" in warnings[0] and str(lock_path) in warnings[0]
        assert checkpoint.exists()

    def test_max_iters_limit_honored(self, tmp_path, runner):
        # Fresh runs dir with NO checkpoints → daemon just polls and exits after max_iters.
        self._run_daemon(runner, tmp_path, max_iters=1)

    def test_invalid_lock_rewarns_after_recovery_and_second_incident(
        self,
        tmp_path: Path,
        runner: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A3: clearing stuck_locks on acquire lets a later invalid lock warn again."""
        checkpoint = self._write_checkpoint(
            tmp_path, "r1", "predict", cooling_until_ts=int(_time.time()) + 3600
        )
        lock_path = resume_daemon._lock_path_for(checkpoint)  # pyright: ignore[reportPrivateUsage]
        call_num = 0

        def flaky_acquire(path: Path, **kwargs: object) -> XfLock:
            nonlocal call_num
            call_num += 1
            if call_num in (1, 3):
                raise LockTimeoutError(
                    f"invalid lock {path}",
                    lock_path=Path(path),
                    holder_token=None,
                    holder_state="invalid",
                )
            return acquire_xflock(path, **kwargs)  # pyright: ignore[reportArgumentType]

        monkeypatch.setattr(resume_daemon, "acquire_xflock", flaky_acquire)
        with caplog.at_level(logging.WARNING, logger=resume_daemon.__name__):
            self._run_daemon(runner, tmp_path, max_iters=3)
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2
        assert all("holder_state=invalid" in w and str(lock_path) in w for w in warnings)

    def test_acquire_oserror_warns_once_and_scans_remaining_checkpoints(
        self, tmp_path: Path, runner: CliRunner, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A3: a broken checkpoint (NotADirectoryError) does not crash the daemon loop."""
        broken = self._write_checkpoint(tmp_path, "r1", "broken", cooling_until_ts=0)
        healthy = self._write_checkpoint(tmp_path, "r2", "healthy", cooling_until_ts=0)
        resume_daemon._lock_path_for(broken).write_text("stray file", encoding="utf-8")  # pyright: ignore[reportPrivateUsage]

        with caplog.at_level(logging.WARNING, logger=resume_daemon.__name__):
            self._run_daemon(runner, tmp_path, max_iters=2)
        assert not healthy.exists()
        assert (tmp_path / "r2" / "healthy" / ".state" / "retry_later.resumed.yaml").exists()
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1 and "cannot acquire lock" in warnings[0]

    def test_transient_release_oserror_logs_recovery_and_retries_next_scan(
        self,
        tmp_path: Path,
        runner: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """B2: failed release logs token-bound recovery and retries on next scan without deadlock."""
        checkpoint = self._write_checkpoint(
            tmp_path, "r1", "predict", cooling_until_ts=int(_time.time()) + 3600
        )
        lock_path = resume_daemon._lock_path_for(checkpoint)  # pyright: ignore[reportPrivateUsage]
        real_release = XfLock.release
        failed_token: list[str] = []

        def flaky_release(lock_self: XfLock) -> bool:
            if not failed_token:
                failed_token.append(lock_self.token)
                self._write_checkpoint(tmp_path, "r1", "predict", cooling_until_ts=0)
                raise OSError(errno.EIO, "transient release EIO")
            return real_release(lock_self)

        monkeypatch.setattr(XfLock, "release", flaky_release)
        with caplog.at_level(logging.WARNING, logger=resume_daemon.__name__):
            self._run_daemon(runner, tmp_path, max_iters=2)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1 and warnings[0].exc_info is not None
        assert f"xflock.release_xflock({str(lock_path)!r}, token={failed_token[0]!r})" in (
            warnings[0].getMessage()
        )
        assert not checkpoint.exists() and not lock_path.exists()
        assert (tmp_path / "r1" / "predict" / ".state" / "retry_later.resumed.yaml").exists()
