"""Vehicle B safe-mode coverage for the slot coordinator.

Phase 5 of the Vehicle A pool redesign (epic the fix, bead
the credential-pool compatibility path).

V-B safe mode introduces a per-label xflock acquired in
``acquire_slot`` and released in ``teardown``. Two parallel V-B
attempts on the same label serialize through the lock so the
refresh-window race that produces snapshot-staleness is eliminated.
V-A leases bypass the lock entirely (no refresh writeback path).

Coverage:
- V-B lease acquires the lock dir; V-A lease doesn't.
- teardown releases the lock so the next V-B acquire on the same
  label proceeds.
- A second V-B acquire while the first lease is still held times out
  with a clear LockTimeoutError.
- Materialize-failure releases the lock so the label isn't stuck
  blocked on a half-bootstrapped lease.
- Different V-B labels do not block each other (lock is per-label).
"""

from __future__ import annotations

import logging
import os
import platform
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from xflock import LockTimeoutError, acquire_xflock, release_xflock

from metaproc.adapters.base import AuthFailureClassification
from metaproc.dispatch import slot_coordinator as slot_coordinator_module
from metaproc.dispatch.credential_pool import (
    ConcurrentModificationError,
    EntryState,
    PoolEntry,
    SelectionPolicy,
    SelectionStrategy,
    Vehicle,
    fingerprint_blob,
)
from metaproc.dispatch.slot_coordinator import (
    SlotCoordinator,
    vehicle_b_label_lock_path,
)
from tests.crashed_lock_holder import crash_lock_holder


@dataclass
class _InMemoryPool:
    entries: dict[tuple[str, str], PoolEntry] = field(default_factory=dict)
    counter: int = 0

    def get_entry(self, adapter: str, label: str) -> PoolEntry:
        key = (adapter, label)
        if key not in self.entries:
            msg = f"no pool entry for {adapter}/{label}"
            raise KeyError(msg)
        return self.entries[key]

    def list_entries(self, adapter: str | None = None) -> list[PoolEntry]:
        return [
            entry for (a, _label), entry in self.entries.items() if adapter is None or a == adapter
        ]

    def upsert_entry(self, adapter, label, *, blob, state, expected_etag=None):
        key = (adapter, label)
        existing = self.entries.get(key)
        if expected_etag is not None and existing is not None and existing.etag != expected_etag:
            raise ConcurrentModificationError(f"stale {expected_etag} != {existing.etag}")
        self.counter += 1
        new_blob = blob if blob is not None else (existing.blob if existing else "")
        new_state = (
            state
            if state is not None
            else (existing.state if existing else EntryState(status="active", fp=""))
        )
        new_etag = f"e-{self.counter}"
        self.entries[key] = PoolEntry(
            adapter=adapter, label=label, blob=new_blob, state=new_state, etag=new_etag
        )
        return new_etag

    def delete_entry(self, adapter, label):
        self.entries.pop((adapter, label), None)


