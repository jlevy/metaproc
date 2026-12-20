"""Host admission on the scalar (non-fan-out) launch path.

The behaviour under test is that a direct adapter launch takes a host slot, and the
behaviour under test just as much is that it degrades to launching anyway when the gate
is unreachable. A step that ran before admission existed must not start failing because
a shared slot directory is unwritable.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

import pytest

from metaproc.runpool.event_models import HostAdmissionDeniedEvent
from metaproc.runpool.event_reader import read_runpool_events
from metaproc.runpool.events import EventLogger
from metaproc.runpool.host_admission import (
    HostAdmissionGate,
    list_host_admission_slots,
)
from metaproc.runpool.scalar_admission import (
    SCALAR_ACQUIRE_TIMEOUT_S,
    SCALAR_DEFAULT_HOST_LIMIT,
    admitted_launch,
)


def _held(root: Path, namespace: str) -> int:
    """Count slots still occupied by a live owner."""
    slots = list_host_admission_slots(root_dir=root, namespace=namespace)
    return len([s for s in slots if s.status == "alive"])


class TestFailedReleaseIsRetried:
    def test_the_next_scalar_admission_retries_a_failed_release(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review D7: a failed scalar release does not hold the slot for the whole run."""
        from metaproc.runpool import scalar_admission  # noqa: PLC0415 -- module state

        real_release = HostAdmissionGate.release
        failures_left = 1

        def flaky_release(gate: HostAdmissionGate, lease: Any) -> bool:
            nonlocal failures_left
            if failures_left:
                failures_left -= 1
                return False
            return real_release(gate, lease)

        monkeypatch.setattr(HostAdmissionGate, "release", flaky_release)

        async def launch() -> str:
            async with admitted_launch(
                enabled=True, limit=2, label="run/step", pool_id="p1", root_dir=tmp_path
            ) as lease:
                assert lease is not None
                return lease.namespace

        namespace = asyncio.run(launch())
        assert _held(tmp_path, namespace) == 1
        assert len(scalar_admission._deferred_scalar_gates) == 1

        asyncio.run(launch())
        assert _held(tmp_path, namespace) == 0
        assert scalar_admission._deferred_scalar_gates == []

    def test_a_release_that_keeps_failing_is_retried_while_the_next_launch_waits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review E1: with limit 1, the next launch does not wait out its whole timeout.

        The first launch's release fails, and so does the first retry. The next launch's
        gate takes the earlier lease over and retries it before every scan, so it is
        admitted at the next poll instead of launching without a slot after the timeout.
        """
        from metaproc.runpool import scalar_admission  # noqa: PLC0415 -- module state

        real_release = HostAdmissionGate.release
        failures_left = 2

        def flaky_release(gate: HostAdmissionGate, lease: Any) -> bool:
            nonlocal failures_left
            if failures_left:
                failures_left -= 1
                return False
            return real_release(gate, lease)

        monkeypatch.setattr(HostAdmissionGate, "release", flaky_release)
        monkeypatch.setattr(scalar_admission, "SCALAR_ACQUIRE_TIMEOUT_S", 3.0)

        async def launch() -> tuple[str, bool]:
            async with admitted_launch(
                enabled=True, limit=1, label="run/step", pool_id="p1", root_dir=tmp_path
            ) as lease:
                return ("" if lease is None else lease.namespace), lease is not None

        namespace, admitted = asyncio.run(launch())
        assert admitted
        assert _held(tmp_path, namespace) == 1
        started = time.monotonic()
        _namespace, admitted = asyncio.run(launch())
        elapsed = time.monotonic() - started
        assert admitted
        assert elapsed < 2.0, elapsed
        assert failures_left == 0
        assert _held(tmp_path, namespace) == 0
        assert scalar_admission._deferred_scalar_gates == []

    def test_a_launch_cancelled_while_it_waits_keeps_the_release_it_took_over(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cancelled wait hands the earlier failed release on to the next launch."""
        from metaproc.runpool import scalar_admission  # noqa: PLC0415 -- module state

        real_release = HostAdmissionGate.release
        releases_fail = True

        def flaky_release(gate: HostAdmissionGate, lease: Any) -> bool:
            return False if releases_fail else real_release(gate, lease)

        monkeypatch.setattr(HostAdmissionGate, "release", flaky_release)

        async def launch() -> str:
            async with admitted_launch(
                enabled=True, limit=1, label="run/step", pool_id="p1", root_dir=tmp_path
            ) as lease:
                return "" if lease is None else lease.namespace

        namespace = asyncio.run(launch())
        assert _held(tmp_path, namespace) == 1

        async def cancelled_launch() -> None:
            await asyncio.wait_for(launch(), timeout=0.3)

        with pytest.raises(TimeoutError):
            asyncio.run(cancelled_launch())
        assert sum(g.pending_release_count for g in scalar_admission._deferred_scalar_gates) == 1

        releases_fail = False
        assert asyncio.run(launch()) == namespace
        assert _held(tmp_path, namespace) == 0
        assert scalar_admission._deferred_scalar_gates == []


