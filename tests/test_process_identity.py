"""Clock-independent process identity and the scoped liveness rule in ``process_liveness``."""

from __future__ import annotations

import hashlib
import hmac
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import psutil
import pytest

from metaproc.io import process_liveness as pl
from metaproc.io.process_liveness import (
    current_process_identity,
    hash_machine_id,
    is_local_pid_alive,
    is_previous_boot_of_local_machine,
    owner_scope,
    probe_process_liveness,
    process_create_time,
    process_identity_matches,
    process_start_ticks,
)

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="uses /proc/<pid>/stat and psutil's Linux btime"
)


def _canonical_boot_id(uuid: str) -> str:
    """A boot id as this platform's kernel writes it: upper case on macOS, else lower case."""
    return uuid.upper() if sys.platform == "darwin" else uuid


_THIS_HOST = "build-host"
_THIS_BOOT = _canonical_boot_id("aaaaaaaa-1111-4222-8333-444444444444")
_EARLIER_BOOT = _canonical_boot_id("11111111-2222-4333-8444-555555555555")
_THIS_MACHINE = "0123456789abcdef0123456789abcdef"
_OTHER_MACHINE = "fedcba9876543210fedcba9876543210"
_OTHER_PIDNS = "pid:[4026500000]"
# The kernel's initial PID namespace (PROC_PID_INIT_INO), the host's own.
_INITIAL_PIDNS = "pid:[4026531836]"
# A container's PID namespace. Containers started from one image share a machine id,
# and a container recreated after a reboot can get the same namespace inode number.
_CONTAINER_PIDNS = "pid:[4026532312]"
_OTHER_TIMENS = "time:[4026500001]"
_SCOPE_KEYS = ("host", "machine_id", "boot_id", "pidns", "timens")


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
    """Pin this machine's host name, boot id, machine id and, on Linux, the host's PID namespace.

    That keeps the rules platform independent, including inside a container.
    """
    monkeypatch.setattr(pl, "local_host", lambda: _THIS_HOST)
    monkeypatch.setattr(pl, "local_boot_id", lambda: _THIS_BOOT)
    monkeypatch.setattr(pl, "local_machine_id", lambda: _THIS_MACHINE)
    if sys.platform.startswith("linux"):
        monkeypatch.setattr(pl, "local_pidns", lambda: _INITIAL_PIDNS)


def _identity_kwargs() -> dict[str, object]:
    """The probe arguments for a record this process would write about itself."""
    ident = current_process_identity()
    return {
        "pid": ident.pid,
        "host": ident.host,
        "machine_id": ident.machine_id,
        "boot_id": ident.boot_id,
        "pidns": ident.pidns,
        "timens": ident.timens,
        "create_time": ident.create_time,
        "start_ticks": ident.start_ticks,
    }


def _scope_kwargs(kwargs: dict[str, object]) -> dict[str, object]:
    return {key: kwargs[key] for key in _SCOPE_KEYS}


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
    assert probe_process_liveness(**_identity_kwargs()) is True  # pyright: ignore[reportArgumentType]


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


def test_create_time_later_than_the_live_start_is_unknown_not_reused() -> None:
    pid = os.getpid()
    live = process_create_time(pid)
    assert live is not None
    assert process_identity_matches(pid, create_time=live) is True
    assert process_identity_matches(pid, create_time=live - 60.0) is False
    # As with start ticks, and as in strif: no process that held the PID started later.
    assert process_identity_matches(pid, create_time=live + 60.0) is None