class _Adapter:
    adapter_type = "claude-code-cli"
    short_name = "claude-cli"
    default_model = None
    slot_credential_filename = ".credentials.json"
    compatible_fallback_adapters: list[str] = []  # noqa: RUF012

    def build_command(self, *args: Any, **kwargs: Any) -> list[str]:
        return ["claude"]

    def prepare_env(self, env: dict[str, str], _cfg: dict[str, object]) -> dict[str, str]:
        return env

    def working_directory(self, _cfg: dict[str, object]) -> Path | None:
        return None

    def parse_result_event(self, _line: str) -> dict[str, object] | None:
        return None

    def check_auth(self) -> Any:
        return None

    def auth_info(self) -> str:
        return ""

    def validate_config(self, _cfg: dict[str, object]) -> list[Any]:
        return []

    def bootstrap(self, _home: Path) -> None:
        pass

    def credential_scope_env(
        self, slot_dir: Path, *, vehicle: object = None, blob: str = ""
    ) -> dict[str, str]:
        scope = {"CLAUDE_CONFIG_DIR": str(slot_dir)}
        if vehicle is Vehicle.OAUTH_TOKEN:
            scope["CLAUDE_CODE_OAUTH_TOKEN"] = blob
        return scope

    def credential_scrub_env(self, *, vehicle: object = None) -> dict[str, str]:
        del vehicle
        return {"ANTHROPIC_AUTH_TOKEN": ""}

    def materialize_credential(self, slot_dir: Path, blob: str, *, vehicle: object = None) -> None:
        slot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if vehicle is Vehicle.OAUTH_TOKEN:
            return
        (slot_dir / self.slot_credential_filename).write_text(blob)
        (slot_dir / self.slot_credential_filename).chmod(0o600)

    def capture_credential(self) -> str:
        return '{"claudeAiOauth":{}}'

    def classify_failure(self, *_a: Any, **_kw: Any) -> AuthFailureClassification:
        return AuthFailureClassification(status="unknown")

    def flush_refreshed_credential(self, _slot_dir: Path) -> str | None:
        return None

    def query_quota_usage(self, _slot_dir: Path) -> Any:
        return None

    def query_live_quota(self, _slot_dir: Path) -> Any:
        return None

    def debug_capture_args(self, _slot_dir: Path) -> list[str]:
        return []

    def diagnostic_filenames(self) -> tuple[str, ...]:
        return ()

    def setup_token_command(self) -> list[str] | None:
        return None


@pytest.fixture
def coord(tmp_path: Path) -> tuple[SlotCoordinator, _InMemoryPool, Path]:
    pool = _InMemoryPool()
    pool.upsert_entry(
        "claude-code-cli",
        "alt1",
        blob="vb-blob",
        state=EntryState(
            status="active",
            fp=fingerprint_blob("vb-blob"),
            vehicle=Vehicle.LOGIN_CREDENTIALS,
        ),
    )
    pool.upsert_entry(
        "claude-code-cli",
        "alt2",
        blob="vb-blob-2",
        state=EntryState(
            status="active",
            fp=fingerprint_blob("vb-blob-2"),
            vehicle=Vehicle.LOGIN_CREDENTIALS,
        ),
    )
    pool.upsert_entry(
        "claude-code-cli",
        "va",
        blob="va-bearer-token",
        state=EntryState(
            status="active",
            fp=fingerprint_blob("va-bearer-token"),
            vehicle=Vehicle.OAUTH_TOKEN,
        ),
    )
    coord = SlotCoordinator(pool, adapter_registry={"claude-code-cli": _Adapter()})
    return coord, pool, tmp_path


class TestVehicleBLockAcquired:
    def test_vehicle_b_lease_creates_lock_dir(
        self, coord: tuple[SlotCoordinator, _InMemoryPool, Path]
    ) -> None:
        # On a V-B acquire, the per-label lock dir must exist on disk
        # (xflock represents "held" by directory presence with owner-<token>.json).
        c, _pool, runs_dir = coord
        lease = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i",
            attempt=0,
            strategy=__import__(
                "metaproc.dispatch.credential_pool", fromlist=["SelectionStrategy"]
            ).SelectionStrategy(
                __import__(
                    "metaproc.dispatch.credential_pool", fromlist=["SelectionPolicy"]
                ).SelectionPolicy.PRIORITY_ORDER,
                ("alt1",),
            ),
        )
        assert lease is not None
        assert lease.label_lock_path is not None
        assert lease.label_lock_path == vehicle_b_label_lock_path("claude-code-cli", "alt1")
        assert lease.label_lock_path.is_dir()
        c.teardown(lease, failure=None)

    def test_vehicle_a_lease_skips_lock(
        self, coord: tuple[SlotCoordinator, _InMemoryPool, Path]
    ) -> None:
        # V-A leases have no refresh writeback to protect; no lock.
        c, _pool, runs_dir = coord

        lease = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i",
            attempt=0,
            strategy=SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("va",)),
        )
        assert lease is not None
        assert lease.label_lock_path is None
        # Lock dir must not have been created speculatively.
        assert not vehicle_b_label_lock_path("claude-code-cli", "va").exists()
        c.teardown(lease, failure=None)


