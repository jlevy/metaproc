"""Tests for orchestrator lease — cross-host safety for concurrent orchestrators."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import psutil
import pytest
from strif import atomic_output_file

from metaproc.errors import CLIError
from metaproc.io import read_yaml_file, to_yaml_string
from metaproc.io.mkdir_lock import OWNER_DIR_NAME, OWNER_RECORD_NAME, release_mkdir_lock
from metaproc.io.orchestrator_lease import (
    STALE_THRESHOLD_S,
    LeaseHeartbeat,
    OrchestratorLeaseLostError,
    _lease_lock_path,
    _LeaseWriteLock,
    _now_iso,
    _parse_iso,
    _parse_pid,
    _reset_after_fork,
    acquire_lease,
    clear_orchestrator_lease,
    is_orchestrator_alive,
    release_lease,
    update_heartbeat,
)
from metaproc.io.process_liveness import local_boot_id, local_pidns
from metaproc.paths import ORCHESTRATOR_LEASE_FILE, STATE_DIR


def _write_owner_dir(lock_path: Path, payload: dict[str, object]) -> None:
    owner_dir = lock_path / OWNER_DIR_NAME
    owner_dir.mkdir(parents=True, exist_ok=True)
    (owner_dir / OWNER_RECORD_NAME).write_text(json.dumps(payload), encoding="utf-8")


class TestAcquireLease:
    def test_acquires_on_empty_dir(self, tmp_path: Path) -> None:
        path = acquire_lease(tmp_path, command_summary="test run")
        assert path.exists()

        data = read_yaml_file(path)
        assert data["lease_schema"] == 2
        assert data["owner_type"] == "local"
        assert data["owner_pid"] == os.getpid()
        assert data["owner_boot_id"] == local_boot_id()
        assert data.get("owner_pidns") == local_pidns()
        assert isinstance(data["owner_create_time"], float)
        assert data["heartbeat_seq"] == 0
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

    def test_takes_over_stale_legacy_v1_lease(self, tmp_path: Path) -> None:
        """Stale legacy v1 lease (expired heartbeat, no lease_schema) is taken over."""
        state_dir = tmp_path / STATE_DIR
        state_dir.mkdir(parents=True)
        lease_path = state_dir / ORCHESTRATOR_LEASE_FILE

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
            "owner_host": platform.node(),
            "owner_pid": 2147483647,  # unlikely to be alive
            "started_at": _now_iso(),
            "last_heartbeat_at": _now_iso(),
        }
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        path = acquire_lease(tmp_path)
        new_data = read_yaml_file(path)
        assert new_data["owner_pid"] == os.getpid()

    def test_never_evicts_live_paused_same_host_orchestrator_by_age(self, tmp_path: Path) -> None:
        """Scoped same-host liveness runs before age so a paused local process is never evicted."""
        state_dir = tmp_path / STATE_DIR
        state_dir.mkdir(parents=True)
        lease_path = state_dir / ORCHESTRATOR_LEASE_FILE

        stale_time = "2020-01-01T00:00:00"
        data = {
            "lease_schema": 2,
            "owner_type": "local",
            "owner_host": platform.node(),
            "owner_boot_id": local_boot_id(),
            "owner_pidns": local_pidns(),
            "owner_pid": os.getpid(),
            "owner_create_time": psutil.Process(os.getpid()).create_time(),
            "owner_token": "live-paused-owner",
            "started_at": stale_time,
            "last_heartbeat_at": stale_time,
            "heartbeat_seq": 1,
        }
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")
        old_mtime = time.time() - (STALE_THRESHOLD_S + 3600)
        os.utime(lease_path, (old_mtime, old_mtime))

        with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
            acquire_lease(tmp_path)
        assert is_orchestrator_alive(tmp_path) is True

    def test_remote_v2_lease_uses_server_mtime_immune_to_wall_clock_skew(
        self, tmp_path: Path
    ) -> None:
        """Remote v2 leases compare lock_path vs lease_path server mtimes, ignoring clock skew."""
        state_dir = tmp_path / STATE_DIR
        state_dir.mkdir(parents=True)
        lease_path = state_dir / ORCHESTRATOR_LEASE_FILE

        # Remote host clock appears years behind, but file was just written on server.
        skewed_data = {
            "lease_schema": 2,
            "owner_type": "cloud",
            "owner_host": "remote-worker-skewed",
            "owner_boot_id": "remote-boot-1",
            "owner_pidns": None,
            "owner_pid": 4242,
            "owner_create_time": 1000.0,
            "owner_token": "remote-tok",
            "started_at": "2020-01-01T00:00:00",
            "last_heartbeat_at": "2020-01-01T00:00:00",
            "heartbeat_seq": 5,
        }
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(skewed_data), encoding="utf-8")

        with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
            acquire_lease(tmp_path)

        # Conversely, remote clock set in the future with an expired server mtime IS taken over.
        future_data = dict(skewed_data, last_heartbeat_at="2099-01-01T00:00:00")
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(future_data), encoding="utf-8")
        expired_mtime = time.time() - (STALE_THRESHOLD_S + 30)
        os.utime(lease_path, (expired_mtime, expired_mtime))

        path = acquire_lease(tmp_path)
        assert read_yaml_file(path)["owner_pid"] == os.getpid()

    def test_lease_write_lock_uses_hardened_mkdir_lock_directory(self, tmp_path: Path) -> None:
        lock_path = _lease_lock_path(tmp_path)

        with _LeaseWriteLock(tmp_path):
            assert lock_path.is_dir()
            assert (lock_path / OWNER_DIR_NAME / OWNER_RECORD_NAME).is_file()
            assert not lock_path.with_name(f"{lock_path.name}.owner.yaml").exists()

        assert not lock_path.exists()

    def test_lease_write_lock_does_not_release_foreign_owner(self, tmp_path: Path) -> None:
        lock_path = _lease_lock_path(tmp_path)

        with _LeaseWriteLock(tmp_path):
            _write_owner_dir(
                lock_path,
                {
                    "version": 1,
                    "host": platform.node(),
                    "boot_id": local_boot_id(),
                    "pidns": local_pidns(),
                    "pid": os.getpid(),
                    "token": "foreign-owner",
                },
            )

        assert lock_path.is_dir()
        assert release_mkdir_lock(lock_path) is True

    def test_lease_write_lock_reclaims_dead_same_host_owner(self, tmp_path: Path) -> None:
        lock_path = _lease_lock_path(tmp_path)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.mkdir()
        _write_owner_dir(
            lock_path,
            {
                "version": 1,
                "host": platform.node(),
                "boot_id": local_boot_id(),
                "pidns": local_pidns(),
                "pid": 2147483647,
                "token": "dead-owner",
            },
        )

        with _LeaseWriteLock(tmp_path):
            assert lock_path.is_dir()

        assert not lock_path.exists()

    def test_lease_write_lock_does_not_reclaim_live_same_host_owner_by_age(
        self, tmp_path: Path
    ) -> None:
        lock_path = _lease_lock_path(tmp_path)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.mkdir()
        _write_owner_dir(
            lock_path,
            {
                "version": 1,
                "host": platform.node(),
                "boot_id": local_boot_id(),
                "pidns": local_pidns(),
                "pid": os.getpid(),
                "create_time": psutil.Process(os.getpid()).create_time(),
                "token": "live-owner",
            },
        )
        old = time.time() - 3600
        os.utime(lock_path, (old, old))

        with (
            patch("metaproc.io.orchestrator_lease.LEASE_LOCK_TIMEOUT_S", 0.0),
            patch("metaproc.io.orchestrator_lease.LEASE_LOCK_RETRY_S", 0.0),
            pytest.raises(CLIError, match="Timed out waiting for lease lock"),
        ):
            with _LeaseWriteLock(tmp_path):
                pass

        assert lock_path.is_dir()
        assert release_mkdir_lock(lock_path) is True


class TestUpdateHeartbeat:
    def test_updates_timestamp_and_sequence(self, tmp_path: Path) -> None:
        acquire_lease(tmp_path)

        assert update_heartbeat(tmp_path) is True
        second = read_yaml_file(tmp_path / STATE_DIR / ORCHESTRATOR_LEASE_FILE)
        assert "last_heartbeat_at" in second
        assert second["heartbeat_seq"] == 1

    def test_returns_false_without_lease(self, tmp_path: Path) -> None:
        """Returns False if lease does not exist."""
        assert update_heartbeat(tmp_path) is False

    def test_does_not_update_foreign_lease(self, tmp_path: Path) -> None:
        """Heartbeat returns False and does not overwrite leases owned by another token."""
        path = acquire_lease(tmp_path)
        data = read_yaml_file(path)
        data["owner_token"] = "foreign-owner"
        with atomic_output_file(path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        before = data["last_heartbeat_at"]
        assert update_heartbeat(tmp_path) is False
        after = read_yaml_file(path)["last_heartbeat_at"]
        assert after == before

    def test_path_normalization_matches_resolved_run_dir(self, tmp_path: Path) -> None:
        """Relative or symlinked run_dir aliases resolve to the same owned lease key."""
        real_dir = tmp_path / "real-run"
        real_dir.mkdir()
        alias_dir = tmp_path / "alias-run"
        alias_dir.symlink_to(real_dir, target_is_directory=True)

        acquire_lease(alias_dir)
        assert update_heartbeat(real_dir) is True
        release_lease(real_dir)
        assert not (real_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE).exists()


class TestReleaseLease:
    def test_removes_lease_file(self, tmp_path: Path) -> None:
        path = acquire_lease(tmp_path)
        assert path.exists()
        release_lease(tmp_path)
        assert not path.exists()

    def test_noop_without_lease(self, tmp_path: Path) -> None:
        """No error if lease doesn't exist."""
        release_lease(tmp_path)

    def test_preserves_foreign_lease(self, tmp_path: Path) -> None:
        """Release must not remove a lease taken over by another owner."""
        path = acquire_lease(tmp_path)
        data = read_yaml_file(path)
        data["owner_token"] = "foreign-owner"
        with atomic_output_file(path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        release_lease(tmp_path)
        assert path.exists()

    def test_fork_reset_clears_inherited_ownership(self, tmp_path: Path) -> None:
        """A forked child must not update or release the parent's lease."""
        path = acquire_lease(tmp_path)
        _reset_after_fork()

        assert update_heartbeat(tmp_path) is False
        release_lease(tmp_path)
        assert path.exists()
        assert clear_orchestrator_lease(tmp_path) is True


class TestParsersAndLiveness:
    def test_parse_pid_rejects_booleans_and_non_positive(self) -> None:
        assert _parse_pid(True) is None
        assert _parse_pid(False) is None
        assert _parse_pid(0) is None
        assert _parse_pid(-42) is None
        assert _parse_pid("123") == 123

    def test_parse_iso_preserves_non_utc_offsets(self) -> None:
        parsed = _parse_iso("2026-05-01T10:00:00+02:00")
        assert parsed == datetime(2026, 5, 1, 8, 0, 0, tzinfo=UTC)

    def test_permission_denied_pid_probe_counts_as_alive(self, tmp_path: Path) -> None:
        """AccessDenied means the PID exists, so status must fail closed as alive."""
        state_dir = tmp_path / STATE_DIR
        state_dir.mkdir(parents=True)
        lease_path = state_dir / ORCHESTRATOR_LEASE_FILE

        data = {
            "owner_type": "local",
            "owner_host": platform.node(),
            "owner_pid": 424242,
            "owner_token": "tok",
            "started_at": _now_iso(),
            "last_heartbeat_at": _now_iso(),
        }
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        with patch("metaproc.io.process_liveness.psutil.Process", side_effect=psutil.AccessDenied):
            assert is_orchestrator_alive(tmp_path) is True


class TestLeaseHeartbeat:
    def test_context_manager(self, tmp_path: Path) -> None:
        acquire_lease(tmp_path)
        with LeaseHeartbeat(tmp_path, interval=0.1) as heartbeat:
            assert heartbeat.is_running
        assert not heartbeat.is_running

    def test_heartbeat_updates(self, tmp_path: Path) -> None:
        acquire_lease(tmp_path)

        with LeaseHeartbeat(tmp_path, interval=0.05):
            time.sleep(0.15)

        second = read_yaml_file(tmp_path / STATE_DIR / ORCHESTRATOR_LEASE_FILE)
        assert second["heartbeat_seq"] >= 1

    def test_heartbeat_detects_stolen_lease_immediately(self, tmp_path: Path) -> None:
        path = acquire_lease(tmp_path)
        reasons: list[str] = []
        notified = threading.Event()

        def on_lost(reason: str) -> None:
            reasons.append(reason)
            notified.set()

        with LeaseHeartbeat(tmp_path, interval=0.03, on_lease_lost=on_lost) as hb:
            # Steal the lease by replacing owner_token on disk.
            data = read_yaml_file(path)
            data["owner_token"] = "replacement-orchestrator"
            with atomic_output_file(path) as tmp:
                Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

            assert notified.wait(timeout=2.0)
            assert hb.lost_event.is_set()
            assert hb.lost_reason is not None
            assert reasons == [hb.lost_reason]

    def test_heartbeat_declares_loss_after_bounded_refresh_failures(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        acquire_lease(tmp_path)
        notified = threading.Event()

        def always_fail(_run_dir: Path) -> bool:
            raise OSError("simulated NFS hang")

        monkeypatch.setattr("metaproc.io.orchestrator_lease.update_heartbeat", always_fail)
        with LeaseHeartbeat(
            tmp_path,
            interval=0.03,
            stale_threshold_s=0.12,
            on_lease_lost=lambda _r: notified.set(),
        ) as hb:
            assert notified.wait(timeout=2.0)
            assert hb.lost_event.is_set()
            assert hb.lost_reason is not None
            assert "simulated NFS hang" in hb.lost_reason

    def test_late_callback_registration_fires_if_already_lost(self, tmp_path: Path) -> None:
        path = acquire_lease(tmp_path)
        with LeaseHeartbeat(tmp_path, interval=0.03) as hb:
            path.unlink()
            assert hb.lost_event.wait(timeout=2.0)

            seen: list[str] = []
            hb.set_on_lease_lost(seen.append)
            assert len(seen) == 1
            assert isinstance(OrchestratorLeaseLostError(seen[0]), CLIError)

    def test_run_process_aborts_and_skips_finalization_on_lease_loss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Displaced run_process must cancel orchestration, skip finalization, and raise."""
        from typer.testing import CliRunner  # noqa: PLC0415 -- focused command test

        from metaproc.cli import app  # noqa: PLC0415 -- focused command test
        from metaproc.commands import run_process as rp  # noqa: PLC0415 -- focused command test

        proc_file = tmp_path / "lease_loss.process.md"
        proc_file.write_text(
            "---\nprocess:\n  name: lease-loss\n  steps:\n    - id: noop\n"
            "      mode: code\n      command: 'true'\n---\n",
            encoding="utf-8",
        )
        run_dir = tmp_path / "runs" / "r1"
        started = threading.Event()
        finalized: list[str] = []
        original_hb = LeaseHeartbeat

        def fast_hb(target: Path, **_kw: object) -> LeaseHeartbeat:
            return original_hb(target, interval=0.03, stale_threshold_s=0.12)

        async def blocking_orchestrate(**_kwargs: object) -> None:
            started.set()
            await asyncio.sleep(30)

        monkeypatch.setattr(rp, "LeaseHeartbeat", fast_hb)
        monkeypatch.setattr(rp, "_orchestrate", blocking_orchestrate)
        monkeypatch.setattr(
            rp, "finalize_run_resources", lambda *_a, **_kw: finalized.append("resources")
        )
        monkeypatch.setattr(
            rp, "finalize_operations_summary", lambda *_a, **_kw: finalized.append("ops")
        )

        # Steal the lease once orchestration begins.
        def thief() -> None:
            assert started.wait(timeout=5.0)
            lease_path = run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE
            data = read_yaml_file(lease_path)
            data["owner_token"] = "other-orchestrator-token"
            with atomic_output_file(lease_path) as tmp:
                Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        thief_thread = threading.Thread(target=thief, daemon=True)
        thief_thread.start()

        result = CliRunner().invoke(
            app,
            [
                "run-process",
                str(proc_file),
                "--var",
                f"RUNS_DIR={tmp_path / 'runs'}",
                "--var",
                "RUN_ID=r1",
            ],
        )

        thief_thread.join(timeout=5.0)
        assert isinstance(result.exception, OrchestratorLeaseLostError), result.output
        assert "Orchestrator lease lost" in str(result.exception)
        assert finalized == [], f"displaced orchestrator ran finalization: {finalized}"
        # Foreign lease must remain intact after displaced orchestrator exits.
        remaining = read_yaml_file(run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE)
        assert remaining["owner_token"] == "other-orchestrator-token"