class TestSlotIsHeld:
    def test_a_launch_occupies_a_host_slot_for_its_duration(self, tmp_path: Path) -> None:
        async def run() -> None:
            async with admitted_launch(
                enabled=True, limit=2, label="run/step", pool_id="p1", root_dir=tmp_path
            ) as lease:
                assert lease is not None
                assert _held(tmp_path, lease.namespace) == 1

        asyncio.run(run())

    def test_the_slot_is_released_afterwards(self, tmp_path: Path) -> None:
        async def run() -> str:
            async with admitted_launch(
                enabled=True, limit=2, label="run/step", pool_id="p1", root_dir=tmp_path
            ) as lease:
                assert lease is not None
                return lease.namespace

        namespace = asyncio.run(run())
        assert _held(tmp_path, namespace) == 0

    def test_the_slot_is_released_even_when_the_launch_raises(self, tmp_path: Path) -> None:
        """A crashing adapter must not leak capacity."""
        captured: dict[str, str] = {}

        async def run() -> None:
            async with admitted_launch(
                enabled=True, limit=2, label="run/step", pool_id="p1", root_dir=tmp_path
            ) as lease:
                assert lease is not None
                captured["namespace"] = lease.namespace
                raise RuntimeError("adapter died")

        with pytest.raises(RuntimeError):
            asyncio.run(run())

        assert _held(tmp_path, captured["namespace"]) == 0


class TestMutualExclusion:
    def test_concurrent_scalar_launches_share_one_host_limit(self, tmp_path: Path) -> None:
        """Two independent launches at limit=1 serialise.

        This is the property the recorded host crashes needed and did not have: a resume
        that re-dispatched every in-flight item arrived as one simultaneous wave.
        """
        order: list[str] = []

        async def launch(name: str) -> None:
            async with admitted_launch(
                enabled=True, limit=1, label=name, pool_id=name, root_dir=tmp_path
            ) as lease:
                assert lease is not None
                order.append(f"enter:{name}")
                await asyncio.sleep(0.05)
                order.append(f"exit:{name}")

        async def run() -> None:
            await asyncio.gather(launch("a"), launch("b"))

        asyncio.run(run())

        # Whoever went first, the other cannot have entered before that one left.
        assert order[0].startswith("enter:")
        assert order[1].startswith("exit:")
        assert order[1].split(":")[1] == order[0].split(":")[1]

    def test_launches_run_concurrently_when_the_limit_allows(self, tmp_path: Path) -> None:
        overlapped = False

        async def launch(name: str, peer: asyncio.Event, mine: asyncio.Event) -> None:
            nonlocal overlapped
            async with admitted_launch(
                enabled=True, limit=2, label=name, pool_id=name, root_dir=tmp_path
            ):
                mine.set()
                try:
                    await asyncio.wait_for(peer.wait(), timeout=2.0)
                    overlapped = True
                except TimeoutError:
                    pass

        async def run() -> None:
            a, b = asyncio.Event(), asyncio.Event()
            await asyncio.gather(launch("a", b, a), launch("b", a, b))

        asyncio.run(run())

        assert overlapped