def test_identity_without_evidence_is_unverified_only_when_evidence_is_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = os.getpid()
    assert process_identity_matches(pid) is True
    assert process_identity_matches(pid, require_evidence=True) is None
    # A recorded start that cannot be compared with the live process is not evidence.
    monkeypatch.setattr(pl, "process_start_ticks", lambda _pid: None)
    monkeypatch.setattr(pl, "process_create_time", lambda _pid: None)
    assert process_identity_matches(pid, start_ticks=5, create_time=5.0) is True
    assert process_identity_matches(pid, start_ticks=5, require_evidence=True) is None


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
        "timens": pl.local_timens(),
    }

    def probe(**overrides: object) -> bool | None:
        return probe_process_liveness(**{**record, **overrides})  # pyright: ignore[reportArgumentType]

    assert probe() is False
    assert owner_scope(**_scope_kwargs(record)) == "earlier_boot"  # pyright: ignore[reportArgumentType]
    # Callers that want more evidence get "unknown" instead.
    assert probe(earlier_boot_proves_dead=False) is None
    # The time namespace is not part of the earlier-boot rule.
    assert probe(timens=_OTHER_TIMENS) is False
    if sys.platform.startswith("linux"):
        # Another PID namespace: unknown, never dead. A container shown a private boot id
        # in the host's boot would otherwise look like an earlier boot (review E1, path B).
        assert probe(pidns=_OTHER_PIDNS) is None
        assert probe(pidns=None) is None
    # Another machine that shares the host name: unknown, never dead.
    assert probe(machine_id=_OTHER_MACHINE) is None
    assert probe(machine_id=None) is None
    # Another host: unknown.
    assert probe(host="other-host.example") is None
    # The current boot in another PID namespace: unknown.
    assert probe(boot_id=_THIS_BOOT, pidns=_OTHER_PIDNS) is None


@linux_only
@pytest.mark.parametrize("reader_pidns", [_CONTAINER_PIDNS, _INITIAL_PIDNS])
def test_container_record_never_proves_an_earlier_boot(
    monkeypatch: pytest.MonkeyPatch, reader_pidns: str
) -> None:
    """Containers from one image share a machine id and can show one namespace number.

    Strif review M1: with the same host name, machine id and PID namespace inode, a live
    container's lock looked like a leftover of an earlier boot. Only a record and a
    reader both in the initial PID namespace prove an earlier boot; anything else is
    unknown, so a container's slot or lock needs an operator after a reboot.
    """
    monkeypatch.setattr(pl, "local_host", lambda: _THIS_HOST)
    monkeypatch.setattr(pl, "local_boot_id", lambda: _THIS_BOOT)
    monkeypatch.setattr(pl, "local_machine_id", lambda: _THIS_MACHINE)
    monkeypatch.setattr(pl, "local_pidns", lambda: reader_pidns)
    record: dict[str, object] = {
        "pid": os.getpid(),
        "host": _THIS_HOST,
        "machine_id": _THIS_MACHINE,
        "boot_id": _EARLIER_BOOT,
        "pidns": _CONTAINER_PIDNS,
        "timens": pl.local_timens(),
    }
    assert not is_previous_boot_of_local_machine(
        host=_THIS_HOST, machine_id=_THIS_MACHINE, boot_id=_EARLIER_BOOT, pidns=_CONTAINER_PIDNS
    )
    assert owner_scope(**_scope_kwargs(record)) == "unknown"  # pyright: ignore[reportArgumentType]
    assert probe_process_liveness(**record) is None  # pyright: ignore[reportArgumentType]
    # The same record from the host's own PID namespace, read there, is an earlier boot.
    monkeypatch.setattr(pl, "local_pidns", lambda: _INITIAL_PIDNS)
    assert is_previous_boot_of_local_machine(
        host=_THIS_HOST, machine_id=_THIS_MACHINE, boot_id=_EARLIER_BOOT, pidns=_INITIAL_PIDNS
    )


def test_previous_boot_rule_ignores_clock_derived_fallback_boot_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pl, "local_host", lambda: _THIS_HOST)
    monkeypatch.setattr(pl, "local_boot_id", lambda: "boot:2000")
    monkeypatch.setattr(pl, "local_machine_id", lambda: _THIS_MACHINE)
    host = pl.local_host()
    pidns = pl.local_pidns()
    assert not is_previous_boot_of_local_machine(
        host=host, machine_id=_THIS_MACHINE, boot_id="boot:1000", pidns=pidns
    )
    assert (
        probe_process_liveness(
            pid=os.getpid(),
            host=host,
            machine_id=_THIS_MACHINE,
            boot_id="boot:1000",
            pidns=pidns,
            timens=pl.local_timens(),
        )
        is None
    )


