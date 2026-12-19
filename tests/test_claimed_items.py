"""Tests for claimed-item registry helpers used by cloud worker scaling."""

from __future__ import annotations

import json
import os
import platform
import time
from pathlib import Path

import pytest

from metaproc.io.claimed_items import (
    CLAIM_LOCK_DIR,
    ClaimLockTimeoutError,
    claim_item,
    clear_claimed_items,
    collect_claimed_items,
    read_claimed_items,
)
from metaproc.io.mkdir_lock import OWNER_FILE_NAME, mkdir_lock
from metaproc.io.process_liveness import (
    local_boot_id,
    local_machine_id,
    local_pidns,
    local_timens,
)
from metaproc.paths import step_state_dir


class TestClaimedItems:
    def test_worker_claim_roundtrip(self, tmp_path: Path) -> None:
        assert claim_item(tmp_path, "generate-record", worker_id="0", item="AAPL") is True

        record = read_claimed_items(tmp_path, "generate-record", worker_id="0")
        assert record is not None
        assert record.worker_id == "0"
        assert record.items == ["AAPL"]

    def test_other_worker_cannot_claim_existing_item(self, tmp_path: Path) -> None:
        assert claim_item(tmp_path, "generate-record", worker_id="0", item="AAPL") is True
        assert claim_item(tmp_path, "generate-record", worker_id="1", item="AAPL") is False
        assert claim_item(tmp_path, "generate-record", worker_id="1", item="MSFT") is True

        assert collect_claimed_items(tmp_path, "generate-record") == {"AAPL", "MSFT"}

    def test_same_worker_can_reuse_existing_claim(self, tmp_path: Path) -> None:
        assert claim_item(tmp_path, "generate-record", worker_id="0", item="AAPL") is True
        assert claim_item(tmp_path, "generate-record", worker_id="0", item="AAPL") is True

        record = read_claimed_items(tmp_path, "generate-record", worker_id="0")
        assert record is not None
        assert record.items == ["AAPL"]

    def test_clear_claimed_items_removes_worker_registry(self, tmp_path: Path) -> None:
        assert claim_item(tmp_path, "generate-record", worker_id="0", item="AAPL") is True

        clear_claimed_items(tmp_path, "generate-record", worker_id="0")

        assert read_claimed_items(tmp_path, "generate-record", worker_id="0") is None


class TestStepClaimLock:
    def _lock_path(self, run_dir: Path, step_id: str) -> Path:
        # Layout: <run>/.state/steps/<step_id>/.claim.lock/
        return step_state_dir(run_dir, step_id) / CLAIM_LOCK_DIR

    def test_claim_releases_lock_directory(self, tmp_path: Path) -> None:
        assert claim_item(tmp_path, "generate-record", worker_id="0", item="AAPL") is True
        assert not self._lock_path(tmp_path, "generate-record").exists()

    def test_dead_local_lock_is_reclaimed(self, tmp_path: Path) -> None:
        lock_path = self._lock_path(tmp_path, "generate-record")
        lock_path.mkdir(parents=True, exist_ok=True)
        (lock_path / OWNER_FILE_NAME).write_text(
            json.dumps(
                {
                    "version": 2,
                    "token": "dead-claim-holder",
                    "host": platform.node(),
                    "machine_id": local_machine_id(),
                    "boot_id": local_boot_id(),
                    "pidns": local_pidns(),
                    "timens": local_timens(),
                    "pid": 2147483647,
                    "create_time": 1.0,
                }
            ),
            encoding="utf-8",
        )

        assert claim_item(tmp_path, "generate-record", worker_id="0", item="AAPL") is True

    def test_held_lock_raises_timeout_even_when_backdated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("metaproc.io.claimed_items.CLAIM_LOCK_TIMEOUT_S", 0.05)
        monkeypatch.setattr("metaproc.io.claimed_items.CLAIM_LOCK_POLL_S", 0.01)
        lock_path = self._lock_path(tmp_path, "generate-record")

        with mkdir_lock(lock_path):
            old = time.time() - 3600
            os.utime(lock_path, (old, old))
            with pytest.raises(ClaimLockTimeoutError):
                claim_item(tmp_path, "generate-record", worker_id="0", item="AAPL")

    def test_clear_claimed_items_serializes_with_step_claim_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("metaproc.io.claimed_items.CLAIM_LOCK_TIMEOUT_S", 0.05)
        monkeypatch.setattr("metaproc.io.claimed_items.CLAIM_LOCK_POLL_S", 0.01)
        assert claim_item(tmp_path, "generate-record", worker_id="0", item="AAPL") is True

        lock_path = self._lock_path(tmp_path, "generate-record")
        with mkdir_lock(lock_path), pytest.raises(ClaimLockTimeoutError):
            clear_claimed_items(tmp_path, "generate-record", worker_id="0")

    def test_read_claimed_items_handles_concurrent_file_deletion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert claim_item(tmp_path, "generate-record", worker_id="0", item="AAPL") is True

        def missing(_path: Path) -> object:
            raise FileNotFoundError("deleted concurrently")

        monkeypatch.setattr("metaproc.io.claimed_items.read_yaml_file", missing)
        assert read_claimed_items(tmp_path, "generate-record", worker_id="0") is None