class TestVehicleBLockReleased:
    def test_teardown_releases_lock(
        self, coord: tuple[SlotCoordinator, _InMemoryPool, Path]
    ) -> None:

        c, _pool, runs_dir = coord
        strategy = SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt1",))
        lease = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i",
            attempt=0,
            strategy=strategy,
        )
        assert lease is not None
        assert lease.label_lock_path is not None
        assert lease.label_lock_path.is_dir()
        c.teardown(lease, failure=None)
        # Lock dir gone — the next V-B acquire on this label proceeds.
        assert not lease.label_lock_path.exists()

    def test_second_acquire_after_teardown_succeeds(
        self, coord: tuple[SlotCoordinator, _InMemoryPool, Path]
    ) -> None:

        c, _pool, runs_dir = coord
        strategy = SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt1",))
        l1 = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i1",
            attempt=0,
            strategy=strategy,
        )
        assert l1 is not None
        c.teardown(l1, failure=None)
        l2 = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i2",
            attempt=0,
            strategy=strategy,
        )
        assert l2 is not None
        c.teardown(l2, failure=None)


class TestVehicleBLockBlocksParallel:
    def test_held_lock_blocks_second_acquire(
        self, coord: tuple[SlotCoordinator, _InMemoryPool, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Two items on the same V-B label, first lease still in flight:
        # second acquire times out with a LockTimeoutError.
        monkeypatch.setenv("METAPROC_AUTH_POOL_LOCK_TIMEOUT_S", "0")

        c, _pool, runs_dir = coord
        strategy = SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt1",))
        l1 = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i1",
            attempt=0,
            strategy=strategy,
        )
        assert l1 is not None
        try:
            with pytest.raises(LockTimeoutError, match="V-B safe-mode"):
                c.acquire_slot(
                    "claude-code-cli",
                    runs_dir=runs_dir,
                    run_id="r",
                    step="s",
                    item="i2",
                    attempt=0,
                    strategy=strategy,
                )
        finally:
            c.teardown(l1, failure=None)


class TestVehicleBLockPerLabel:
    def test_different_labels_do_not_block(
        self, coord: tuple[SlotCoordinator, _InMemoryPool, Path]
    ) -> None:

        c, _pool, runs_dir = coord
        l1 = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i1",
            attempt=0,
            strategy=SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt1",)),
        )
        l2 = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i2",
            attempt=0,
            strategy=SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt2",)),
        )
        assert l1 is not None
        assert l2 is not None
        assert l1.label == "alt1"
        assert l2.label == "alt2"
        c.teardown(l1, failure=None)
        c.teardown(l2, failure=None)


class TestVehicleBLockReleasedOnMaterializeFailure:
    def test_materialize_raises_releases_lock(
        self, coord: tuple[SlotCoordinator, _InMemoryPool, Path]
    ) -> None:

        c, _pool, runs_dir = coord

        class _ExplodingAdapter(_Adapter):
            def materialize_credential(self, *_args: Any, **_kw: Any) -> None:
                raise RuntimeError("simulated bootstrap explosion")

        c._registry = {"claude-code-cli": _ExplodingAdapter()}  # type: ignore[attr-defined]

        with pytest.raises(RuntimeError, match="simulated bootstrap"):
            c.acquire_slot(
                "claude-code-cli",
                runs_dir=runs_dir,
                run_id="r",
                step="s",
                item="i1",
                attempt=0,
                strategy=SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt1",)),
            )
        # Lock dir must be gone — next acquire isn't blocked.
        assert not vehicle_b_label_lock_path("claude-code-cli", "alt1").exists()