def test_machines_without_machine_id_never_prove_an_earlier_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Review E1: a host name alone does not identify a machine (cloned images keep it).
    monkeypatch.setattr(pl, "local_host", lambda: _THIS_HOST)
    monkeypatch.setattr(pl, "local_boot_id", lambda: _THIS_BOOT)
    monkeypatch.setattr(pl, "local_machine_id", lambda: None)
    host = pl.local_host()
    pidns = pl.local_pidns()
    assert not is_previous_boot_of_local_machine(
        host=host, machine_id=None, boot_id=_EARLIER_BOOT, pidns=pidns
    )
    assert not is_previous_boot_of_local_machine(
        host=host, machine_id=_THIS_MACHINE, boot_id=_EARLIER_BOOT, pidns=pidns
    )
    # In the current boot, two machines without a machine id still compare by the rest.
    assert (
        owner_scope(
            host=host, machine_id=None, boot_id=_THIS_BOOT, pidns=pidns, timens=pl.local_timens()
        )
        == "local"
    )


@pytest.mark.parametrize(
    "generic_host", ["localhost", "LOCALHOST.localdomain", "localhost6", "(none)", "(NONE)"]
)
def test_generic_host_names_never_prove_an_earlier_boot(
    monkeypatch: pytest.MonkeyPatch, generic_host: str
) -> None:
    monkeypatch.setattr(pl, "local_host", lambda: generic_host)
    monkeypatch.setattr(pl, "local_boot_id", lambda: _THIS_BOOT)
    monkeypatch.setattr(pl, "local_machine_id", lambda: _THIS_MACHINE)
    pidns = pl.local_pidns()
    assert not is_previous_boot_of_local_machine(
        host=generic_host, machine_id=_THIS_MACHINE, boot_id=_EARLIER_BOOT, pidns=pidns
    )
    assert (
        probe_process_liveness(
            pid=os.getpid(),
            host=generic_host,
            machine_id=_THIS_MACHINE,
            boot_id=_EARLIER_BOOT,
            pidns=pidns,
            timens=pl.local_timens(),
        )
        is None
    )


def test_empty_host_name_never_proves_an_earlier_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strif review N5: an empty host name never qualifies, even when this host's is empty."""
    monkeypatch.setattr(pl, "local_host", lambda: "")
    monkeypatch.setattr(pl, "local_boot_id", lambda: _THIS_BOOT)
    monkeypatch.setattr(pl, "local_machine_id", lambda: _THIS_MACHINE)
    if sys.platform.startswith("linux"):
        monkeypatch.setattr(pl, "local_pidns", lambda: _INITIAL_PIDNS)
    assert not is_previous_boot_of_local_machine(
        host="", machine_id=_THIS_MACHINE, boot_id=_EARLIER_BOOT, pidns=pl.local_pidns()
    )


_LINUX_BOOT = "0f1e2d3c-4b5a-4697-8a8b-9c0d1e2f3a4b"
_LINUX_EARLIER_BOOT = "11111111-2222-4333-8444-555555555555"


