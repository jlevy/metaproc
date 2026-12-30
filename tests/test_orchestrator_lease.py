"""Tests for orchestrator lease — cross-host safety for concurrent orchestrators."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import psutil
import pytest
from strif import atomic_output_file
from xflock import (
    ForeignEntriesLeftoverError,
    LockLostError,
    acquire_xflock,
    inspect_xflock,
    release_xflock,
    xflock,
)

from metaproc.errors import CLIError
from metaproc.io import read_yaml_file, to_yaml_string
from metaproc.io.orchestrator_lease import (
    LEASE_SCHEMA_VERSION,
    LeaseHeartbeat,
    _lease_lock_path,
    _lease_write_lock,
    _now_iso,
    _reset_owned_lease_tokens_in_child,
    acquire_lease,
    clear_orchestrator_lease,
    is_orchestrator_alive,
    release_lease,
    update_heartbeat,
)
from metaproc.paths import ORCHESTRATOR_LEASE_FILE, STATE_DIR

_CRASHED_HOLDER = Path(__file__).with_name("crashed_lock_holder.py")


class TestAcquireLease:
    def test_acquires_on_empty_dir(self, tmp_path: Path) -> None:
        path = acquire_lease(tmp_path, command_summary="test run")
        assert path.exists()

        data = read_yaml_file(path)
        assert data["owner_type"] == "local"
        assert data["owner_pid"] == os.getpid()
        assert data["command_summary"] == "test run"
        assert "started_at" in data
        assert "last_heartbeat_at" in data

    def test_rejects_live_lease(self, tmp_path: Path) -> None:
        """Cannot acquire if another process holds a live lease."""
        acquire_lease(tmp_path)

        with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
            acquire_lease(tmp_path)

    def test_force_overrides_live_lease(self, tmp_path: Path) -> None:
        """--force takes over a live lease."""
        acquire_lease(tmp_path)
        second = acquire_lease(tmp_path, force=True)
        assert second.exists()

        data = read_yaml_file(second)
        assert data["owner_pid"] == os.getpid()

    def test_takes_over_stale_lease(self, tmp_path: Path) -> None:
        """Stale lease (expired heartbeat) is taken over automatically."""
        state_dir = tmp_path / STATE_DIR
        state_dir.mkdir(parents=True)
        lease_path = state_dir / ORCHESTRATOR_LEASE_FILE

        # Write a lease with an old heartbeat.
        stale_time = "2020-01-01T00:00:00"
        data = {
            "owner_type": "local",
            "owner_host": "other-host",
            "owner_pid": 99999,
            "started_at": stale_time,
            "last_heartbeat_at": stale_time,
        }
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        # Should take over without error.
        path = acquire_lease(tmp_path)
        new_data = read_yaml_file(path)
        assert new_data["owner_pid"] == os.getpid()

    def test_takes_over_dead_pid_same_host(self, tmp_path: Path) -> None:
        """Lease from a dead PID on the same host is taken over."""
        state_dir = tmp_path / STATE_DIR
        state_dir.mkdir(parents=True)
        lease_path = state_dir / ORCHESTRATOR_LEASE_FILE

        data = {
            "owner_type": "local",
            "owner_host": os.uname().nodename,
            "owner_pid": 2147483647,  # unlikely to be alive
            "started_at": _now_iso(),
            "last_heartbeat_at": _now_iso(),
        }
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        # PID 2147483647 is not alive, so takeover should succeed.
        path = acquire_lease(tmp_path)
        new_data = read_yaml_file(path)
        assert new_data["owner_pid"] == os.getpid()

    def test_lease_write_lock_uses_xflock_directory(self, tmp_path: Path) -> None:
        lock_path = _lease_lock_path(tmp_path)

        with _lease_write_lock(tmp_path):
            info = inspect_xflock(lock_path)
            assert info.status == "locked"
            assert info.token is not None

        assert inspect_xflock(lock_path).status == "unlocked"

    def test_lease_write_lock_raises_lock_lost_when_released_externally(
        self, tmp_path: Path
    ) -> None:
        lock_path = _lease_lock_path(tmp_path)

        with pytest.raises(LockLostError):
            with _lease_write_lock(tmp_path):
                info = inspect_xflock(lock_path)
                assert info.token is not None
                assert release_xflock(lock_path, token=info.token) is True

        assert inspect_xflock(lock_path).status == "unlocked"

    def test_lease_write_lock_reclaims_dead_same_host_owner(self, tmp_path: Path) -> None:
        lock_path = _lease_lock_path(tmp_path)
        subprocess.run(
            [sys.executable, str(_CRASHED_HOLDER), str(lock_path)],
            check=True,
            timeout=15.0,
        )
        assert inspect_xflock(lock_path).status == "locked"

        with _lease_write_lock(tmp_path):
            assert inspect_xflock(lock_path).status == "locked"

        assert inspect_xflock(lock_path).status == "unlocked"

    def test_lease_write_lock_does_not_reclaim_live_same_host_owner_by_age(
        self, tmp_path: Path
    ) -> None:
        lock_path = _lease_lock_path(tmp_path)
        lease = acquire_xflock(lock_path, timeout=1.0, make_parents=True)
        try:
            old = time.time() - 3600
            os.utime(lock_path / "held", (old, old))
            os.utime(lock_path, (old, old))

            with (
                patch("metaproc.io.orchestrator_lease.LEASE_LOCK_TIMEOUT_S", 0.0),
                patch("metaproc.io.orchestrator_lease.LEASE_LOCK_RETRY_S", 0.0),
                pytest.raises(CLIError, match="Timed out waiting for lease lock") as exc_info,
            ):
                with _lease_write_lock(tmp_path):
                    pass
            assert lease.token in str(exc_info.value)

            assert inspect_xflock(lock_path).token == lease.token
        finally:
            assert lease.release() is True

    @pytest.mark.parametrize(
        "entry_name",
        [
            "foreign.txt",
            "owner-20261228T000000Z-000001-abcdef0123456789abcd.json",
        ],
    )
    def test_invalid_lock_container_raises_cli_error_and_release_degrades_gracefully(
        self, tmp_path: Path, entry_name: str
    ) -> None:
        lease_path = acquire_lease(tmp_path)
        lock_path = _lease_lock_path(tmp_path)
        # Replace idle f02 container with a foreign dir or legacy f01 lock dir.
        (lock_path / ".xflock-f02").unlink()
        (lock_path / entry_name).write_text("{}", encoding="utf-8")

        with pytest.raises(CLIError, match="Invalid lease lock container"):
            acquire_lease(tmp_path)

        # Teardown / clear must warn and return cleanly rather than aborting cleanup.
        assert clear_orchestrator_lease(tmp_path) is False
        release_lease(tmp_path)
        assert lease_path.exists()


class TestUpdateHeartbeat:
    def test_updates_timestamp(self, tmp_path: Path) -> None:
        acquire_lease(tmp_path)

        time.sleep(0.1)
        update_heartbeat(tmp_path)
        second = read_yaml_file(tmp_path / STATE_DIR / ORCHESTRATOR_LEASE_FILE)

        # Heartbeat should be updated (may or may not differ at second resolution).
        assert "last_heartbeat_at" in second

    def test_noop_without_lease(self, tmp_path: Path) -> None:
        """No error and no .state dir created if lease doesn't exist."""
        update_heartbeat(tmp_path)
        assert not (tmp_path / STATE_DIR).exists()

    def test_does_not_update_foreign_lease(self, tmp_path: Path) -> None:
        """Heartbeat only updates leases owned by the current process."""
        path = acquire_lease(tmp_path)
        data = read_yaml_file(path)
        data["owner_token"] = "foreign-owner"
        with atomic_output_file(path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        before = data["last_heartbeat_at"]
        time.sleep(0.1)
        update_heartbeat(tmp_path)
        after = read_yaml_file(path)["last_heartbeat_at"]
        assert after == before


class TestReleaseLease:
    def test_removes_lease_file(self, tmp_path: Path) -> None:
        path = acquire_lease(tmp_path)
        assert path.exists()
        release_lease(tmp_path)
        assert not path.exists()

    def test_noop_without_lease(self, tmp_path: Path) -> None:
        """No error and no .state dir created if lease doesn't exist."""
        release_lease(tmp_path)
        assert clear_orchestrator_lease(tmp_path) is False
        assert not (tmp_path / STATE_DIR).exists()

    def test_preserves_foreign_lease(self, tmp_path: Path) -> None:
        """Release must not remove a lease taken over by another owner."""
        path = acquire_lease(tmp_path)
        data = read_yaml_file(path)
        data["owner_token"] = "foreign-owner"
        with atomic_output_file(path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        release_lease(tmp_path)
        assert path.exists()

    def test_release_and_clear_tolerate_foreign_entries_leftover(self, tmp_path: Path) -> None:
        err = ForeignEntriesLeftoverError(
            "leftover", lock_path=_lease_lock_path(tmp_path), token="tok", entries=("x",)
        )

        @contextlib.contextmanager
        def dirty_xflock(p: Path, **kwargs: Any):
            with xflock(p, **kwargs):
                yield
            raise err

        path = acquire_lease(tmp_path)
        with patch("metaproc.io.orchestrator_lease.xflock", side_effect=dirty_xflock):
            release_lease(tmp_path)
        assert not path.exists()

        path = acquire_lease(tmp_path)
        with patch("metaproc.io.orchestrator_lease.xflock", side_effect=dirty_xflock):
            assert clear_orchestrator_lease(tmp_path) is True
        assert not path.exists()


class TestLeaseLiveness:
    def test_permission_denied_pid_probe_counts_as_alive(self, tmp_path: Path) -> None:
        """AccessDenied means the PID exists, so status must not mark the lease stale."""
        state_dir = tmp_path / STATE_DIR
        state_dir.mkdir(parents=True)
        lease_path = state_dir / ORCHESTRATOR_LEASE_FILE

        data = {
            "owner_type": "local",
            "owner_host": os.uname().nodename,
            "owner_pid": 424242,
            "owner_token": "tok",
            "started_at": _now_iso(),
            "last_heartbeat_at": _now_iso(),
        }
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        with patch(
            "metaproc.io.process_liveness.psutil.Process",
            side_effect=psutil.AccessDenied(424242),
        ):
            assert is_orchestrator_alive(tmp_path) is True

    def test_does_not_evict_proven_live_local_owner_even_with_expired_heartbeat(
        self, tmp_path: Path
    ) -> None:
        """Same-scope live PID is never taken over by age alone."""
        path = acquire_lease(tmp_path)
        data = read_yaml_file(path)
        data["last_heartbeat_at"] = "2020-01-01T00:00:00"
        with atomic_output_file(path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        assert is_orchestrator_alive(tmp_path) is True
        with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
            acquire_lease(tmp_path)

    def test_remote_schema2_lease_uses_fs_mtime_not_skewed_wall_clock(self, tmp_path: Path) -> None:
        state_dir = tmp_path / STATE_DIR
        state_dir.mkdir(parents=True)
        lease_path = state_dir / ORCHESTRATOR_LEASE_FILE
        remote = {
            "lease_schema": LEASE_SCHEMA_VERSION,
            "owner_type": "local",
            "owner_host": "other-host.invalid",
            "owner_boot_id": "remote-boot",
            "owner_pid": 12345,
            "owner_token": "remote-tok",
            "started_at": "2020-01-01T00:00:00",
            "last_heartbeat_at": "2020-01-01T00:00:00",
            "heartbeat_seq": 4,
        }
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(remote), encoding="utf-8")

        # Fresh mtime (just written) despite skewed old ISO timestamp -> refuse takeover.
        with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
            acquire_lease(tmp_path)

        # Future ISO timestamp + old mtime -> stale, allow takeover even when
        # the persistent f02 lock container itself had an older idle mtime.
        remote["last_heartbeat_at"] = "2099-01-01T00:00:00"
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(remote), encoding="utf-8")
        old_mtime = time.time() - 600
        os.utime(lease_path, (old_mtime, old_mtime))
        lock_path = _lease_lock_path(tmp_path)
        assert lock_path.is_dir()
        os.utime(lock_path, (old_mtime - 600, old_mtime - 600))

        acquired = acquire_lease(tmp_path)
        assert read_yaml_file(acquired)["owner_pid"] == os.getpid()

    def test_fork_reset_prevents_child_from_mutating_parent_lease(self, tmp_path: Path) -> None:
        path = acquire_lease(tmp_path)
        _reset_owned_lease_tokens_in_child()
        assert update_heartbeat(tmp_path) is False
        release_lease(tmp_path)
        assert path.exists()


class TestLeaseHeartbeat:
    def test_context_manager(self, tmp_path: Path) -> None:
        acquire_lease(tmp_path)
        with LeaseHeartbeat(tmp_path, interval=1) as heartbeat:
            assert heartbeat.is_running
        assert not heartbeat.is_running

    def test_heartbeat_updates(self, tmp_path: Path) -> None:
        acquire_lease(tmp_path)

        with LeaseHeartbeat(tmp_path, interval=0.05):
            time.sleep(0.2)

        second = read_yaml_file(tmp_path / STATE_DIR / ORCHESTRATOR_LEASE_FILE)
        assert "last_heartbeat_at" in second
        assert second["heartbeat_seq"] >= 1

    def test_heartbeat_detects_displacement_and_invokes_callback(self, tmp_path: Path) -> None:
        acquire_lease(tmp_path)
        reasons: list[str] = []
        with LeaseHeartbeat(tmp_path, interval=0.05, on_lease_lost=reasons.append) as hb:
            # Another orchestrator takes over the lease.
            acquire_lease(tmp_path, force=True)
            assert hb.lost_event.wait(timeout=2.0) is True
        assert hb.lost is True
        assert reasons and "taken over" in reasons[0]

    def test_heartbeat_treats_lock_lost_error_as_fatal(self, tmp_path: Path) -> None:
        acquire_lease(tmp_path)
        reasons: list[str] = []
        with (
            patch(
                "metaproc.io.orchestrator_lease.update_heartbeat",
                side_effect=LockLostError(
                    "stolen", lock_path=_lease_lock_path(tmp_path), token="t"
                ),
            ),
            LeaseHeartbeat(tmp_path, interval=0.05, on_lease_lost=reasons.append) as hb,
        ):
            assert hb.lost_event.wait(timeout=2.0) is True
        assert reasons and "write lock lost" in reasons[0]

    def test_heartbeat_aborts_after_sustained_transient_errors(self, tmp_path: Path) -> None:
        acquire_lease(tmp_path)
        reasons: list[str] = []
        with (
            patch(
                "metaproc.io.orchestrator_lease.update_heartbeat",
                side_effect=OSError("NFS EIO"),
            ),
            LeaseHeartbeat(
                tmp_path,
                interval=0.05,
                stale_threshold_s=0.1,
                on_lease_lost=reasons.append,
            ) as hb,
        ):
            assert hb.lost_event.wait(timeout=2.0) is True
        assert reasons and "NFS EIO" in reasons[0]

    def test_acquire_lease_fails_closed_on_unreadable_lease_file(self, tmp_path: Path) -> None:
        path = acquire_lease(tmp_path)
        with (
            patch(
                "metaproc.io.orchestrator_lease.read_yaml_file",
                side_effect=OSError("transient NFS EIO"),
            ),
            pytest.raises(CLIError, match="Cannot read existing orchestrator lease"),
        ):
            acquire_lease(tmp_path)
        assert path.exists()

    def test_heartbeat_retries_transient_read_error_before_aborting(self, tmp_path: Path) -> None:
        acquire_lease(tmp_path)
        calls = {"n": 0}
        real_read = read_yaml_file

        def flaky_read(p: Path) -> object:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("single transient NFS blip")
            return real_read(p)

        reasons: list[str] = []
        with (
            patch("metaproc.io.orchestrator_lease.read_yaml_file", side_effect=flaky_read),
            LeaseHeartbeat(
                tmp_path,
                interval=0.05,
                stale_threshold_s=1.0,
                on_lease_lost=reasons.append,
            ) as hb,
        ):
            time.sleep(0.25)
            assert hb.lost is False
        assert not reasons
        assert calls["n"] >= 2

    def test_release_lease_skips_lock_when_token_already_forgotten(self, tmp_path: Path) -> None:
        acquire_lease(tmp_path)
        _reset_owned_lease_tokens_in_child()
        with patch(
            "metaproc.io.orchestrator_lease.xflock",
            side_effect=AssertionError("should not acquire lock"),
        ):
            release_lease(tmp_path)

    def test_remote_schema2_stat_error_fails_closed(self, tmp_path: Path) -> None:
        state_dir = tmp_path / STATE_DIR
        state_dir.mkdir(parents=True)
        lease_path = state_dir / ORCHESTRATOR_LEASE_FILE
        remote = {
            "lease_schema": LEASE_SCHEMA_VERSION,
            "owner_type": "local",
            "owner_host": "other-host.invalid",
            "owner_boot_id": "remote-boot",
            "owner_pid": 12345,
            "owner_token": "remote-tok",
            "started_at": "2020-01-01T00:00:00",
            "last_heartbeat_at": "2020-01-01T00:00:00",
            "heartbeat_seq": 1,
        }
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(remote), encoding="utf-8")

        real_stat = Path.stat

        def failing_stat(self: Path, *args: object, **kwargs: object) -> object:
            if self == lease_path:
                raise OSError("ESTALE")
            return real_stat(self, *args, **kwargs)  # type: ignore[arg-type]

        with (
            patch.object(Path, "stat", failing_stat),
            pytest.raises(CLIError, match="Another orchestrator holds the lease"),
        ):
            acquire_lease(tmp_path)
