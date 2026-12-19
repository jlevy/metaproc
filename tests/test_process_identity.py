"""Clock-independent process identity and boot-scoped liveness in ``process_liveness``."""

from __future__ import annotations

import os
import sys

import pytest

from metaproc.io import process_liveness as pl
from metaproc.io.process_liveness import (
    current_process_identity,
    is_local_pid_alive,
    is_previous_boot_of_local_machine,
    probe_process_liveness,
    process_create_time,
    process_identity_matches,
    process_start_ticks,
)

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="uses /proc/<pid>/stat and psutil's Linux btime"
)

_THIS_HOST = "build-host"
_THIS_BOOT = "aaaaaaaa-1111-4222-8333-444444444444"
_EARLIER_BOOT = "11111111-2222-4333-8444-555555555555"
_THIS_MACHINE = "0123456789abcdef0123456789abcdef"
_OTHER_MACHINE = "fedcba9876543210fedcba9876543210"


def step_wall_clock(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Simulate a wall-clock step as psutil sees it on Linux.

    psutil computes ``create_time()`` as start ticks plus ``btime`` from ``/proc/stat``,
    re-read on every call, and ``btime`` moves when the clock is stepped.
    """
    import psutil._pslinux as pslinux  # noqa: PLC0415 -- Linux-only psutil backend

    real_btime = pslinux.boot_time()
    monkeypatch.setattr(pslinux, "boot_time", lambda: real_btime + seconds)


@pytest.fixture
def fixed_machine_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin this machine's host name, boot id and machine id so the rules are platform independent."""
    monkeypatch.setattr(pl, "local_host", lambda: _THIS_HOST)
    monkeypatch.setattr(pl, "local_boot_id", lambda: _THIS_BOOT)
    monkeypatch.setattr(pl, "local_machine_id", lambda: _THIS_MACHINE)


@linux_only
def test_live_process_identity_survives_wall_clock_step(monkeypatch: pytest.MonkeyPatch) -> None:
    ident = current_process_identity()
    assert ident.start_ticks is not None

    step_wall_clock(monkeypatch, 2.0)

    # psutil's wall-clock start time moved with the clock ...
    moved_create_time = process_create_time(ident.pid)
    assert moved_create_time is not None and ident.create_time is not None
    assert moved_create_time - ident.create_time >= 1.5
    # ... but the recorded start ticks still identify the live process.
    assert process_start_ticks(ident.pid) == ident.start_ticks
    assert is_local_pid_alive(
        ident.pid, create_time=ident.create_time, start_ticks=ident.start_ticks
    )
    assert (
        probe_process_liveness(
            pid=ident.pid,
            host=ident.host,
            machine_id=ident.machine_id,
            boot_id=ident.boot_id,
            pidns=ident.pidns,
            create_time=ident.create_time,
            start_ticks=ident.start_ticks,
        )
        is True
    )


@linux_only
def test_start_ticks_detect_pid_reuse_and_reject_impossible_records() -> None:
    pid = os.getpid()
    ticks = process_start_ticks(pid)
    assert ticks is not None and ticks > 0

    assert process_identity_matches(pid, start_ticks=ticks) is True
    # A record that started earlier belongs to a process that held the PID before.
    assert process_identity_matches(pid, start_ticks=ticks - 1) is False
    # A record that started later than the PID's current holder cannot be genuine.
    assert process_identity_matches(pid, start_ticks=ticks + 1) is None
    # Start ticks decide even when the wall-clock start time disagrees.
    assert process_identity_matches(pid, create_time=1.0, start_ticks=ticks) is True
    # Records without start ticks fall back to the wall-clock comparison.
    assert process_identity_matches(pid, create_time=1.0) is False
    # Malformed start ticks are ignored, not trusted.
    for bad in (True, -1, "123", 1.5):
        assert process_identity_matches(pid, start_ticks=bad) is True


def test_parse_linux_start_ticks_handles_parenthesized_command_names() -> None:
    fields = ["S", *(["0"] * 18), "4242", *(["0"] * 10)]
    assert pl._parse_linux_start_ticks("77 (evil) name (x)) " + " ".join(fields)) == 4242
    assert pl._parse_linux_start_ticks("77 (short) S 1 2") is None
    assert pl._parse_linux_start_ticks("garbage without parens") is None


@pytest.mark.usefixtures("fixed_machine_scope")
def test_record_from_an_earlier_boot_of_this_machine_is_proven_dead() -> None:
    host = pl.local_host()
    # The PID is live now, but a record from an earlier boot cannot be about this process.
    record: dict[str, object] = {
        "pid": os.getpid(),
        "host": host,
        "machine_id": _THIS_MACHINE,
        "boot_id": _EARLIER_BOOT,
        "pidns": pl.local_pidns(),
    }

    def probe(**overrides: object) -> bool | None:
        return probe_process_liveness(**{**record, **overrides})  # pyright: ignore[reportArgumentType]

    assert probe() is False
    # Every process of an earlier boot is gone, whatever its PID namespace.
    assert probe(pidns="pid:[4026500000]") is False
    # Another machine that shares the host name: unknown, never dead.
    assert probe(machine_id=_OTHER_MACHINE) is None
    assert probe(machine_id=None) is None
    # Another host: unknown.
    assert probe(host="other-host.example") is None
    # The current boot in another PID namespace: unknown.
    assert probe(boot_id=_THIS_BOOT, pidns="pid:[4026500000]") is None


def test_previous_boot_rule_ignores_clock_derived_fallback_boot_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pl, "local_host", lambda: _THIS_HOST)
    monkeypatch.setattr(pl, "local_boot_id", lambda: "boot:2000")
    monkeypatch.setattr(pl, "local_machine_id", lambda: None)
    host = pl.local_host()
    assert not is_previous_boot_of_local_machine(host=host, machine_id=None, boot_id="boot:1000")
    assert probe_process_liveness(pid=os.getpid(), host=host, boot_id="boot:1000") is None