@pytest.mark.parametrize(
    ("platform_name", "local_boot", "recorded_boot", "expected"),
    [
        # Another boot in the kernel's own form proves the owner dead.
        ("linux", _LINUX_BOOT, _LINUX_EARLIER_BOOT, True),
        ("darwin", _LINUX_BOOT.upper(), _LINUX_EARLIER_BOOT.upper(), True),
        # This boot written another way is not an exact boot id: unknown, never dead.
        ("linux", _LINUX_BOOT, _LINUX_BOOT.upper(), False),
        ("linux", _LINUX_BOOT, _LINUX_BOOT.replace("-", ""), False),
        ("linux", _LINUX_BOOT, f"{{{_LINUX_BOOT}}}", False),
        ("linux", _LINUX_BOOT, "btime:1766150796", False),
        ("linux", _LINUX_BOOT, "boot:1766150796", False),
        ("darwin", _LINUX_BOOT.upper(), _LINUX_BOOT, False),
        ("darwin", _LINUX_BOOT.upper(), _LINUX_BOOT.upper().replace("-", ""), False),
        # A reader whose own boot id is not in the canonical form proves nothing either.
        ("linux", _LINUX_BOOT.upper(), _LINUX_EARLIER_BOOT, False),
        ("darwin", _LINUX_BOOT, _LINUX_EARLIER_BOOT.upper(), False),
        # Windows has no exact boot id.
        ("win32", _LINUX_BOOT, _LINUX_EARLIER_BOOT, False),
    ],
)
def test_earlier_boot_rule_takes_only_canonical_kernel_boot_ids(
    monkeypatch: pytest.MonkeyPatch,
    platform_name: str,
    local_boot: str,
    recorded_boot: str,
    expected: bool,
) -> None:
    """Strif review N1: a boot id is exact only in its platform's canonical form.

    The same boot written another way (another letter case, no hyphens, braces, another
    prefix) may name this very boot, so a mismatch with it is unknown, never dead.
    """
    linux = platform_name == "linux"
    monkeypatch.setattr(sys, "platform", platform_name)
    monkeypatch.setattr(pl, "local_host", lambda: _THIS_HOST)
    monkeypatch.setattr(pl, "local_boot_id", lambda: local_boot)
    monkeypatch.setattr(pl, "local_machine_id", lambda: _THIS_MACHINE)
    monkeypatch.setattr(pl, "local_pidns", lambda: _INITIAL_PIDNS if linux else None)
    assert (
        is_previous_boot_of_local_machine(
            host=_THIS_HOST,
            machine_id=_THIS_MACHINE,
            boot_id=recorded_boot,
            pidns=_INITIAL_PIDNS if linux else None,
        )
        is expected
    )


def test_this_boot_written_another_way_never_proves_a_live_owner_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Strif review N1: this process's own record, with only its boot id rewritten."""
    current = pl.local_boot_id()
    if current is None or not pl._is_exact_boot_id(current):
        pytest.skip(f"no exact kernel boot id here: {current!r}")
    # A specific host name, a known machine id and the initial PID namespace, so that
    # only the boot id decides.
    monkeypatch.setattr(pl, "local_host", lambda: _THIS_HOST)
    monkeypatch.setattr(pl, "local_machine_id", lambda: _THIS_MACHINE)
    if sys.platform.startswith("linux"):
        monkeypatch.setattr(pl, "local_pidns", lambda: _INITIAL_PIDNS)
    record = {**_identity_kwargs(), "host": _THIS_HOST, "machine_id": _THIS_MACHINE}
    record["pidns"] = pl.local_pidns()
    assert probe_process_liveness(**record) is True  # pyright: ignore[reportArgumentType]
    rewrites = {
        current.swapcase(),
        current.replace("-", ""),
        f"{{{current}}}",
        "btime:1766150796",
    } - {current}
    for rewritten in sorted(rewrites):
        assert probe_process_liveness(**{**record, "boot_id": rewritten}) is None, rewritten  # pyright: ignore[reportArgumentType]
    # Another boot in the canonical form is still proof that the owner exited.
    other = _canonical_boot_id("00000000-0000-4000-8000-000000000000")
    assert probe_process_liveness(**{**record, "boot_id": other}) is False  # pyright: ignore[reportArgumentType]


def test_local_boot_id_is_in_the_canonical_form_the_earlier_boot_rule_takes() -> None:
    """The boot id this process records is one the earlier-boot rule takes as exact."""
    current = pl.local_boot_id()
    if sys.platform == "win32" or current is None or current.startswith("boot:"):
        pytest.skip(f"no exact kernel boot id here: {current!r}")
    assert pl._is_exact_boot_id(current), current