class TestDegradesRatherThanFails:
    def test_disabled_admission_yields_no_lease_and_still_runs(self, tmp_path: Path) -> None:
        ran = False

        async def run() -> None:
            nonlocal ran
            async with admitted_launch(
                enabled=False, limit=4, label="run/step", pool_id="p1", root_dir=tmp_path
            ) as lease:
                ran = True
                assert lease is None

        asyncio.run(run())
        assert ran

    def test_a_nonpositive_limit_yields_no_lease_and_still_runs(self, tmp_path: Path) -> None:
        async def run() -> None:
            async with admitted_launch(
                enabled=True, limit=0, label="run/step", pool_id="p1", root_dir=tmp_path
            ) as lease:
                assert lease is None

        asyncio.run(run())

    def test_an_unreachable_gate_does_not_fail_the_launch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Adding admission must not add a new outage mode."""

        async def boom(*_args: object, **_kwargs: object) -> None:
            raise OSError("slot directory is not writable")

        monkeypatch.setattr(HostAdmissionGate, "acquire", boom)
        ran = False

        async def run() -> None:
            nonlocal ran
            async with admitted_launch(
                enabled=True, limit=2, label="run/step", pool_id="p1", root_dir=tmp_path
            ) as lease:
                ran = True
                assert lease is None

        asyncio.run(run())
        assert ran

    def test_a_timed_out_acquire_does_not_fail_the_launch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def slow(*_args: object, **_kwargs: object) -> None:
            raise TimeoutError

        monkeypatch.setattr(HostAdmissionGate, "acquire", slow)

        async def run() -> None:
            async with admitted_launch(
                enabled=True, limit=2, label="run/step", pool_id="p1", root_dir=tmp_path
            ) as lease:
                assert lease is None

        asyncio.run(run())


def test_real_gate_refusal_records_wait_then_timeout_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("metaproc.runpool.scalar_admission.SCALAR_ACQUIRE_TIMEOUT_S", 0.2)
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1)
    events_path = tmp_path / "events.jsonl"

    async def run() -> None:
        held = await gate.acquire(label="owner", pool_id="owner")
        try:
            with EventLogger(events_path) as logger:
                async with admitted_launch(
                    enabled=True,
                    limit=1,
                    label="waiting",
                    pool_id="waiting",
                    root_dir=tmp_path / "slots",
                    event_logger=logger,
                ) as lease:
                    assert lease is None
        finally:
            gate.release(held)

    asyncio.run(run())
    events = read_runpool_events(events_path)
    assert len(events) == 2
    assert all(isinstance(event, HostAdmissionDeniedEvent) for event in events)
    raw = [json.loads(line) for line in events_path.read_text().splitlines()]
    assert [(event["reason"], event["decision"]) for event in raw] == [
        ("no_available_slot", "wait"),
        ("timeout", "bypass"),
    ]
    assert all(event["limit"] == 1 and event["label"] == "waiting" for event in raw)
    assert "error" not in raw[0]
    assert "timed out waiting for a host admission slot" in raw[1]["error"]
    assert "waited_s" not in raw[0]
    assert raw[1]["waited_s"] >= 0.2
    bypass = events[1]
    assert isinstance(bypass, HostAdmissionDeniedEvent)
    assert bypass.waited_s == raw[1]["waited_s"]
    assert re.search(
        r"host admission unavailable for waiting after \d+\.\ds at limit 1 .*"
        r"launching without a slot",
        caplog.text,
    )


class TestScalarDefaults:
    """The constants that decide whether best-effort admission is a safety valve or a
    latency tax. Pinned so they cannot silently revert.

    At limit 1 the scalar gate scans only slot-0 of the shared namespace, which a busy
    fan-out pool holds indefinitely; combined with the gate's default 300s acquire
    timeout, every scalar step on such a host waited five minutes and then launched
    ungoverned anyway.
    """

    def test_the_scalar_acquire_timeout_is_a_valve_not_a_stall(self) -> None:
        assert SCALAR_ACQUIRE_TIMEOUT_S <= 60.0

    def test_the_scalar_default_limit_is_not_one(self) -> None:
        """Limit 1 serializes unrelated scalar steps even on an idle host, and nothing
        in the incident record motivates it: the failures were dozens of simultaneous
        launches, not two."""
        assert SCALAR_DEFAULT_HOST_LIMIT >= 2

    def test_admitted_launch_uses_the_scalar_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, Any] = {}
        original = HostAdmissionGate.__init__

        def spy(self: HostAdmissionGate, **kwargs: Any) -> None:
            captured.update(kwargs)
            original(self, **kwargs)

        monkeypatch.setattr(HostAdmissionGate, "__init__", spy)

        async def run() -> None:
            async with admitted_launch(
                enabled=True, limit=2, label="run/step", pool_id="p1", root_dir=tmp_path
            ):
                pass

        asyncio.run(run())

        assert captured.get("acquire_timeout_s") == SCALAR_ACQUIRE_TIMEOUT_S
