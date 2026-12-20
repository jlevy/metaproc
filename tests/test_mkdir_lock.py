"""Contract tests for the strif directory lock that metaproc's call sites rely on.

strif's own suite tests the lock itself. These tests pin the behavior metaproc depends
on: one lock implementation, the record an operator reads (instance id included),
parent-directory handling, holder-naming timeouts and their ``holder_state``, dead-holder
reclaim, token-bound operator release, loss reporting, and what the non-rolling cutover
from earlier lock formats leaves behind.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest
import strif
from strif import (
    LOCK_FORMAT_VERSION,
    LOCK_INFO_FILE_NAME,
    LockLostError,
    LockTimeoutError,
    acquire_mkdir_lock,
    mkdir_lock,
    release_mkdir_lock,
)

from metaproc.adapters import gemini_cli
from metaproc.commands import resume_daemon
from metaproc.dispatch import credential_pool, slot_coordinator
from metaproc.io import claimed_items, orchestrator_lease, overrides, process_liveness
from tests.crashed_lock_holder import crash_lock_holder


def test_metaproc_uses_strifs_lock_and_has_none_of_its_own() -> None:
    assert importlib.util.find_spec("metaproc.io.mkdir_lock") is None
    assert LOCK_FORMAT_VERSION == "mkdir_lock/v1.0"
    for module in (credential_pool, overrides, claimed_items, gemini_cli, orchestrator_lease):
        assert module.mkdir_lock is strif.mkdir_lock, module.__name__
    for module in (slot_coordinator, resume_daemon):
        assert module.acquire_mkdir_lock is strif.acquire_mkdir_lock, module.__name__
    assert claimed_items.ClaimLockTimeoutError is LockTimeoutError


def test_held_lock_names_its_holder_and_release_leaves_parent_empty(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"

    with mkdir_lock(lock_path) as lease:
        record = json.loads((lock_path / LOCK_INFO_FILE_NAME).read_text(encoding="utf-8"))
        assert record["format"] == LOCK_FORMAT_VERSION
        assert record["token"] == lease.token
        assert record["owner"]["pid"] == os.getpid()

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("instance_id", [None, "pod-0/worker"])
def test_lock_owner_scope_matches_metaprocs_lease_and_slot_owner_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, instance_id: str | None
) -> None:
    """strif's lock and metaproc's lease and slot records carry the same scope fields.

    One deployment setting, strif's ``STRIF_LOCK_INSTANCE_ID``, reaches both: metaproc's
    lock call sites pass no instance id of their own. Equal fields do not prove equal
    verdicts: ``tests/test_liveness_parity.py`` feeds the same owner records to both rules
    and compares what they decide.
    """
    if instance_id is None:
        monkeypatch.delenv(strif.LOCK_INSTANCE_ID_ENV, raising=False)
    else:
        monkeypatch.setenv(strif.LOCK_INSTANCE_ID_ENV, instance_id)
    lock_path = tmp_path / "resource.lock"
    ident = process_liveness.current_process_identity()

    with mkdir_lock(lock_path):
        owner = json.loads((lock_path / LOCK_INFO_FILE_NAME).read_text(encoding="utf-8"))["owner"]

    assert owner["host"] == ident.host
    assert owner["machine_id"] == ident.machine_id
    assert owner["boot_id"] == ident.boot_id
    assert owner["pidns"] == ident.pidns
    assert owner["timens"] == ident.timens
    assert owner["start_ticks"] == ident.start_ticks
    assert owner["instance_id"] == ident.instance_id == instance_id


def test_missing_parent_fails_unless_make_parents(tmp_path: Path) -> None:
    lock_path = tmp_path / "state" / "resource.lock"

    with pytest.raises(FileNotFoundError):
        acquire_mkdir_lock(lock_path, timeout=0)
    assert not lock_path.parent.exists()

    with mkdir_lock(lock_path, make_parents=True):
        assert lock_path.is_dir()


def test_timeout_names_a_running_holder_without_a_release_call(tmp_path: Path) -> None:
    """A holder running here is busy, not stuck: the message names it but no release."""
    lock_path = tmp_path / "resource.lock"
    holder = acquire_mkdir_lock(lock_path)
    try:
        with pytest.raises(LockTimeoutError) as exc_info:
            acquire_mkdir_lock(lock_path, timeout=0)
        assert exc_info.value.lock_path == lock_path
        assert exc_info.value.holder_token == holder.token
        assert exc_info.value.holder_state == "running"
        assert f"pid={os.getpid()}" in str(exc_info.value)
        assert "release_mkdir_lock(" not in str(exc_info.value)
    finally:
        assert holder.release() is True
    assert holder.release() is False


def test_crashed_local_holder_is_reclaimed(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"
    crash_lock_holder(lock_path)

    with mkdir_lock(lock_path, timeout=5):
        assert lock_path.is_dir()

    assert not lock_path.exists()


def test_operator_releases_unprovable_holder_only_with_its_token(tmp_path: Path) -> None:
    """The recovery step for a holder that cannot be proven dead (another host, a VM)."""
    lock_path = tmp_path / "resource.lock"
    dead_token = crash_lock_holder(lock_path)
    other_token = crash_lock_holder(tmp_path / "other.lock")

    with pytest.raises(LockTimeoutError) as exc_info:
        acquire_mkdir_lock(lock_path, timeout=0, reclaim_dead=False)
    assert exc_info.value.holder_token == dead_token
    assert exc_info.value.holder_state == "dead"
    assert f"release_mkdir_lock({str(lock_path)!r}, token={dead_token!r})" in str(exc_info.value)

    assert release_mkdir_lock(lock_path, token=other_token) is False
    assert lock_path.is_dir()
    assert release_mkdir_lock(lock_path, token=dead_token) is True
    assert not lock_path.exists()
    assert release_mkdir_lock(lock_path, token=dead_token) is False


def test_lost_lock_raises_on_normal_exit_and_yields_to_body_error(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"

    with pytest.raises(LockLostError) as lost, mkdir_lock(lock_path) as lease:
        assert release_mkdir_lock(lock_path, token=lease.token) is True
    assert lost.value.token == lease.token

    with pytest.raises(ValueError, match="body failed"), mkdir_lock(lock_path) as lease:
        assert release_mkdir_lock(lock_path, token=lease.token) is True
        raise ValueError("body failed")

    assert list(tmp_path.iterdir()) == []


def test_cutover_replaces_empty_released_format_lock(tmp_path: Path) -> None:
    """A leftover v0.7.0 lock (an empty directory) is taken over by the next acquire.

    The same rename takes over a live v0.7.0 holder, which is why the upgrade is not
    rolling.
    """
    lock_path = tmp_path / "resource.lock"
    lock_path.mkdir()

    with mkdir_lock(lock_path, timeout=0):
        assert (lock_path / LOCK_INFO_FILE_NAME).is_file()

    assert list(tmp_path.iterdir()) == []


def test_cutover_fails_closed_on_earlier_development_format(tmp_path: Path) -> None:
    """A lock directory holding another format's record is never reclaimed by strif."""
    lock_path = tmp_path / "resource.lock"
    lock_path.mkdir()
    (lock_path / "owner.json").write_text(
        json.dumps({"version": 2, "token": "earlier-format", "pid": 2147483647}),
        encoding="utf-8",
    )

    with pytest.raises(LockTimeoutError, match="not a valid"):
        acquire_mkdir_lock(lock_path, timeout=0)
    assert (lock_path / "owner.json").is_file()