@pytest.mark.parametrize(
    "bad_pid", [None, True, False, 0, -7, "0", "12", "not-a-pid", 3.5, float("nan")]
)
def test_pid_that_is_not_a_positive_integer_is_unknown_in_local_scope(bad_pid: object) -> None:
    kwargs = _identity_kwargs()
    assert owner_scope(**_scope_kwargs(kwargs)) == "local"  # pyright: ignore[reportArgumentType]
    assert probe_process_liveness(**{**kwargs, "pid": bad_pid}) is None  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize(
    ("field", "other"),
    [
        ("host", "other-host.example"),
        ("machine_id", _OTHER_MACHINE),
        ("pidns", _OTHER_PIDNS),
        ("timens", _OTHER_TIMENS),
    ],
)
def test_live_owner_outside_any_scope_field_is_unknown(field: str, other: str) -> None:
    kwargs = _identity_kwargs()
    assert probe_process_liveness(**kwargs) is True  # pyright: ignore[reportArgumentType]
    assert probe_process_liveness(**{**kwargs, field: other}) is None  # pyright: ignore[reportArgumentType]


def test_strict_scope_requires_every_field_to_be_recorded() -> None:
    kwargs = _identity_kwargs()
    if sys.platform.startswith("linux"):
        for field in _SCOPE_KEYS:
            if kwargs[field] is not None:
                assert probe_process_liveness(**{**kwargs, field: None}) is None, field  # pyright: ignore[reportArgumentType]
    # Legacy (v0.7.0) records carry no scope fields and are probed leniently by PID.
    assert (
        probe_process_liveness(
            pid=os.getpid(), host=pl.local_host(), require_boot_id=False, require_pidns=False
        )
        is True
    )


@linux_only
def test_live_owner_read_from_another_time_namespace_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review E3 / #138 D1: start ticks are shown relative to the reader's time namespace."""
    kwargs = _identity_kwargs()
    ticks = kwargs["start_ticks"]
    assert isinstance(ticks, int)
    # A reader whose time namespace has a boottime offset sees the same live process
    # with larger start ticks, which an exact comparison would take for PID reuse.
    monkeypatch.setattr(pl, "local_timens", lambda: _OTHER_TIMENS)
    monkeypatch.setattr(pl, "process_start_ticks", lambda _pid: ticks + 100_000)
    assert probe_process_liveness(**kwargs) is None  # pyright: ignore[reportArgumentType]
    assert owner_scope(**_scope_kwargs(kwargs)) == "unknown"  # pyright: ignore[reportArgumentType]


@linux_only
def test_foreign_procfs_records_no_identity_and_judges_every_owner_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review E4: ``/proc`` from another PID namespace describes other processes."""
    kwargs = _identity_kwargs()
    monkeypatch.setattr(pl, "procfs_is_own_pidns", lambda: False)
    assert pl.local_pidns() is None
    ident = current_process_identity()
    assert (ident.pidns, ident.create_time, ident.start_ticks) == (None, None, None)
    assert probe_process_liveness(**kwargs) is None  # pyright: ignore[reportArgumentType]
    # Legacy records too: psutil would read another namespace's process table.
    assert (
        probe_process_liveness(
            pid=os.getpid(), host=pl.local_host(), require_boot_id=False, require_pidns=False
        )
        is None
    )


def test_nstgid_line_identifies_own_procfs() -> None:
    assert pl._nstgid_lists_only("Name:\tx\nNStgid:\t42\n", 42) is True
    assert pl._nstgid_lists_only("Name:\tx\nNStgid:\t1042\t42\n", 42) is False
    assert pl._nstgid_lists_only("Name:\tx\nNStgid:\t7\n", 42) is False
    assert pl._nstgid_lists_only("Name:\tx\n", 42) is None
    if sys.platform.startswith("linux"):
        assert pl.procfs_is_own_pidns() is True


def _unshare_prefix(*flags: str) -> list[str] | None:
    """Return an ``unshare`` command prefix that works on this machine, or ``None``."""
    unshare = shutil.which("unshare")
    if unshare is None or not sys.platform.startswith("linux"):
        return None
    prefix = [unshare, *flags]
    if os.geteuid() != 0:
        prefix = [unshare, "--user", "--map-root-user", *flags]
    try:
        probe = subprocess.run([*prefix, "true"], capture_output=True, check=False, timeout=30)
    except OSError:
        return None
    return prefix if probe.returncode == 0 else None


_SCOPE_SCRIPT = textwrap.dedent(
    """
    from metaproc.io import process_liveness as pl
    ident = pl.current_process_identity()
    print(pl.procfs_is_own_pidns(), ident.pidns is None, ident.start_ticks is None)
    """
)


def test_procfs_from_an_outer_pid_namespace_is_detected() -> None:
    """Review E4, with real namespaces where this machine allows them."""
    foreign = _unshare_prefix("--pid", "--fork")
    own = _unshare_prefix("--pid", "--fork", "--mount-proc")
    if foreign is None or own is None:
        pytest.skip("unshare cannot create a PID namespace here")
    for prefix, expected in ((foreign, "False True True"), (own, "True False False")):
        result = subprocess.run(
            [*prefix, sys.executable, "-c", _SCOPE_SCRIPT],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected, (prefix, result.stdout, result.stderr)


_HOLDER_SCRIPT = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from metaproc.io import orchestrator_lease as ol
    ol.acquire_lease(Path(sys.argv[1]))
    print("HELD", flush=True)
    time.sleep(60)
    """
)

