"""Tests for orchestrator lease — cross-host safety for concurrent orchestrators."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import platform
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import psutil
import pytest
from strif import atomic_output_file, atomic_write_text
from xflock import (
    ForeignEntriesLeftoverError,
    LockLostError,
    XfLock,
    acquire_xflock,
    release_xflock,
)

from metaproc.errors import CLIError
from metaproc.io import orchestrator_lease as ol_mod
from metaproc.io import process_liveness as pl_rules
from metaproc.io import read_yaml_file, to_yaml_string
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
    clear_orchestrator_lease_in,
    is_orchestrator_alive,
    release_lease,
    update_heartbeat,
)
from metaproc.io.process_liveness import (
    local_boot_id,
    local_machine_id,
    local_pidns,
    local_timens,
)
from metaproc.paths import ORCHESTRATOR_LEASE_FILE, STATE_DIR
from tests.crashed_lock_holder import crash_lock_holder


def _held_token(lock_path: Path) -> str:
    """Return the token of the acquisition holding *lock_path*, as an operator reads it."""
    owner_files = list(lock_path.glob("owner-*.json"))
    assert len(owner_files) == 1, owner_files
    token = json.loads(owner_files[0].read_text(encoding="utf-8"))["token"]
    assert isinstance(token, str)
    return token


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
            "owner_machine_id": local_machine_id(),
            "owner_pidns": local_pidns(),
            "owner_timens": local_timens(),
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

    def test_lease_write_lock_uses_xflock_directory(self, tmp_path: Path) -> None:
        lock_path = _lease_lock_path(tmp_path)

        with _LeaseWriteLock(tmp_path, make_parents=True):
            assert lock_path.is_dir()
            assert len(list(lock_path.glob("owner-*.json"))) == 1
            assert not lock_path.with_name(f"{lock_path.name}.owner.yaml").exists()

        assert not lock_path.exists()

    def test_lease_write_lock_does_not_release_successor_and_reports_loss(
        self, tmp_path: Path
    ) -> None:
        lock_path = _lease_lock_path(tmp_path)

        successors: list[XfLock] = []
        with pytest.raises(LockLostError), _LeaseWriteLock(tmp_path, make_parents=True):
            # An operator releases this acquisition and another holder takes the lock.
            assert release_xflock(lock_path, token=_held_token(lock_path)) is True
            successors.append(acquire_xflock(lock_path, timeout=0))

        assert lock_path.is_dir()
        assert [successor.release() for successor in successors] == [True]

    def test_lease_write_lock_reclaims_dead_same_host_owner(self, tmp_path: Path) -> None:
        lock_path = _lease_lock_path(tmp_path)
        crash_lock_holder(lock_path)

        with _LeaseWriteLock(tmp_path):
            assert lock_path.is_dir()

        assert not lock_path.exists()

    def test_lease_write_lock_does_not_reclaim_live_same_host_owner_by_age(
        self, tmp_path: Path
    ) -> None:
        lock_path = _lease_lock_path(tmp_path)
        holder = acquire_xflock(lock_path, make_parents=True)
        old = time.time() - 3600
        os.utime(lock_path, (old, old))

        try:
            with (
                patch("metaproc.io.orchestrator_lease.LEASE_LOCK_TIMEOUT_S", 0.0),
                patch("metaproc.io.orchestrator_lease.LEASE_LOCK_RETRY_S", 0.0),
                pytest.raises(CLIError, match="Timed out waiting for lease lock") as exc_info,
            ):
                with _LeaseWriteLock(tmp_path):
                    pass

            assert "(holder_state=running)" in str(exc_info.value)
            assert lock_path.is_dir()
        finally:
            assert holder.release() is True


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

        # Steal the lease once orchestration begins (serialized under _LeaseWriteLock,
        # matching a real displacing orchestrator).
        def thief() -> None:
            assert started.wait(timeout=5.0)
            lease_path = run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE
            with _LeaseWriteLock(run_dir):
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

    def test_lease_write_lock_fail_closed_and_timeout_preserves_holder_metadata(
        self, tmp_path: Path
    ) -> None:
        lock_path = _lease_lock_path(tmp_path)
        holder = acquire_xflock(lock_path, make_parents=True)
        try:
            with (
                patch("metaproc.io.orchestrator_lease.LEASE_LOCK_TIMEOUT_S", 0.0),
                patch("metaproc.io.orchestrator_lease.LEASE_LOCK_RETRY_S", 0.0),
                pytest.raises(CLIError) as exc_info,
            ):
                with _LeaseWriteLock(tmp_path):
                    pass
            msg = str(exc_info.value)
            assert f"pid={os.getpid()}" in msg
            assert f"host={platform.node()!r}" in msg
            assert f"token={holder.token}" in msg
        finally:
            assert holder.release() is True

    def test_v2_lease_missing_boot_id_or_pidns_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Schema-v2 lease lacking boot_id or Linux pidns never evicts by local PID probe."""
        state_dir = tmp_path / STATE_DIR
        state_dir.mkdir(parents=True)
        lease_path = state_dir / ORCHESTRATOR_LEASE_FILE
        now = _now_iso()

        data = {
            "lease_schema": 2,
            "owner_type": "local",
            "owner_host": platform.node(),
            "owner_boot_id": None,
            "owner_pidns": None,
            "owner_pid": 2147483647,
            "owner_create_time": 1.0,
            "owner_token": "v2-missing-scope",
            "started_at": now,
            "last_heartbeat_at": now,
            "heartbeat_seq": 1,
        }
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
            acquire_lease(tmp_path)

        # Also verify missing owner_pidns on Linux fails closed even when owner_boot_id matches.
        data["owner_boot_id"] = local_boot_id()
        with atomic_output_file(lease_path) as tmp:
            Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")
        monkeypatch.setattr("metaproc.io.process_liveness.local_pidns", lambda: "pid:[4026531836]")
        with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
            acquire_lease(tmp_path)

    def test_transient_io_error_fails_acquire_and_retries_heartbeat(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Non-ENOENT read errors propagate instead of turning into silent lease overwrites."""
        lease_path = acquire_lease(tmp_path)
        original_token = read_yaml_file(lease_path)["owner_token"]

        def fail_estale(_p: Path) -> object:
            raise OSError(errno.ESTALE, "Stale file handle")

        monkeypatch.setattr("metaproc.io.orchestrator_lease.read_yaml_file", fail_estale)
        with pytest.raises(OSError, match="Stale file handle"):
            acquire_lease(tmp_path, force=False)
        monkeypatch.undo()
        assert read_yaml_file(lease_path)["owner_token"] == original_token

        # Malformed YAML raises CLIError without --force, and force=True recovers it.
        lease_path.write_text("::: [broken yaml\n", encoding="utf-8")
        with pytest.raises(CLIError, match="Malformed orchestrator lease"):
            acquire_lease(tmp_path, force=False)
        acquire_lease(tmp_path, force=True)

        # LeaseHeartbeat retries after a transient ESTALE and recovers without marking lost.
        real_read = read_yaml_file
        calls = 0
        recovered = threading.Event()

        def flaky_read(p: Path) -> object:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError(errno.ESTALE, "transient ESTALE")
            res = real_read(p)
            if calls >= 2:
                recovered.set()
            return res

        monkeypatch.setattr("metaproc.io.orchestrator_lease.read_yaml_file", flaky_read)
        with LeaseHeartbeat(tmp_path, interval=0.03, stale_threshold_s=60.0) as hb:
            assert recovered.wait(timeout=2.0)
            time.sleep(0.05)
            assert not hb.lost_event.is_set()
            assert calls >= 2

    def test_run_process_raises_lease_lost_when_lost_during_validation_or_finalization(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Lease loss during validation or terminal finalization never returns exit code 0."""
        from typer.testing import CliRunner  # noqa: PLC0415 -- focused command test

        from metaproc.cli import app  # noqa: PLC0415 -- focused command test
        from metaproc.commands import run_process as rp  # noqa: PLC0415 -- focused command test

        proc_file = tmp_path / "post_orch_loss.process.md"
        proc_file.write_text(
            "---\nprocess:\n  name: post-orch-loss\n  steps:\n    - id: noop\n"
            "      mode: code\n      command: 'true'\n---\n",
            encoding="utf-8",
        )

        def _steal_lease(run_dir: Path) -> None:
            lease_path = run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE
            with _LeaseWriteLock(run_dir):
                data = read_yaml_file(lease_path)
                data["owner_token"] = "thief-token"
                with atomic_output_file(lease_path) as tmp:
                    Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")

        original_hb = LeaseHeartbeat
        active_hb: list[LeaseHeartbeat] = []

        def fast_hb(target: Path, **_kw: object) -> LeaseHeartbeat:
            hb = original_hb(target, interval=0.02, stale_threshold_s=0.1)
            active_hb.append(hb)
            return hb

        async def fast_orchestrate(**_kwargs: object) -> None:
            return None

        # Case 1: lease stolen during validate_process_outputs_detailed.
        run_dir_1 = tmp_path / "runs" / "val-loss"
        finalized_1: list[str] = []

        def steal_during_validation(*_a: object, **_kw: object) -> None:
            _steal_lease(run_dir_1)
            assert active_hb[-1].lost_event.wait(timeout=5.0)

        monkeypatch.setattr(rp, "LeaseHeartbeat", fast_hb)
        monkeypatch.setattr(rp, "_orchestrate", fast_orchestrate)
        monkeypatch.setattr(rp, "validate_process_outputs_detailed", steal_during_validation)
        monkeypatch.setattr(
            rp, "finalize_run_resources", lambda *_a, **_kw: finalized_1.append("resources")
        )
        monkeypatch.setattr(
            rp, "finalize_operations_summary", lambda *_a, **_kw: finalized_1.append("ops")
        )
        res1 = CliRunner().invoke(
            app,
            [
                "run-process",
                str(proc_file),
                "--var",
                f"RUNS_DIR={tmp_path / 'runs'}",
                "--var",
                "RUN_ID=val-loss",
            ],
        )
        assert isinstance(res1.exception, OrchestratorLeaseLostError), res1.output
        assert "completed" not in res1.output
        assert finalized_1 == []

        # Case 2: lease stolen during finalize_run_resources -> skips ops summary & raises.
        run_dir_2 = tmp_path / "runs" / "fin-loss"
        ops_called: list[str] = []

        def steal_during_finalization(*_a: object, **_kw: object) -> None:
            _steal_lease(run_dir_2)
            assert active_hb[-1].lost_event.wait(timeout=5.0)

        monkeypatch.setattr(rp, "validate_process_outputs_detailed", lambda *_a, **_kw: None)
        monkeypatch.setattr(rp, "finalize_run_resources", steal_during_finalization)
        monkeypatch.setattr(
            rp, "finalize_operations_summary", lambda *_a, **_kw: ops_called.append("ops")
        )
        res2 = CliRunner().invoke(
            app,
            [
                "run-process",
                str(proc_file),
                "--var",
                f"RUNS_DIR={tmp_path / 'runs'}",
                "--var",
                "RUN_ID=fin-loss",
            ],
        )
        assert isinstance(res2.exception, OrchestratorLeaseLostError), res2.output
        assert "completed" not in res2.output
        assert ops_called == []

    def test_run_process_lease_loss_thread_safe_under_asyncio_debug(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Off-thread lease loss wakes cancellation_event and cancels orch_task safely in debug mode."""
        from typer.testing import CliRunner  # noqa: PLC0415 -- focused command test

        from metaproc.cli import app  # noqa: PLC0415 -- focused command test
        from metaproc.commands import run_process as rp  # noqa: PLC0415 -- focused command test

        proc_file = tmp_path / "debug_loss.process.md"
        proc_file.write_text(
            "---\nprocess:\n  name: debug-loss\n  steps:\n    - id: noop\n"
            "      mode: code\n      command: 'true'\n---\n",
            encoding="utf-8",
        )
        run_dir = tmp_path / "runs" / "dbg1"
        waiting = threading.Event()
        real_asyncio_run = asyncio.run
        original_hb = LeaseHeartbeat

        def debug_asyncio_run(coro: Any) -> Any:
            return real_asyncio_run(coro, debug=True)

        def fast_hb(target: Path, **_kw: object) -> LeaseHeartbeat:
            return original_hb(target, interval=0.02, stale_threshold_s=0.1)

        async def wait_on_cancellation(**kwargs: Any) -> None:
            ctx = kwargs["execution_context"]
            waiting.set()
            await ctx.cancellation_event.wait()
            await asyncio.sleep(10)

        monkeypatch.setattr("metaproc.commands.run_process.asyncio.run", debug_asyncio_run)
        monkeypatch.setattr(rp, "LeaseHeartbeat", fast_hb)
        monkeypatch.setattr(rp, "_orchestrate", wait_on_cancellation)
        monkeypatch.setattr(rp, "finalize_run_resources", lambda *_a, **_kw: None)
        monkeypatch.setattr(rp, "finalize_operations_summary", lambda *_a, **_kw: None)

        def thief() -> None:
            assert waiting.wait(timeout=5.0)
            lease_path = run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE
            with _LeaseWriteLock(run_dir):
                data = read_yaml_file(lease_path)
                data["owner_token"] = "debug-thief"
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
                "RUN_ID=dbg1",
            ],
        )
        thief_thread.join(timeout=5.0)
        assert isinstance(result.exception, OrchestratorLeaseLostError), result.output

    def test_heartbeat_start_failure_releases_lease_and_displaced_shutdown_skips_pool_status(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If heartbeat.start() raises, run_process releases the lease; displaced pool shutdown skips status write."""
        from typer.testing import CliRunner  # noqa: PLC0415 -- focused command test

        from metaproc.cli import app  # noqa: PLC0415 -- focused command test
        from metaproc.commands import run_process as rp  # noqa: PLC0415 -- focused command test
        from metaproc.runpool.backend import LocalBackend  # noqa: PLC0415 -- pool shutdown test
        from metaproc.runpool.pool import (  # noqa: PLC0415 -- pool shutdown test
            RunPool,
            RunPoolConfig,
        )

        proc_file = tmp_path / "hb_fail.process.md"
        proc_file.write_text(
            "---\nprocess:\n  name: hb-fail\n  steps:\n    - id: noop\n"
            "      mode: code\n      command: 'true'\n---\n",
            encoding="utf-8",
        )
        run_dir = tmp_path / "runs" / "hb1"

        class BrokenHeartbeat(LeaseHeartbeat):
            def start(self) -> None:
                raise RuntimeError("simulated thread exhaustion")

        monkeypatch.setattr(rp, "LeaseHeartbeat", BrokenHeartbeat)
        res = CliRunner().invoke(
            app,
            [
                "run-process",
                str(proc_file),
                "--var",
                f"RUNS_DIR={tmp_path / 'runs'}",
                "--var",
                "RUN_ID=hb1",
            ],
        )
        assert isinstance(res.exception, RuntimeError)
        assert not (run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE).exists()

        # Verify displaced RunPool.shutdown(write_status=False) preserves foreign
        # runpool-status.yaml and scale-state.yaml even while active tasks unwind.
        pool_dir = tmp_path / "pool-run"
        state_dir = pool_dir / STATE_DIR
        status_path = state_dir / "runpool-status.yaml"
        scale_path = state_dir / "scale-state.yaml"
        state_dir.mkdir(parents=True)

        async def _check_displaced_shutdown_with_active_task() -> None:
            cfg = RunPoolConfig(
                state_dir=state_dir,
                max_concurrency=2,
                host_admission_enabled=False,
            )
            pool = RunPool(cfg, backend=LocalBackend())
            entered = asyncio.Event()

            async def _active_code_work() -> None:
                async with pool.admit_code():
                    entered.set()
                    await asyncio.sleep(30)

            task = asyncio.create_task(_active_code_work())
            await entered.wait()
            status_path.write_text("pool_id: replacement-owner\n", encoding="utf-8")
            scale_path.write_text("updated_at: replacement-owner\n", encoding="utf-8")

            # Production order (run_process._cancel_on_loop, then aclose(lease_lost=True)):
            # mute status, cancel the orchestration task and let it unwind, then shut down.
            pool.suppress_status_writes()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await pool.shutdown(timeout_s=0.0, write_status=False)

        asyncio.run(_check_displaced_shutdown_with_active_task())
        assert status_path.read_text(encoding="utf-8") == "pool_id: replacement-owner\n"
        assert scale_path.read_text(encoding="utf-8") == "updated_at: replacement-owner\n"


# --- Clock steps, earlier boots, displaced writes, and the final release ---

# An earlier boot id in the form this platform's kernel writes it (upper case on macOS).
_EARLIER_BOOT = (
    "11111111-2222-4333-8444-555555555555".upper()
    if sys.platform == "darwin"
    else "11111111-2222-4333-8444-555555555555"
)


def _spawn_lease_owner(run_dir: Path) -> subprocess.Popen[str]:
    owner_src = textwrap.dedent(
        f"""
        import time
        from pathlib import Path
        from metaproc.io.orchestrator_lease import acquire_lease
        acquire_lease(Path({str(run_dir)!r}), command_summary="live owner")
        print("ready", flush=True)
        time.sleep(120)
        """
    )
    owner = subprocess.Popen([sys.executable, "-c", owner_src], stdout=subprocess.PIPE, text=True)
    assert owner.stdout is not None
    assert owner.stdout.readline().strip() == "ready"
    return owner


def _step_wall_clock(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    import psutil._pslinux as pslinux  # noqa: PLC0415 -- Linux-only psutil backend

    real_btime = pslinux.boot_time()
    monkeypatch.setattr(pslinux, "boot_time", lambda: real_btime + seconds)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="simulates Linux btime")
def test_live_orchestrator_keeps_its_lease_across_a_wall_clock_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    owner = _spawn_lease_owner(run_dir)
    try:
        lease = read_yaml_file(run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE)
        assert lease["owner_pid"] == owner.pid
        assert lease["owner_start_ticks"] is not None

        _step_wall_clock(monkeypatch, 2.0)

        assert is_orchestrator_alive(run_dir) is True
        with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
            acquire_lease(run_dir)
        assert read_yaml_file(run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE)["owner_pid"] == (
            owner.pid
        )
    finally:
        monkeypatch.undo()
        owner.kill()
        owner.wait()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="simulates Linux btime")
def test_kill_signals_a_live_orchestrator_after_a_wall_clock_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`metaproc kill` must not mistake a live owner for a recycled PID after a clock step."""
    from metaproc.commands.kill import (  # noqa: PLC0415 -- focused command test
        _kill_local_orchestrator,
    )

    run_dir = tmp_path / "run"
    owner = _spawn_lease_owner(run_dir)
    try:
        _step_wall_clock(monkeypatch, 2.0)
        result = _kill_local_orchestrator(run_dir, sig="SIGTERM", force=False)
        assert result is not None
        assert result["status"] == "terminated", result
        assert owner.wait(timeout=10) is not None
    finally:
        monkeypatch.undo()
        if owner.poll() is None:
            owner.kill()
        owner.wait()


def _skip_without_earlier_boot_rule() -> None:
    boot_id = local_boot_id()
    if boot_id is None or not pl_rules._is_exact_boot_id(boot_id):
        pytest.skip("needs an exact kernel boot id (Linux or macOS)")
    if not platform.node() or platform.node().lower() in pl_rules._GENERIC_HOST_NAMES:
        pytest.skip("an empty or generic host name never proves an earlier boot")
    if local_machine_id() is None:
        pytest.skip("an unknown machine id never proves an earlier boot")


def _age_lease(lease_path: Path, lease: dict[str, Any], *, seconds: float) -> None:
    """Rewrite *lease* with a heartbeat and file mtime *seconds* in the past."""
    old = datetime.fromtimestamp(time.time() - seconds, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S")
    lease["last_heartbeat_at"] = old
    lease_path.write_text(to_yaml_string(lease), encoding="utf-8")
    old_mtime = time.time() - seconds
    os.utime(lease_path, (old_mtime, old_mtime))


def test_lease_from_an_earlier_boot_of_this_machine_is_taken_over_once_its_heartbeat_expires(
    tmp_path: Path,
) -> None:
    _skip_without_earlier_boot_rule()
    run_dir = tmp_path / "run"
    owner = _spawn_lease_owner(run_dir)
    try:
        lease_path = run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE
        lease = read_yaml_file(lease_path)
        # Written before a reboot: the recorded PID happens to be live now, which must
        # not matter, because no process of an earlier boot survives it. Its heartbeat
        # stopped when the machine went down.
        lease["owner_boot_id"] = _EARLIER_BOOT
        _age_lease(lease_path, lease, seconds=STALE_THRESHOLD_S + 60)
        assert is_orchestrator_alive(run_dir) is False
        acquire_lease(run_dir)
        assert read_yaml_file(lease_path)["owner_pid"] == os.getpid()
    finally:
        release_lease(run_dir)
        owner.kill()
        owner.wait()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux PID namespaces")
def test_container_lease_from_an_earlier_boot_waits_for_its_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """xflock earlier-boot rule: a container's lease never proves an earlier boot.

    Its owner is unknown after a reboot, so the lease is taken over only once its
    heartbeat has expired, as for any owner the reader cannot probe.
    """
    from metaproc.io import process_liveness as pl  # noqa: PLC0415 -- simulate a container

    _skip_without_earlier_boot_rule()
    container_pidns = "pid:[4026532312]"
    run_dir = tmp_path / "run"
    owner = _spawn_lease_owner(run_dir)
    try:
        lease_path = run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE
        lease = read_yaml_file(lease_path)
        lease["owner_boot_id"] = _EARLIER_BOOT
        lease["owner_pidns"] = container_pidns
        lease_path.write_text(to_yaml_string(lease), encoding="utf-8")
        monkeypatch.setattr(pl, "local_pidns", lambda: container_pidns)
        assert (
            pl.owner_scope(
                host=lease["owner_host"],
                machine_id=lease["owner_machine_id"],
                boot_id=_EARLIER_BOOT,
                pidns=container_pidns,
                timens=lease["owner_timens"],
            )
            == "unknown"
        )
        assert is_orchestrator_alive(run_dir) is True
        with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
            acquire_lease(run_dir)
        _age_lease(lease_path, lease, seconds=STALE_THRESHOLD_S + 60)
        assert is_orchestrator_alive(run_dir) is False
        acquire_lease(run_dir)
        assert read_yaml_file(lease_path)["owner_pid"] == os.getpid()
    finally:
        release_lease(run_dir)
        monkeypatch.undo()
        owner.kill()
        owner.wait()


def test_fresh_heartbeat_is_not_overridden_by_a_different_boot_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review E1: a cloned machine (same host name and machine id) is not an earlier boot."""
    from metaproc.io import process_liveness as pl  # noqa: PLC0415 -- simulate another boot

    _skip_without_earlier_boot_rule()
    run_dir = tmp_path / "run"
    owner = _spawn_lease_owner(run_dir)
    try:
        lease_path = run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE
        # What a second machine cloned from the same image reads: the same host name and
        # machine id, and its own kernel boot id. The owner's heartbeat is fresh.
        monkeypatch.setattr(pl, "local_boot_id", lambda: _EARLIER_BOOT)
        assert is_orchestrator_alive(run_dir) is True
        with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
            acquire_lease(run_dir)
        assert read_yaml_file(lease_path)["owner_pid"] == owner.pid
    finally:
        monkeypatch.undo()
        owner.kill()
        owner.wait()


def test_kill_does_not_signal_a_process_the_record_cannot_describe(tmp_path: Path) -> None:
    """Review E5: a recorded start later than the live process's is not a verified owner."""
    from metaproc.commands.kill import (  # noqa: PLC0415 -- focused command test
        _kill_local_orchestrator,
    )

    run_dir = tmp_path / "run"
    owner = _spawn_lease_owner(run_dir)
    try:
        lease_path = run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE
        lease = read_yaml_file(lease_path)
        if lease.get("owner_start_ticks") is not None:
            lease["owner_start_ticks"] += 5_000_000
        lease["owner_create_time"] += 50_000.0
        lease_path.write_text(to_yaml_string(lease), encoding="utf-8")

        result = _kill_local_orchestrator(run_dir, sig="SIGTERM", force=False)
        assert result is not None
        assert result["status"] == "unverified_owner", result
        assert result["lease_cleared"] is False
        time.sleep(0.3)
        assert owner.poll() is None, result
        assert lease_path.exists()

        # `--force` is the operator's explicit override.
        forced = _kill_local_orchestrator(run_dir, sig="SIGTERM", force=True)
        assert forced is not None
        assert forced["signal_sent"] == "SIGKILL"
        assert owner.wait(timeout=10) is not None
    finally:
        if owner.poll() is None:
            owner.kill()
        owner.wait()


def test_stale_v1_lease_with_a_reused_pid_is_taken_over(tmp_path: Path) -> None:
    """Review E6: a v0.7.0 lease records no start, so a stale heartbeat wins as in v0.7.0."""
    lease_path = tmp_path / STATE_DIR / ORCHESTRATOR_LEASE_FILE
    lease_path.parent.mkdir(parents=True)
    day_ago = datetime.fromtimestamp(time.time() - 86_400, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S")
    lease_path.write_text(
        to_yaml_string(
            {  # the fields v0.7.0 writes
                "owner_type": "local",
                "owner_host": platform.node(),
                "owner_pid": os.getppid(),  # a live process that is not the old orchestrator
                "owner_token": "0123456789abcdef",
                "started_at": day_ago,
                "last_heartbeat_at": day_ago,
                "command_summary": "run-process",
            }
        ),
        encoding="utf-8",
    )
    assert is_orchestrator_alive(tmp_path) is False
    acquire_lease(tmp_path)
    assert read_yaml_file(lease_path)["owner_pid"] == os.getpid()
    release_lease(tmp_path)


def test_fresh_v1_lease_with_a_live_pid_still_blocks(tmp_path: Path) -> None:
    """The v0.7.0 order: a fresh heartbeat and a live same-host PID hold the lease."""
    lease_path = tmp_path / STATE_DIR / ORCHESTRATOR_LEASE_FILE
    lease_path.parent.mkdir(parents=True)
    now = _now_iso()
    lease_path.write_text(
        to_yaml_string(
            {
                "owner_type": "local",
                "owner_host": platform.node(),
                "owner_pid": os.getppid(),
                "owner_token": "0123456789abcdef",
                "started_at": now,
                "last_heartbeat_at": now,
                "command_summary": "run-process",
            }
        ),
        encoding="utf-8",
    )
    assert is_orchestrator_alive(tmp_path) is True
    with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
        acquire_lease(tmp_path)


_V070_LEASE = Path(__file__).parent / "fixtures" / "v0_7_0_records" / "orchestrator-lease.yaml"


def _write_v070_lease(run_dir: Path, *, owner_pid: int, heartbeat_age_s: float) -> Path:
    """Write the lease v0.7.0 wrote, for this host, *owner_pid*, and a heartbeat age."""
    lease = read_yaml_file(_V070_LEASE)
    assert "lease_schema" not in lease and "owner_boot_id" not in lease
    stamp = datetime.fromtimestamp(time.time() - heartbeat_age_s, tz=UTC).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )
    lease.update(
        owner_host=platform.node(), owner_pid=owner_pid, started_at=stamp, last_heartbeat_at=stamp
    )
    lease_path = run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE
    lease_path.parent.mkdir(parents=True, exist_ok=True)
    lease_path.write_text(to_yaml_string(lease), encoding="utf-8")
    return lease_path


def _exited_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


@pytest.mark.parametrize(
    ("owner", "heartbeat_age_s", "alive"),
    [
        ("live", 0.0, True),
        ("exited", 0.0, False),
        ("live", STALE_THRESHOLD_S + 60, False),
        ("exited", STALE_THRESHOLD_S + 60, False),
    ],
)
def test_v070_lease_fixture_is_judged_as_v070_judged_it(
    tmp_path: Path, owner: str, heartbeat_age_s: float, alive: bool
) -> None:
    """Review E9: a lease captured from v0.7.0: fresh and live holds, anything else is taken."""
    owner_pid = os.getppid() if owner == "live" else _exited_pid()
    lease_path = _write_v070_lease(tmp_path, owner_pid=owner_pid, heartbeat_age_s=heartbeat_age_s)
    assert is_orchestrator_alive(tmp_path) is alive
    if alive:
        with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
            acquire_lease(tmp_path)
    else:
        acquire_lease(tmp_path)
        assert read_yaml_file(lease_path)["owner_pid"] == os.getpid()
        release_lease(tmp_path)


@pytest.mark.parametrize("bad_pid", [True, False, 0, -7, "0", 3.5])
def test_v2_lease_with_malformed_owner_pid_is_not_judged_dead(
    tmp_path: Path, bad_pid: object
) -> None:
    acquire_lease(tmp_path)
    lease_path = tmp_path / STATE_DIR / ORCHESTRATOR_LEASE_FILE
    lease = read_yaml_file(lease_path)
    lease["owner_pid"] = bad_pid
    lease_path.write_text(to_yaml_string(lease), encoding="utf-8")
    try:
        # Unknown owner: the fresh heartbeat decides, so the lease is still live.
        assert is_orchestrator_alive(tmp_path) is True
        with pytest.raises(CLIError, match="Another orchestrator holds the lease"):
            acquire_lease(tmp_path)
    finally:
        lease_path.unlink()


def _write_code_step_process(tmp_path: Path, name: str, command: str) -> Path:
    proc_file = tmp_path / f"{name}.process.md"
    proc_file.write_text(
        f"---\nprocess:\n  name: {name}\n  steps:\n    - id: step\n"
        f"      mode: code\n      command: '{command}'\n---\n",
        encoding="utf-8",
    )
    return proc_file


def _invoke_run_process(proc_file: Path, runs_dir: Path, run_id: str) -> Any:
    from typer.testing import CliRunner  # noqa: PLC0415 -- focused command test

    from metaproc.cli import app  # noqa: PLC0415 -- focused command test

    return CliRunner().invoke(
        app,
        [
            "run-process",
            str(proc_file),
            "--var",
            f"RUNS_DIR={runs_dir}",
            "--var",
            f"RUN_ID={run_id}",
        ],
    )


def test_displaced_orchestrator_leaves_successor_run_status_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After it detects lease loss, a real run-process writes no more run-level status."""
    from metaproc.commands import run_process as rp  # noqa: PLC0415 -- focused command test

    monkeypatch.setattr(
        "metaproc.runpool.host_admission.default_host_admission_root",
        lambda: tmp_path / "host-slots",
    )
    proc_file = _write_code_step_process(tmp_path, "lease-loss", "sleep 30")
    run_dir = tmp_path / "runs" / "r1"
    run_status_files = [
        run_dir / STATE_DIR / name
        for name in ("process-status.yaml", "runpool-status.yaml", "scale-state.yaml")
    ]
    at_loss: dict[Path, bytes | None] = {}
    original_hb = LeaseHeartbeat
    real_mark_lease_lost = rp.RunExecutionContext.mark_lease_lost

    def fast_hb(target: Path, **_kw: object) -> LeaseHeartbeat:
        return original_hb(target, interval=0.05, stale_threshold_s=0.2)

    def snapshotting_mark_lease_lost(self: rp.RunExecutionContext) -> None:
        # The event loop acts on the heartbeat thread's loss report here, before it
        # cancels anything. Writes between the report and this point are the
        # unfenced detection window, not writes after detection.
        if not at_loss:
            for path in run_status_files:
                at_loss[path] = path.read_bytes() if path.exists() else None
        real_mark_lease_lost(self)

    monkeypatch.setattr(rp, "LeaseHeartbeat", fast_hb)
    monkeypatch.setattr(rp.RunExecutionContext, "mark_lease_lost", snapshotting_mark_lease_lost)
    stolen = threading.Event()

    def thief() -> None:
        lease_path = run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE
        process_status = run_dir / STATE_DIR / "process-status.yaml"
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and not stolen.is_set():
            time.sleep(0.05)
            with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
                if "running" not in process_status.read_text(encoding="utf-8"):
                    continue
                time.sleep(0.3)  # let start-up status writes settle
                # Take the lease the way a successor would, under the mutation lock, so
                # a concurrent heartbeat refresh cannot write the old token back.
                with _LeaseWriteLock(run_dir):
                    data = read_yaml_file(lease_path)
                    data["owner_token"] = "successor-token"
                    with atomic_output_file(lease_path) as tmp:
                        Path(tmp).write_text(to_yaml_string(data), encoding="utf-8")
                stolen.set()

    thief_thread = threading.Thread(target=thief, daemon=True)
    thief_thread.start()
    result = _invoke_run_process(proc_file, tmp_path / "runs", "r1")
    thief_thread.join(timeout=5.0)
    assert stolen.is_set()
    assert isinstance(result.exception, OrchestratorLeaseLostError), result.output
    assert at_loss, "lease loss was never detected"
    for path, before in at_loss.items():
        after = path.read_bytes() if path.exists() else None
        assert after == before, f"{path.name} was rewritten after lease loss was detected"


def test_release_error_does_not_fail_a_completed_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "metaproc.runpool.host_admission.default_host_admission_root",
        lambda: tmp_path / "host-slots",
    )
    proc_file = _write_code_step_process(tmp_path, "ok", "true")

    def release_with_transient_eio(run_dir: Path) -> None:
        def eio(path: object, *_a: object, **_kw: object) -> object:
            raise OSError(errno.EIO, "Input/output error", str(path))

        with monkeypatch.context() as patched:
            patched.setattr("metaproc.io.orchestrator_lease.read_yaml_file", eio)
            release_lease(run_dir)

    monkeypatch.setattr("metaproc.commands.run_process.release_lease", release_with_transient_eio)
    result = _invoke_run_process(proc_file, tmp_path / "runs", "r1")
    assert result.exit_code == 0, (result.exit_code, result.exception, result.output)
    status = read_yaml_file(tmp_path / "runs" / "r1" / STATE_DIR / "process-status.yaml")
    assert status["state"] == "completed"


def test_lease_write_lock_rewrites_alias_path_on_enter_and_exit_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A2: alias paths (like /proc/self/fd/<fd>/...) never leak on enter/exit errors."""
    run_dir = tmp_path / "run"
    state_dir = run_dir / STATE_DIR
    state_dir.mkdir(parents=True)
    alias_dir = tmp_path / "fd-alias"
    alias_dir.symlink_to(state_dir)
    alias_lock = alias_dir / "orchestrator-lease.lock"
    shown_lock = state_dir / "orchestrator-lease.lock"

    # 1) __exit__ LockLostError: release lock externally inside the with block.
    with pytest.raises(LockLostError) as lost_info:
        with _LeaseWriteLock(run_dir, lock_path=alias_lock):
            owner_files = list(state_dir.glob("orchestrator-lease.lock/owner-*.json"))
            assert len(owner_files) == 1
            tok = owner_files[0].name.removeprefix("owner-").removesuffix(".json")
            assert release_xflock(state_dir / "orchestrator-lease.lock", token=tok)
    assert lost_info.value.lock_path == shown_lock
    assert str(alias_dir) not in str(lost_info.value)
    assert str(shown_lock) in str(lost_info.value)
    for note in getattr(lost_info.value, "__notes__", ()):
        assert str(alias_dir) not in note

    # 2) __exit__ ForeignEntriesLeftoverError: plant foreign file inside lock dir.
    with pytest.raises(ForeignEntriesLeftoverError) as foreign_info:
        with _LeaseWriteLock(run_dir, lock_path=alias_lock):
            (state_dir / "orchestrator-lease.lock" / ".DS_Store").write_text("x", encoding="utf-8")
    assert foreign_info.value.lock_path == shown_lock
    assert foreign_info.value.filename == str(shown_lock)
    assert foreign_info.value.entries == (".DS_Store",)
    assert str(alias_dir) not in str(foreign_info.value)
    (state_dir / "orchestrator-lease.lock" / ".DS_Store").unlink()
    (state_dir / "orchestrator-lease.lock").rmdir()

    # 3) __enter__ non-timeout OSError (e.g. stray file at lock path -> NotADirectoryError / OSError).
    (state_dir / ".orchestrator-lease.lock.locktmp").rmdir()
    (state_dir / ".orchestrator-lease.lock.locktmp").write_text("not a dir", encoding="utf-8")
    with pytest.raises(OSError) as enter_info:
        with _LeaseWriteLock(run_dir, lock_path=alias_lock):
            pass
    assert str(alias_dir) not in str(enter_info.value)
    assert enter_info.value.filename is None or str(alias_dir) not in str(enter_info.value.filename)
    # Clean up for any synthetic OSError with notes check.
    (state_dir / ".orchestrator-lease.lock.locktmp").unlink()

    @contextlib.contextmanager
    def failing_exit_xflock(*_a: object, **_kw: object) -> Any:
        yield
        err = PermissionError(errno.EACCES, f"cannot retire {alias_lock}", str(alias_lock))
        err.add_note(f"release_xflock({str(alias_lock)!r}, token='tok')")
        raise err

    monkeypatch.setattr(ol_mod, "xflock", failing_exit_xflock)
    with pytest.raises(PermissionError) as perm_info:
        with _LeaseWriteLock(run_dir, lock_path=alias_lock):
            pass
    assert perm_info.value.filename == str(shown_lock)
    assert str(alias_dir) not in str(perm_info.value)
    notes = getattr(perm_info.value, "__notes__", ())
    assert notes and all(str(alias_dir) not in n and str(shown_lock) in n for n in notes)


def test_acquire_lease_does_not_cache_ownership_when_lock_exit_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A5: _remember_owned_lease runs only after _LeaseWriteLock.__exit__ succeeds."""
    run_dir = tmp_path / "run"

    def write_then_lose_lock(path: Path, content: str, **kwargs: object) -> None:
        atomic_write_text(path, content, **kwargs)  # pyright: ignore[reportArgumentType]
        lock_path = run_dir / STATE_DIR / "orchestrator-lease.lock"
        owner_files = list(lock_path.glob("owner-*.json"))
        assert len(owner_files) == 1
        tok = owner_files[0].name.removeprefix("owner-").removesuffix(".json")
        assert release_xflock(lock_path, token=tok) is True

    monkeypatch.setattr(ol_mod, "atomic_write_text", write_then_lose_lock)
    with pytest.raises(LockLostError):
        acquire_lease(run_dir)
    assert ol_mod._owned_lease_token(run_dir / STATE_DIR / ORCHESTRATOR_LEASE_FILE) == ""


@pytest.mark.parametrize("order", ["b_after_a_write", "b_before_a_write"])
def test_heartbeat_aborts_immediately_on_lock_lost_without_clobbering_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """B1: LockLostError during update_heartbeat immediately triggers lost_event."""
    run_dir = tmp_path / "run"
    lease_path = acquire_lease(run_dir)
    interleaved = False
    successor_token: list[str] = []

    def interleaved_write(path: Path, content: str, **kwargs: object) -> None:
        nonlocal interleaved
        if not interleaved and path == lease_path:
            interleaved = True
            lock_path = run_dir / STATE_DIR / "orchestrator-lease.lock"
            owner_files = list(lock_path.glob("owner-*.json"))
            assert len(owner_files) == 1
            tok = owner_files[0].name.removeprefix("owner-").removesuffix(".json")
            # External release drops A's lock mid-update.
            assert release_xflock(lock_path, token=tok) is True
            if order == "b_before_a_write":
                # B takes over under a fresh lock before A's write lands.
                atomic_write_text(
                    lease_path,
                    to_yaml_string({"lease_schema": 2, "owner_token": "successor-b"}),
                    make_parents=False,
                )
                successor_token.append("successor-b")
                atomic_write_text(path, content, **kwargs)  # pyright: ignore[reportArgumentType]
                return
            atomic_write_text(path, content, **kwargs)  # pyright: ignore[reportArgumentType]
            # B takes over right after A's write, before A exits the lock.
            atomic_write_text(
                lease_path,
                to_yaml_string({"lease_schema": 2, "owner_token": "successor-b"}),
                make_parents=False,
            )
            successor_token.append("successor-b")
            return
        atomic_write_text(path, content, **kwargs)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(ol_mod, "atomic_write_text", interleaved_write)
    lost_reasons: list[str] = []
    hb = LeaseHeartbeat(
        run_dir,
        interval=0.05,
        stale_threshold_s=60.0,
        on_lease_lost=lost_reasons.append,
    )
    hb.start()
    try:
        assert hb.lost_event.wait(timeout=2.0), "LockLostError must mark lease lost immediately"
        assert lost_reasons and "lease mutation lock lost" in lost_reasons[0]
        if order == "b_after_a_write":
            assert read_yaml_file(lease_path)["owner_token"] == "successor-b"
        # Wait briefly and verify heartbeat thread exited instead of retrying.
        deadline = time.monotonic() + 2.0
        while hb.is_running and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not hb.is_running
    finally:
        hb.stop()
        monkeypatch.undo()
        ol_mod._forget_owned_lease(lease_path)


def test_non_creating_lease_operations_never_resurrect_deleted_state_dir(tmp_path: Path) -> None:
    """B3: update_heartbeat, release_lease, clear_orchestrator_lease never recreate .state/."""
    run_dir = tmp_path / "run"
    acquire_lease(run_dir)
    shutil.rmtree(run_dir / STATE_DIR)
    assert not (run_dir / STATE_DIR).exists()

    assert update_heartbeat(run_dir) is False
    assert not (run_dir / STATE_DIR).exists()

    assert clear_orchestrator_lease(run_dir, owner_token="any") is False
    assert not (run_dir / STATE_DIR).exists()

    release_lease(run_dir)
    assert not (run_dir / STATE_DIR).exists()

    # clear_orchestrator_lease_in also refuses to recreate a moved/missing .state dir.
    moved = tmp_path / "moved-state"
    moved.mkdir()
    state_fd = os.open(moved, os.O_RDONLY)
    try:
        with pytest.raises(FileNotFoundError):
            clear_orchestrator_lease_in(
                run_dir, state_fd, run_dir / STATE_DIR, owner_token="some-token"
            )
        assert not (run_dir / STATE_DIR).exists()
    finally:
        os.close(state_fd)


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX uid ownership check")
def test_clear_orchestrator_lease_in_refuses_xflock_in_other_users_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C5: never acquire xflock inside a .state/ directory owned by another uid."""
    run_dir = tmp_path / "run"
    state_dir = run_dir / STATE_DIR
    state_dir.mkdir(parents=True)
    lease_path = state_dir / ORCHESTRATOR_LEASE_FILE
    lease_path.write_text(to_yaml_string({"owner_token": "tok-1"}), encoding="utf-8")

    real_fstat = os.fstat

    class _OtherUidStat:
        def __init__(self, st: os.stat_result) -> None:
            self._st = st
            self.st_uid = os.geteuid() + 1

        def __getattr__(self, name: str) -> object:
            return getattr(self._st, name)

    state_fd = os.open(state_dir, os.O_RDONLY)
    try:
        monkeypatch.setattr(
            "metaproc.io.orchestrator_lease.os.fstat",
            lambda fd: _OtherUidStat(real_fstat(fd)) if fd == state_fd else real_fstat(fd),
        )
        with pytest.raises(PermissionError, match="refusing to acquire lease lock"):
            clear_orchestrator_lease_in(run_dir, state_fd, state_dir, owner_token="tok-1")
        assert not (state_dir / ".orchestrator-lease.lock.locktmp").exists()
        assert lease_path.exists()
    finally:
        os.close(state_fd)
