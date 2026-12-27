"""Contract tests for the ``xflock`` directory mutex that Metaproc relies on.

``xflock``'s own test and conformance suites test the protocol internals. These
tests pin the public contract Metaproc depends on: one lock implementation with
no private ``xflock._*`` imports, the ``owner-<token>.json`` record and
persistent ``.<name>.locktmp/`` sidecar (including dotfile locks),
``make_parents``, holder-naming timeouts and ``holder_state``, dead-holder
reclaim, token-bound operator release, ``LockLostError`` and
``ForeignEntriesLeftoverError``, v0.7.0 cutover behavior, and shared
``machine_id`` / scope identity with :mod:`metaproc.io.process_liveness`.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import platform
import sys
from pathlib import Path

import pytest
import xflock as xflock_mod
from xflock import (
    ForeignEntriesLeftoverError,
    LockLostError,
    LockTimeoutError,
    XfLock,
    acquire_xflock,
    release_xflock,
    xflock,
)

from metaproc.adapters import gemini_cli
from metaproc.commands import resume_daemon
from metaproc.dispatch import credential_pool, slot_coordinator
from metaproc.io import claimed_items, orchestrator_lease, overrides, process_liveness
from tests.crashed_lock_holder import crash_lock_holder

REPO_ROOT = Path(__file__).resolve().parents[1]


def _owner_record(lock_path: Path, token: str) -> dict[str, object]:
    record_path = lock_path / f"owner-{token}.json"
    assert record_path.is_file()
    return json.loads(record_path.read_text(encoding="utf-8"))


def test_metaproc_uses_xflock_directly_without_private_imports() -> None:
    assert importlib.util.find_spec("metaproc.io.mkdir_lock") is None
    for module in (credential_pool, overrides, claimed_items, gemini_cli, orchestrator_lease):
        assert module.xflock is xflock_mod.xflock, module.__name__
    for module in (slot_coordinator, resume_daemon):
        assert module.acquire_xflock is xflock_mod.acquire_xflock, module.__name__
    assert claimed_items.ClaimLockTimeoutError is LockTimeoutError

    # Guard against importing private xflock._* modules or attributes anywhere in src/ or tests/.
    violations: list[str] = []
    for root_name in ("src", "tests"):
        for path in sorted((REPO_ROOT / root_name).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if "xflock" not in source:
                continue
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("xflock._"):
                            violations.append(f"{path.relative_to(REPO_ROOT)}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.startswith("xflock._"):
                        violations.append(f"{path.relative_to(REPO_ROOT)}: from {node.module}")
                    elif node.module == "xflock":
                        for alias in node.names:
                            if alias.name.startswith("_") and alias.name != "__version__":
                                violations.append(
                                    f"{path.relative_to(REPO_ROOT)}: from xflock import {alias.name}"
                                )
    assert not violations, "Private xflock imports found:\n" + "\n".join(violations)


def test_held_lock_names_holder_and_leaves_empty_locktmp_sidecar(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"
    sidecar = tmp_path / ".resource.lock.locktmp"

    with xflock(lock_path) as lease:
        assert isinstance(lease, XfLock)
        assert lock_path.is_dir()
        assert sidecar.is_dir()
        record = _owner_record(lock_path, lease.token)
        assert record["xflock"] == "f01"
        assert record["token"] == lease.token
        assert record["pid"] == os.getpid()

    assert not lock_path.exists()
    assert sidecar.is_dir()
    assert list(sidecar.iterdir()) == []
    assert [p.name for p in tmp_path.iterdir()] == [".resource.lock.locktmp"]


@pytest.mark.parametrize(
    "lock_name",
    [
        ".overrides.lock",
        ".claim.lock",
        ".credentials.lock",
        ".metaproc-settings.lock",
    ],
)
def test_dotfile_lock_names_and_sidecars_work(tmp_path: Path, lock_name: str) -> None:
    """XF-NAM-02: every dotfile lock name Metaproc uses works and uses `.<name>.locktmp`."""
    lock_path = tmp_path / lock_name
    sidecar = tmp_path / f".{lock_name}.locktmp"

    with xflock(lock_path) as lease:
        assert lock_path.is_dir()
        record = _owner_record(lock_path, lease.token)
        assert record["token"] == lease.token

    assert not lock_path.exists()
    assert sidecar.is_dir()
    assert list(sidecar.iterdir()) == []


def test_make_parents_defaults_false_and_creates_when_true(tmp_path: Path) -> None:
    nested = tmp_path / "missing" / "nested" / "resource.lock"
    with pytest.raises(FileNotFoundError):
        acquire_xflock(nested, timeout=0)
    assert not (tmp_path / "missing").exists()

    lease = acquire_xflock(nested, timeout=0, make_parents=True)
    try:
        assert nested.is_dir()
    finally:
        assert lease.release() is True


def test_blocking_try_lock_and_timeout_holder_states(tmp_path: Path) -> None:
    lock_path = tmp_path / "busy.lock"

    with xflock(lock_path) as holder:
        with pytest.raises(LockTimeoutError) as exc_info:
            acquire_xflock(lock_path, timeout=0.05, poll_interval=0.01)
        err = exc_info.value
        assert err.lock_path == lock_path
        assert err.holder_token == holder.token
        assert err.holder_state == "running"
        msg = str(err)
        assert f"pid={os.getpid()}" in msg
        assert f"host={platform.node()!r}" in msg
        assert f"token={holder.token}" in msg

    dead_token = crash_lock_holder(lock_path)
    with pytest.raises(LockTimeoutError) as dead_exc:
        acquire_xflock(lock_path, timeout=0.0, reclaim_dead=False)
    assert dead_exc.value.holder_token == dead_token
    assert dead_exc.value.holder_state == "dead"
    assert release_xflock(lock_path, token=dead_token) is True


def test_crashed_local_holder_is_reclaimed_automatically(tmp_path: Path) -> None:
    lock_path = tmp_path / "crashed.lock"
    dead_token = crash_lock_holder(lock_path)

    with xflock(lock_path, timeout=0.0) as lease:
        assert lease.token != dead_token
        assert _owner_record(lock_path, lease.token)["pid"] == os.getpid()

    assert not lock_path.exists()


def test_token_bound_operator_release_preserves_successor(tmp_path: Path) -> None:
    lock_path = tmp_path / "operator.lock"
    first = acquire_xflock(lock_path, timeout=0)
    wrong_token = "20261227T000000Z-000001-wrongtoken000000"

    assert release_xflock(lock_path, token=wrong_token) is False
    assert lock_path.is_dir()

    with pytest.raises(ValueError, match="invalid lock token"):
        release_xflock(lock_path, token="not-a-valid-token")

    assert release_xflock(lock_path, token=first.token) is True
    assert release_xflock(lock_path, token=first.token) is False
    assert not lock_path.exists()

    successor = acquire_xflock(lock_path, timeout=0)
    try:
        assert first.release() is False
        assert lock_path.is_dir()
    finally:
        assert successor.release() is True


def test_context_manager_reports_lock_lost_and_preserves_body_exception(tmp_path: Path) -> None:
    lock_path = tmp_path / "lost.lock"
    successors: list[XfLock] = []

    with pytest.raises(LockLostError) as exc_info:
        with xflock(lock_path) as lease:
            assert release_xflock(lock_path, token=lease.token) is True
            successors.append(acquire_xflock(lock_path, timeout=0))
    assert exc_info.value.lock_path == lock_path
    assert lock_path.is_dir()
    assert [s.release() for s in successors] == [True]

    # When the block body itself raises, the body exception propagates rather than LockLostError.
    with pytest.raises(RuntimeError, match="body boom"):
        with xflock(lock_path) as lease:
            assert release_xflock(lock_path, token=lease.token) is True
            raise RuntimeError("body boom")


def test_foreign_entries_leftover_retires_owner_and_blocks_contenders(tmp_path: Path) -> None:
    lock_path = tmp_path / "foreign.lock"
    owner_file: Path | None = None

    with pytest.raises(ForeignEntriesLeftoverError) as exc_info:
        with xflock(lock_path) as lease:
            (lock_path / ".DS_Store").write_text("finder metadata", encoding="utf-8")
            owner_file = lock_path / f"owner-{lease.token}.json"
            assert owner_file.is_file()

    assert exc_info.value.lock_path == lock_path
    assert exc_info.value.entries == (".DS_Store",)
    assert owner_file is not None and not owner_file.exists()
    assert (lock_path / ".DS_Store").read_text(encoding="utf-8") == "finder metadata"

    with pytest.raises(LockTimeoutError) as timeout_exc:
        acquire_xflock(lock_path, timeout=0.0)
    assert timeout_exc.value.holder_state == "invalid"
    assert timeout_exc.value.holder_token is None


def test_v070_empty_dir_cutover_and_dev_debris_fail_closed(tmp_path: Path) -> None:
    # v0.7.0 empty lock directory is atomically replaced on acquire.
    empty_lock = tmp_path / "v070.lock"
    empty_lock.mkdir()
    with xflock(empty_lock, timeout=0.0) as lease:
        assert _owner_record(empty_lock, lease.token)["token"] == lease.token
    assert not empty_lock.exists()

    # Unreleased dev-build debris fails closed as invalid.
    for debris_name in ("owner.json", "lock_info.json"):
        debris_lock = tmp_path / f"debris-{debris_name}.lock"
        debris_lock.mkdir()
        (debris_lock / debris_name).write_text('{"pid": 2147483647}', encoding="utf-8")
        with pytest.raises(LockTimeoutError, match="not a valid xflock lock") as exc_info:
            acquire_xflock(debris_lock, timeout=0.0)
        assert exc_info.value.holder_state == "invalid"
        assert (debris_lock / debris_name).is_file()


def test_xflock_and_process_liveness_share_machine_id_and_scope(tmp_path: Path) -> None:
    """xflock locks and Metaproc's process_liveness record matching host, machine_id, and scope."""
    lock_path = tmp_path / "scope.lock"
    ident = process_liveness.current_process_identity()

    with xflock(lock_path) as lease:
        record = _owner_record(lock_path, lease.token)

    assert record["pid"] == ident.pid
    assert record["host"] == ident.host
    assert record["machine_id"] == ident.machine_id
    assert record["pidns"] == ident.pidns
    assert record["timens"] == ident.timens
    if ident.boot_id is not None and isinstance(record["boot_id"], str):
        # xflock lowercases macOS kern.bootsessionuuid; process_liveness preserves kernel case.
        assert record["boot_id"] == ident.boot_id.lower()
    if sys.platform.startswith("linux") and ident.start_ticks is not None:
        assert record["start"] == ident.start_ticks