class TestVehicleBLockHardening:
    @pytest.mark.parametrize("reserved_label", ["con", "aux", "nul", "com1", "lpt9"])
    def test_windows_reserved_labels_acquire_valid_xflock_paths(self, reserved_label: str) -> None:
        """XF-NAM-02: operator labels matching Windows device names still get valid lock names."""
        lock_path = vehicle_b_label_lock_path("claude-code-cli", reserved_label)
        lease = acquire_xflock(lock_path, timeout=0.0, make_parents=True)
        try:
            assert lock_path.is_dir()
        finally:
            assert lease.release() is True

    def test_timeout_on_a_lock_without_a_valid_record_does_not_say_wait(
        self,
        coord: tuple[SlotCoordinator, _InMemoryPool, Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Review A6: waiting never frees a lock that xflock will not reclaim."""
        monkeypatch.setenv("METAPROC_AUTH_POOL_LOCK_TIMEOUT_S", "0")
        c, _pool, runs_dir = coord
        lock_path = vehicle_b_label_lock_path("claude-code-cli", "alt1")
        # Debris of an unreleased development build: another format's record.
        lock_path.mkdir(parents=True)
        (lock_path / "owner.json").write_text(
            '{"version": 2, "token": "earlier-format", "pid": 2147483647}', encoding="utf-8"
        )
        strategy = SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt1",))
        with pytest.raises(LockTimeoutError) as exc_info:
            c.acquire_slot(
                "claude-code-cli",
                runs_dir=runs_dir,
                run_id="r",
                step="s",
                item="i1",
                attempt=0,
                strategy=strategy,
            )
        assert exc_info.value.holder_token is None
        assert exc_info.value.holder_state == "invalid"
        msg = str(exc_info.value)
        assert msg.startswith("V-B safe-mode: ")
        assert "not a valid" in msg
        assert "wait" not in msg
        assert "fan-out-saturated" not in msg

    @pytest.mark.parametrize(
        ("holder_state", "holder_token", "hint"),
        [
            ("running", "tok-running", "busy"),
            ("contended", None, "busy"),
            ("unknown", "tok-unknown", "conditional"),
            ("dead", "tok-dead", None),
            ("invalid", None, None),
        ],
    )
    def test_fan_out_hint_follows_xflocks_holder_state(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        holder_state: str,
        holder_token: str | None,
        hint: str | None,
    ) -> None:
        """A busy lock gets the hint; an unknown holder gets it conditionally (Review C1)."""
        lock_path = tmp_path / "label.lock"
        xflock_message = f"could not acquire lock {lock_path} within 0s (xflock's diagnosis)"

        def time_out(*_args: object, **_kwargs: object) -> None:
            raise LockTimeoutError(
                xflock_message,
                lock_path=lock_path,
                holder_token=holder_token,
                holder_state=holder_state,  # pyright: ignore[reportArgumentType]
            )

        monkeypatch.setattr(slot_coordinator_module, "acquire_xflock", time_out)
        with pytest.raises(LockTimeoutError) as exc_info:
            slot_coordinator_module._acquire_vehicle_b_label_lock(lock_path)  # pyright: ignore[reportPrivateUsage]
        err = exc_info.value
        assert (err.lock_path, err.holder_token, err.holder_state) == (
            lock_path,
            holder_token,
            holder_state,
        )
        assert str(err).startswith(f"V-B safe-mode: {xflock_message}")
        assert ("fan-out-saturated: wait" in str(err)) is (hint is not None)
        assert ("The lock is busy" in str(err)) is (hint == "busy")
        assert ("If the holder named above is a live dispatch" in str(err)) is (
            hint == "conditional"
        )

    def test_teardown_logs_foreign_entries_leftover_without_raising(
        self,
        coord: tuple[SlotCoordinator, _InMemoryPool, Path],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        c, _pool, runs_dir = coord
        strategy = SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt1",))
        lease = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i1",
            attempt=0,
            strategy=strategy,
        )
        assert lease is not None and lease.label_lock_path is not None
        (lease.label_lock_path / ".DS_Store").write_text("finder", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="metaproc.dispatch.slot_coordinator"):
            c.teardown(lease, failure=None)
        assert any(
            "released per-label lock" in r.getMessage() and ".DS_Store" in r.getMessage()
            for r in caplog.records
        )
        assert not list(lease.label_lock_path.glob("owner-*.json"))

    def test_displaced_lease_teardown_cannot_release_successor_lock(
        self,
        coord: tuple[SlotCoordinator, _InMemoryPool, Path],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        c, _pool, runs_dir = coord
        strategy = SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt1",))
        lease1 = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i1",
            attempt=0,
            strategy=strategy,
        )
        assert lease1 is not None
        assert lease1.label_lock_path is not None
        assert lease1.label_lock_lease is not None

        # An operator releases the lock by token and another holder takes it.
        token = lease1.label_lock_lease.token
        assert release_xflock(lease1.label_lock_path, token=token) is True
        successor = acquire_xflock(lease1.label_lock_path, timeout=0.1)
        try:
            with caplog.at_level(logging.WARNING, logger="metaproc.dispatch.slot_coordinator"):
                c.teardown(lease1, failure=None)
            assert lease1.label_lock_path.is_dir(), "teardown deleted successor's V-B lock"
            assert any("no longer held at release" in r.getMessage() for r in caplog.records)
        finally:
            assert successor.release() is True

    def test_live_holder_not_evicted_after_600s_while_dead_local_holder_reclaimed(
        self,
        coord: tuple[SlotCoordinator, _InMemoryPool, Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("METAPROC_AUTH_POOL_LOCK_TIMEOUT_S", "0")
        c, _pool, runs_dir = coord
        strategy = SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt1",))

        lease1 = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i1",
            attempt=0,
            strategy=strategy,
        )
        assert lease1 is not None and lease1.label_lock_path is not None
        try:
            # Backdate lock dir by 30 minutes (> old 600s stale_after): live holder must stay locked.
            old = time.time() - 1800
            os.utime(lease1.label_lock_path, (old, old))
            with pytest.raises(LockTimeoutError, match="V-B safe-mode"):
                c.acquire_slot(
                    "claude-code-cli",
                    runs_dir=runs_dir,
                    run_id="r",
                    step="s",
                    item="i2",
                    attempt=0,
                    strategy=strategy,
                )
        finally:
            c.teardown(lease1, failure=None)

        # Dead same-host owner IS reclaimed immediately under fail-closed reclaim_dead=True.
        lock_path = vehicle_b_label_lock_path("claude-code-cli", "alt1")
        crash_lock_holder(lock_path)
        lease2 = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i3",
            attempt=0,
            strategy=strategy,
        )
        assert lease2 is not None
        c.teardown(lease2, failure=None)

    def test_timeout_error_preserves_holder_metadata_and_cleanup_on_base_exception(
        self,
        coord: tuple[SlotCoordinator, _InMemoryPool, Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("METAPROC_AUTH_POOL_LOCK_TIMEOUT_S", "0")
        c, _pool, runs_dir = coord
        strategy = SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt1",))

        lease1 = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i1",
            attempt=0,
            strategy=strategy,
        )
        assert lease1 is not None
        try:
            with pytest.raises(LockTimeoutError) as exc_info:
                c.acquire_slot(
                    "claude-code-cli",
                    runs_dir=runs_dir,
                    run_id="r",
                    step="s",
                    item="i2",
                    attempt=0,
                    strategy=strategy,
                )
            msg = str(exc_info.value)
            assert "V-B safe-mode:" in msg
            assert f"pid={os.getpid()}" in msg
            assert f"host={platform.node()!r}" in msg
            assert "token=" in msg
            assert exc_info.value.holder_state == "running"
            assert "The lock is busy, so the adapter and label combination" in msg
            assert "fan-out-saturated: wait" in msg
        finally:
            c.teardown(lease1, failure=None)

        # BaseException during materialize_credential releases V-B lock.
        lock_path = vehicle_b_label_lock_path("claude-code-cli", "alt1")
        with monkeypatch.context() as m:
            m.setattr(
                _Adapter,
                "materialize_credential",
                lambda *_a, **_kw: (_ for _ in ()).throw(KeyboardInterrupt("ctrl-c")),
            )
            with pytest.raises(KeyboardInterrupt):
                c.acquire_slot(
                    "claude-code-cli",
                    runs_dir=runs_dir,
                    run_id="r",
                    step="s",
                    item="i3",
                    attempt=0,
                    strategy=strategy,
                )
        assert not lock_path.exists()

        # Failure in credential_scope_env releases both V-B lock and active counter.
        with monkeypatch.context() as m:
            m.setattr(
                _Adapter,
                "credential_scope_env",
                lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("scope env boom")),
            )
            with pytest.raises(RuntimeError, match="scope env boom"):
                c.acquire_slot(
                    "claude-code-cli",
                    runs_dir=runs_dir,
                    run_id="r",
                    step="s",
                    item="i4",
                    attempt=0,
                    strategy=strategy,
                )
        assert not lock_path.exists()
        assert c._active_counter.snapshot().get(("claude-code-cli", "alt1"), 0) == 0

    @pytest.mark.parametrize(
        "label",
        ["-work", "--", "-1", "café", ".-work", "-con.", "con", "nul.txt", "a.", "x" * 130],
    )
    def test_vehicle_b_label_lock_path_satisfies_xflock_naming_for_edge_labels(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str
    ) -> None:
        """A1: every operator/edge label produces a lock path accepted by real xflock."""
        monkeypatch.setenv("METAPROC_AUTH_POOL_LOCK_DIR", str(tmp_path / "locks"))
        lock_path = vehicle_b_label_lock_path("claude-code-cli", label)
        lease = acquire_xflock(lock_path, timeout=0, make_parents=True)
        try:
            assert lock_path.is_dir()
        finally:
            assert lease.release() is True

    def test_duplicate_teardown_is_quietly_idempotent(
        self,
        coord: tuple[SlotCoordinator, _InMemoryPool, Path],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """B4: calling teardown twice emits no false-alarm lock-loss warning."""
        c, _pool, runs_dir = coord
        strategy = SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt1",))
        lease = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i1",
            attempt=0,
            strategy=strategy,
        )
        assert lease is not None
        with caplog.at_level(logging.WARNING, logger="metaproc.dispatch.slot_coordinator"):
            c.teardown(lease, failure=None)
            c.teardown(lease, failure=None)
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_forked_child_teardown_catches_runtime_error_and_releases_counter(
        self,
        coord: tuple[SlotCoordinator, _InMemoryPool, Path],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """B4: RuntimeError from forked-child release never escapes teardown or leaks counter."""
        c, _pool, runs_dir = coord
        strategy = SelectionStrategy(SelectionPolicy.PRIORITY_ORDER, ("alt1",))
        lease = c.acquire_slot(
            "claude-code-cli",
            runs_dir=runs_dir,
            run_id="r",
            step="s",
            item="i1",
            attempt=0,
            strategy=strategy,
        )
        assert lease is not None and lease.label_lock_lease is not None
        real_pid = lease.label_lock_lease._owner_pid
        object.__setattr__(lease.label_lock_lease, "_owner_pid", real_pid + 1)
        try:
            with caplog.at_level(logging.WARNING, logger="metaproc.dispatch.slot_coordinator"):
                c.teardown(lease, failure=None)
            assert c._active_counter.snapshot().get(("claude-code-cli", "alt1"), 0) == 0
            assert any("another process" in r.getMessage() for r in caplog.records)
        finally:
            object.__setattr__(lease.label_lock_lease, "_owner_pid", real_pid)
            lease.label_lock_lease.release()

    def test_default_metaproc_home_lock_dir_is_created_mode_0700(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """C4: acquiring a default V-B lock never creates ~/.metaproc with mode 0755."""
        monkeypatch.delenv("METAPROC_AUTH_POOL_LOCK_DIR", raising=False)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        lock_path = vehicle_b_label_lock_path("claude-code-cli", "alt1")
        lease = slot_coordinator_module._acquire_vehicle_b_label_lock(lock_path)  # pyright: ignore[reportPrivateUsage]
        try:
            metaproc_home = tmp_path / ".metaproc"
            assert (metaproc_home.stat().st_mode & 0o777) == 0o700
        finally:
            assert lease.release() is True