_READER_SCRIPT = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from metaproc.errors import CLIError
    from metaproc.io import orchestrator_lease as ol
    run_dir = Path(sys.argv[1])
    print("alive" if ol.is_orchestrator_alive(run_dir) else "dead")
    try:
        ol.acquire_lease(run_dir)
        print("taken")
    except CLIError:
        print("refused")
    """
)


def test_reader_in_another_time_namespace_never_takes_a_live_lease(tmp_path: Path) -> None:
    """Review E3, with a real time namespace where this machine allows one."""
    prefix = _unshare_prefix("--time", "--boottime", "100000", "--monotonic", "100000")
    if prefix is None:
        pytest.skip("unshare cannot create a time namespace here")
    run_dir = tmp_path / "run"
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER_SCRIPT, str(run_dir)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "HELD"
        result = subprocess.run(
            [*prefix, sys.executable, "-c", _READER_SCRIPT, str(run_dir)],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["alive", "refused"], result.stderr
    finally:
        holder.kill()
        holder.wait()


# The two test vectors of strif's `docs/mkdir-lock-reference.md` (`machine_id`
# derivation): a Linux machine id and a macOS hardware UUID.
_STRIF_MACHINE_ID_VECTORS = [
    (b"0123456789abcdef0123456789abcdef", "5a9a182042c56695cf713a69f79b8cd2"),
    (b"B5C3A1E2-7F4D-4E21-9A6B-3C8D2E1F0A9B", "fd8f00f2013789e0b3f44fe997729a41"),
]


@pytest.mark.parametrize(("raw", "expected"), _STRIF_MACHINE_ID_VECTORS)
def test_machine_id_matches_strif_test_vectors(raw: bytes, expected: str) -> None:
    """Review E7: the recorded machine id is strif's derivation, bit for bit."""
    assert hash_machine_id(raw) == expected
    assert (
        hmac.new(raw, b"strif.mkdir_lock/v1.0 machine_id", hashlib.sha256).hexdigest()[:32]
        == expected
    )


def test_machine_id_is_a_keyed_hash_never_the_raw_identifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review E7: records hold strif's HMAC-derived machine id, never the identifier."""
    raw, expected = _STRIF_MACHINE_ID_VECTORS[0]
    assert hash_machine_id(raw) == expected
    assert expected != raw.decode()

    monkeypatch.setattr(pl, "_platform_machine_id", lambda: raw)
    pl._cached_machine_id.cache_clear()
    try:
        assert pl.local_machine_id() == expected
        assert current_process_identity().machine_id == expected
    finally:
        pl._cached_machine_id.cache_clear()