def test_machines_without_machine_id_compare_by_host_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pl, "local_host", lambda: _THIS_HOST)
    monkeypatch.setattr(pl, "local_boot_id", lambda: _THIS_BOOT)
    monkeypatch.setattr(pl, "local_machine_id", lambda: None)
    host = pl.local_host()
    assert is_previous_boot_of_local_machine(host=host, machine_id=None, boot_id=_EARLIER_BOOT)
    assert not is_previous_boot_of_local_machine(
        host=host, machine_id=_THIS_MACHINE, boot_id=_EARLIER_BOOT
    )


@pytest.mark.parametrize("generic_host", ["localhost", "LOCALHOST.localdomain", "localhost6"])
def test_generic_host_names_never_prove_an_earlier_boot(
    monkeypatch: pytest.MonkeyPatch, generic_host: str
) -> None:
    monkeypatch.setattr(pl, "local_host", lambda: generic_host)
    monkeypatch.setattr(pl, "local_boot_id", lambda: _THIS_BOOT)
    monkeypatch.setattr(pl, "local_machine_id", lambda: _THIS_MACHINE)
    assert not is_previous_boot_of_local_machine(
        host=generic_host, machine_id=_THIS_MACHINE, boot_id=_EARLIER_BOOT
    )
    assert (
        probe_process_liveness(
            pid=os.getpid(), host=generic_host, machine_id=_THIS_MACHINE, boot_id=_EARLIER_BOOT
        )
        is None
    )


@pytest.mark.parametrize(
    "bad_pid", [None, True, False, 0, -7, "0", "12", "not-a-pid", 3.5, float("nan")]
)
def test_pid_that_is_not_a_positive_integer_is_unknown_in_local_scope(bad_pid: object) -> None:
    ident = current_process_identity()
    assert (
        probe_process_liveness(
            pid=bad_pid,
            host=ident.host,
            machine_id=ident.machine_id,
            boot_id=ident.boot_id,
            pidns=ident.pidns,
        )
        is None
    )


def test_current_identity_records_machine_and_start_ticks_on_linux() -> None:
    ident = current_process_identity()
    assert ident.machine_id == pl.local_machine_id()
    if sys.platform.startswith("linux"):
        assert ident.start_ticks == process_start_ticks(os.getpid())
    else:
        assert ident.start_ticks is None