@linux_only
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"0123456789abcdef0123456789abcdef\n", b"0123456789abcdef0123456789abcdef"),
        (b"uninitialized\n", None),
        (b"00000000000000000000000000000000\n", None),
        (b"0123456789ABCDEF0123456789ABCDEF\n", None),
        (b"", None),
    ],
)
def test_platform_machine_id_skips_uninitialized_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: bytes,
    expected: bytes | None,
) -> None:
    primary = tmp_path / "machine-id"
    primary.write_bytes(content)
    monkeypatch.setattr(pl, "_LINUX_MACHINE_ID_PATHS", (primary, tmp_path / "missing"))
    assert pl._platform_machine_id() == expected


def test_current_identity_records_scope_and_start_ticks_on_linux() -> None:
    ident = current_process_identity()
    assert ident.machine_id == pl.local_machine_id()
    assert ident.timens == pl.local_timens()
    if sys.platform.startswith("linux"):
        assert ident.start_ticks == process_start_ticks(os.getpid())
        assert ident.pidns == pl.local_pidns()
    else:
        assert ident.start_ticks is None
        assert ident.timens is None


class _HiddenProcess:
    """Stands in for ``psutil.Process`` where ``/proc`` hides the PID (``hidepid=2``)."""

    def __init__(self, pid: int) -> None:
        raise psutil.NoSuchProcess(pid)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX kill(pid, 0)")
@pytest.mark.parametrize(
    ("kill_error", "expected"),
    [
        (PermissionError(1, "Operation not permitted"), True),
        (None, True),
        (ProcessLookupError(3, "No such process"), False),
        (OSError(22, "Invalid argument"), None),
    ],
)
def test_pid_that_psutil_cannot_see_is_confirmed_with_kill(
    monkeypatch: pytest.MonkeyPatch, kill_error: OSError | None, expected: bool | None
) -> None:
    """Review F2: a ``/proc`` with ``hidepid=2`` hides another user's live process.

    psutil then raises ``NoSuchProcess``, so ``kill(pid, 0)`` decides, as in strif's
    rule 6.3: ``EPERM`` (or success) is a process that exists, ``ESRCH`` is gone.
    """
    calls: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        calls.append((pid, sig))
        if kill_error is not None:
            raise kill_error

    monkeypatch.setattr(psutil, "Process", _HiddenProcess)
    monkeypatch.setattr(os, "kill", fake_kill)
    assert pl.probe_local_pid(4242) is expected
    assert pl.probe_local_pid(4242, create_time=1.0, start_ticks=7) is expected
    assert calls == [(4242, 0), (4242, 0)]
    assert is_local_pid_alive(4242) is (expected is not False)


@pytest.mark.parametrize("pid", [0x8000_0000, 2**40])
def test_pid_above_the_platform_maximum_is_unknown(pid: int) -> None:
    """Review F2: no process can have such a PID, and ``os.kill`` cannot take it."""
    if sys.platform == "win32" and pid <= 0xFFFF_FFFF:
        pytest.skip("a valid Windows PID")
    assert pl.probe_local_pid(pid) is None
    # Callers that fail closed keep such an owner: never proven dead.
    assert is_local_pid_alive(pid) is True


_HIDEPID_HOLDER_SCRIPT = textwrap.dedent(
    """
    import os, sys, time
    from pathlib import Path
    from metaproc.io import orchestrator_lease as ol
    ol.acquire_lease(Path(sys.argv[1]))
    print("HELD", os.getpid(), flush=True)
    time.sleep(60)
    """
)

_HIDEPID_READER_SCRIPT = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from metaproc.errors import CLIError
    from metaproc.io import orchestrator_lease as ol
    from metaproc.io import process_liveness as pl
    holder, run_dir = int(sys.argv[1]), Path(sys.argv[2])
    os.setgroups([]); os.setgid(65534); os.setuid(65534)
    print("hidden" if not os.path.exists(f"/proc/{holder}") else "visible")
    print(pl.probe_local_pid(holder))
    print("alive" if ol.is_orchestrator_alive(run_dir) else "dead")
    try:
        ol.acquire_lease(run_dir)
        print("taken")
    except CLIError:
        print("refused")
    """
)

# In a private mount namespace, mount a procfs with hidepid=2 and a world-writable tmpfs,
# then run the holder as root and the reader as `nobody`, who cannot see the holder's /proc
# entry. The reader imports as root and drops privileges before it probes.
_HIDEPID_DRIVER = textwrap.dedent(
    """
    set -eu
    mount -t proc -o hidepid=2 proc /proc
    mount -t tmpfs -o mode=0777 tmpfs /mnt
    umask 000
    mkdir /mnt/run
    "$PY" -c "$HOLDER" /mnt/run > /mnt/holder.out &
    holder=$!
    for _ in $(seq 1 100); do grep -q HELD /mnt/holder.out 2>/dev/null && break; sleep 0.1; done
    chmod -R a+rwX /mnt/run
    "$PY" -c "$READER" "$(cut -d' ' -f2 /mnt/holder.out)" /mnt/run || status=$?
    kill "$holder"
    exit "${status:-0}"
    """
)


@linux_only
def test_reader_that_procfs_hides_the_holder_from_never_takes_a_live_lease() -> None:
    """Review F2, with a real ``hidepid=2`` procfs where this machine allows one."""
    if os.geteuid() != 0:
        pytest.skip("needs root to mount a procfs with hidepid=2 and to change user")
    prefix = _unshare_prefix("--mount", "--propagation", "private")
    if prefix is None or not Path("/mnt").is_dir():
        pytest.skip("unshare cannot create a mount namespace here")
    env = {
        **os.environ,
        "PY": sys.executable,
        "HOLDER": _HIDEPID_HOLDER_SCRIPT,
        "READER": _HIDEPID_READER_SCRIPT,
    }
    result = subprocess.run(
        [*prefix, "bash", "-c", _HIDEPID_DRIVER],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=env,
    )
    if result.returncode != 0 and "mount" in result.stderr:
        pytest.skip(f"cannot mount a procfs with hidepid=2 here: {result.stderr.strip()}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["hidden", "True", "alive", "refused"], result.stderr


_ZOMBIE_LEADER_SCRIPT = textwrap.dedent(
    """
    import ctypes, json, os, sys, threading
    from metaproc.io import process_liveness as pl

    def worker():
        sys.stdin.read()  # until the test closes stdin
        os._exit(0)

    threading.Thread(target=worker).start()
    ident = pl.current_process_identity()
    print(json.dumps(ident.__dict__), flush=True)
    ctypes.CDLL(None).pthread_exit(None)  # the main thread exits; the process runs on
    """
)


def _linux_stat_state(pid: int) -> tuple[str, int]:
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    fields = raw[raw.rfind(")") + 2 :].split()
    return fields[0], int(fields[17])


@linux_only
def test_zombie_thread_group_leader_with_live_threads_is_alive() -> None:
    """Review A2 (#141): strif's rule 6.3 keeps a zombie leader with live threads alive.

    State ``Z`` describes only the thread-group leader. When its main thread calls
    ``pthread_exit`` while another thread runs, the process still runs, so its lease,
    slot, or lock must not be reclaimed. Once the last thread exits, the zombie is dead.
    """
    import json  # noqa: PLC0415 -- only this test reads the child's identity

    child = subprocess.Popen(
        [sys.executable, "-c", _ZOMBIE_LEADER_SCRIPT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None and child.stdin is not None
        record = json.loads(child.stdout.readline())
        pid = record["pid"]
        deadline = time.monotonic() + 10
        while _linux_stat_state(pid) != ("Z", 2) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _linux_stat_state(pid) == ("Z", 2)

        assert pl.probe_local_pid(pid) is True
        assert is_local_pid_alive(pid, start_ticks=record["start_ticks"]) is True
        assert probe_process_liveness(**record) is True
        # The recorded start still identifies it: a reused PID is still told apart.
        assert pl.probe_local_pid(pid, start_ticks=record["start_ticks"] - 1) is False

        child.stdin.close()  # the last thread exits; the unreaped process is a zombie
        deadline = time.monotonic() + 10
        while _linux_stat_state(pid) != ("Z", 1) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _linux_stat_state(pid) == ("Z", 1)
        assert pl.probe_local_pid(pid) is False
        assert probe_process_liveness(**record) is False
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
