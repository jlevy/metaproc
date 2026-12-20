"""Verdict parity between strif's lock liveness rule and metaproc's lease and slot rule.

strif's ``mkdir_lock`` judges a lock's owner record by ``mkdir_lock/v1.0`` rule 6, and
:mod:`metaproc.io.process_liveness` judges orchestrator-lease and host-slot owners by the
same rule. Equal recorded fields do not give equal verdicts (review A3 on #141), so these
tests feed one owner record to both and assert one verdict.

strif has no public probe over an owner record yet (strif-3l22), so this module, and only
this module, calls its private ``strif.dir_lock._probe_owner_liveness``, and its private
``_resolve_instance_id`` to check that metaproc reads ``STRIF_LOCK_INSTANCE_ID`` by the
same rule. The records are strif's own: written by a real lock, then varied one field at
a time.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from strif import LOCK_INFO_FILE_NAME, LOCK_INSTANCE_ID_ENV, mkdir_lock
from strif import dir_lock as strif_dir_lock

from metaproc.io import process_liveness as pl
from metaproc.io.process_liveness import probe_process_liveness
from tests.crashed_lock_holder import crash_lock_holder

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the table covers the Linux and macOS form of the rule"
)

_LINUX = sys.platform.startswith("linux")
linux_only = pytest.mark.skipif(not _LINUX, reason="uses Linux /proc and namespaces")

Owner = dict[str, object]
Verdict = bool | None


def _text(owner: Owner, key: str) -> str | None:
    value = owner.get(key)
    return value if isinstance(value, str) else None


def _number(owner: Owner, key: str) -> float | None:
    value = owner.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


@pytest.fixture(autouse=True)
def _no_instance_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test without an instance id; the instance-id tests set their own."""
    monkeypatch.delenv(LOCK_INSTANCE_ID_ENV, raising=False)


def _verdicts(owner: Owner) -> tuple[Verdict, Verdict]:
    """Return (strif's lock verdict, metaproc's lease and slot verdict) for *owner*.

    Each reader's own instance id is the one ``STRIF_LOCK_INSTANCE_ID`` gives it.
    """
    reader_instance_id = strif_dir_lock._resolve_instance_id(None)  # pyright: ignore[reportPrivateUsage]
    lock_verdict = strif_dir_lock._probe_owner_liveness(  # pyright: ignore[reportPrivateUsage]
        dict(owner), instance_id=reader_instance_id
    )
    # The host-slot form: every scope field required, an earlier boot or run proves death.
    slot_verdict = probe_process_liveness(
        pid=owner.get("pid"),
        host=_text(owner, "host"),
        machine_id=_text(owner, "machine_id"),
        boot_id=_text(owner, "boot_id"),
        pidns=_text(owner, "pidns"),
        timens=_text(owner, "timens"),
        instance_id=_text(owner, "instance_id"),
        start_ticks=owner.get("start_ticks"),
        create_time=_number(owner, "create_time"),
    )
    return lock_verdict, slot_verdict


def _lock_owner(lock_path: Path) -> Owner:
    record = json.loads((lock_path / LOCK_INFO_FILE_NAME).read_text(encoding="utf-8"))
    owner = record["owner"]
    assert isinstance(owner, dict)
    return owner


@pytest.fixture
def own_owner(tmp_path: Path) -> Owner:
    """The owner record strif writes for this process."""
    lock_path = tmp_path / "own.lock"
    with mkdir_lock(lock_path):
        return _lock_owner(lock_path)


def _swapcase(value: str) -> str:
    return value.swapcase()


def _strip_hyphens(value: str) -> str:
    return value.replace("-", "")


def _braced(value: str) -> str:
    return f"{{{value}}}"


def _shift(key: str, delta: int) -> Callable[[Owner], Owner]:
    def vary(owner: Owner) -> Owner:
        value = owner.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            pytest.skip(f"this platform records no {key}")
        return {**owner, key: value + delta}

    return vary


def _set(**fields: object) -> Callable[[Owner], Owner]:
    return lambda owner: {**owner, **fields}


def _rewrite_boot(rewrite: Callable[[str], str]) -> Callable[[Owner], Owner]:
    def vary(owner: Owner) -> Owner:
        boot_id = _text(owner, "boot_id")
        if boot_id is None or not pl._is_exact_boot_id(boot_id):  # pyright: ignore[reportPrivateUsage]
            pytest.skip(f"no exact kernel boot id here: {boot_id!r}")
        rewritten = rewrite(boot_id)
        if rewritten == boot_id:
            pytest.skip("this boot id has no letters to change case")
        return {**owner, "boot_id": rewritten}

    return vary


def _linux_field(key: str, value: str) -> Callable[[Owner], Owner]:
    def vary(owner: Owner) -> Owner:
        if not _LINUX:
            pytest.skip(f"{key} is recorded only on Linux")
        return {**owner, key: value}

    return vary


@pytest.mark.parametrize(
    ("vary", "expected"),
    [
        pytest.param(lambda owner: owner, True, id="this-process"),
        pytest.param(_shift("start_ticks", -1), False, id="pid-reused-since-earlier-start"),
        pytest.param(_shift("start_ticks", 1), None, id="recorded-start-after-live-start"),
        pytest.param(_set(pid=0x8000_0000), None, id="pid-above-platform-maximum"),
        pytest.param(_set(host="parity-other-host"), None, id="other-host"),
        pytest.param(_set(machine_id="f" * 32), None, id="other-machine-id"),
        pytest.param(_set(machine_id=None), None, id="no-machine-id"),
        pytest.param(_linux_field("pidns", "pid:[4026539999]"), None, id="other-pid-namespace"),
        pytest.param(_linux_field("timens", "time:[4026539999]"), None, id="other-time-namespace"),
        pytest.param(_set(boot_id="boot:1700000000"), None, id="clock-derived-boot-id"),
        pytest.param(_rewrite_boot(_swapcase), None, id="this-boot-in-other-letter-case"),
        pytest.param(_rewrite_boot(_strip_hyphens), None, id="this-boot-without-hyphens"),
        pytest.param(_rewrite_boot(_braced), None, id="this-boot-in-braces"),
    ],
)
def test_records_of_this_process_get_one_verdict(
    own_owner: Owner, vary: Callable[[Owner], Owner], expected: Verdict
) -> None:
    assert _verdicts(vary(own_owner)) == (expected, expected)


def _canonical(uuid: str) -> str:
    """A boot id as this platform's kernel writes it: upper case on macOS, else lower."""
    return uuid.upper() if sys.platform == "darwin" else uuid


_HOST = "parity-host"
_MACHINE_ID = "0123456789abcdef0123456789abcdef"
_CURRENT_BOOT = _canonical("aaaaaaaa-1111-4222-8333-444444444444")
_EARLIER_BOOT = _canonical("bbbbbbbb-2222-4333-8444-555555555555")
_INITIAL_PIDNS = "pid:[4026531836]" if _LINUX else None
_CONTAINER_PIDNS = "pid:[4026532999]"


def _same_local_scope(
    monkeypatch: pytest.MonkeyPatch,
    *,
    host: str = _HOST,
    machine_id: str | None = _MACHINE_ID,
    boot_id: str = _CURRENT_BOOT,
    pidns: str | None = _INITIAL_PIDNS,
) -> None:
    """Give strif and metaproc the same local host, machine id, boot and PID namespace."""
    monkeypatch.setattr("platform.node", lambda: host)
    monkeypatch.setattr(strif_dir_lock, "_local_machine_id", lambda: machine_id)
    monkeypatch.setattr(pl, "local_machine_id", lambda: machine_id)
    monkeypatch.setattr(strif_dir_lock, "_local_boot_id", lambda: boot_id)
    monkeypatch.setattr(pl, "local_boot_id", lambda: boot_id)
    monkeypatch.setattr(strif_dir_lock, "_local_pidns", lambda **_kw: pidns)
    monkeypatch.setattr(pl, "local_pidns", lambda: pidns)


@pytest.mark.parametrize(
    ("scope", "record", "expected"),
    [
        pytest.param({}, {}, False, id="earlier-boot-of-this-machine"),
        pytest.param(
            {"pidns": _CONTAINER_PIDNS},
            {"pidns": _CONTAINER_PIDNS},
            None if _LINUX else False,
            id="earlier-boot-outside-the-initial-pid-namespace",
        ),
        pytest.param(
            {"host": "localhost"}, {"host": "localhost"}, None, id="earlier-boot-generic-host"
        ),
        pytest.param(
            {"host": "(none)"}, {"host": "(none)"}, None, id="earlier-boot-kernel-default-host"
        ),
        pytest.param({"host": ""}, {"host": ""}, None, id="earlier-boot-empty-host"),
        pytest.param(
            {"machine_id": None}, {"machine_id": None}, None, id="earlier-boot-no-machine-id"
        ),
        pytest.param(
            {}, {"boot_id": _EARLIER_BOOT.swapcase()}, None, id="earlier-boot-other-letter-case"
        ),
        pytest.param(
            {}, {"boot_id": _EARLIER_BOOT.replace("-", "")}, None, id="earlier-boot-no-hyphens"
        ),
        pytest.param({}, {"boot_id": f"{{{_EARLIER_BOOT}}}"}, None, id="earlier-boot-in-braces"),
        pytest.param(
            {}, {"boot_id": _CURRENT_BOOT.swapcase()}, None, id="this-boot-in-other-letter-case"
        ),
        pytest.param({}, {"boot_id": "boot:1700000000"}, None, id="clock-derived-boot-id"),
    ],
)
def test_earlier_boot_records_get_one_verdict(
    monkeypatch: pytest.MonkeyPatch,
    own_owner: Owner,
    scope: dict[str, str | None],
    record: Owner,
    expected: Verdict,
) -> None:
    """Rule 6.2: only an exact earlier boot of this machine, named specifically, is dead."""
    local = {"host": _HOST, "machine_id": _MACHINE_ID, "pidns": _INITIAL_PIDNS, **scope}
    _same_local_scope(
        monkeypatch, host=local["host"] or "", machine_id=local["machine_id"], pidns=local["pidns"]
    )
    owner = {**own_owner, **local, "boot_id": _EARLIER_BOOT, **record}
    assert _verdicts(owner) == (expected, expected)


def test_empty_host_name_in_this_boot_gets_one_verdict(
    monkeypatch: pytest.MonkeyPatch, own_owner: Owner
) -> None:
    """An empty node name is never a local scope, even when it is this machine's."""
    _same_local_scope(monkeypatch, host="", boot_id=_CURRENT_BOOT)
    owner = {**own_owner, "host": "", "machine_id": _MACHINE_ID, "boot_id": _CURRENT_BOOT}
    owner["pidns"] = _INITIAL_PIDNS
    assert _verdicts(owner) == (None, None)


_INSTANCE_ID = "web-0/agent"
_OTHER_INSTANCE_ID = "web-1/agent"
_OTHER_HOST: Owner = {"host": "parity-other-host", "machine_id": "f" * 32}
_RESTARTED_CONTAINER_PIDNS = "pid:[4026532888]"


def _started_earlier(owner: Owner) -> Owner:
    """The record of a process that held this PID before this one: the PID was reused."""
    ticks = owner.get("start_ticks")
    if isinstance(ticks, int) and not isinstance(ticks, bool):
        return {**owner, "start_ticks": ticks - 1}
    create_time = _number(owner, "create_time")
    if create_time is None:
        pytest.skip("this platform records no process start")
    return {**owner, "create_time": create_time - 5}


def _unchanged(owner: Owner) -> Owner:
    return owner


def _place(
    reader: dict[str, str | None],
    record: Owner,
    if_same_instance: Verdict,
    otherwise: Verdict,
    *,
    id: str,  # noqa: A002 -- pytest.param's name
    vary: Callable[[Owner], Owner] = _unchanged,
    linux: bool = False,
) -> object:
    marks = (linux_only,) if linux else ()
    return pytest.param(reader, record, vary, if_same_instance, otherwise, id=id, marks=marks)


@pytest.mark.parametrize(
    ("reader_instance_id", "record_instance_id"),
    [
        pytest.param(_INSTANCE_ID, _INSTANCE_ID, id="equal-ids"),
        pytest.param(_INSTANCE_ID, _OTHER_INSTANCE_ID, id="different-ids"),
        pytest.param(_INSTANCE_ID, None, id="no-recorded-id"),
        pytest.param(None, _INSTANCE_ID, id="no-reader-id"),
        pytest.param(None, None, id="no-ids"),
    ],
)
@pytest.mark.parametrize(
    ("reader", "record", "vary", "if_same_instance", "otherwise"),
    [
        _place({}, {}, True, True, id="this-process"),
        _place({}, _OTHER_HOST, True, None, id="this-boot-other-host-and-machine"),
        _place({}, {"host": ""}, True, None, id="this-boot-empty-host"),
        _place({}, _OTHER_HOST, False, None, vary=_started_earlier, id="other-host-pid-reused"),
        _place({}, {"boot_id": _EARLIER_BOOT}, False, False, id="earlier-boot-of-this-machine"),
        _place(
            {},
            {**_OTHER_HOST, "boot_id": _EARLIER_BOOT},
            False,
            None,
            id="earlier-boot-other-host-and-machine",
        ),
        _place(
            {"pidns": _CONTAINER_PIDNS},
            {"pidns": _CONTAINER_PIDNS, "boot_id": _EARLIER_BOOT},
            False,
            None,
            id="earlier-boot-in-a-container",
            linux=True,
        ),
        _place(
            {"pidns": _RESTARTED_CONTAINER_PIDNS},
            {"pidns": _CONTAINER_PIDNS},
            False,
            None,
            id="restarted-container-this-boot",
            linux=True,
        ),
        _place(
            {"pidns": None},
            {"boot_id": _EARLIER_BOOT},
            False,
            None,
            id="earlier-boot-reader-pidns-unknown",
            linux=True,
        ),
        _place({"pidns": None}, {}, None, None, id="this-boot-reader-pidns-unknown", linux=True),
        _place(
            {},
            {"pidns": None, "boot_id": _EARLIER_BOOT},
            False,
            None,
            id="earlier-boot-recorded-pidns-unknown",
            linux=True,
        ),
        _place({}, {"pidns": None}, None, None, id="this-boot-recorded-pidns-unknown", linux=True),
        _place(
            {},
            {"boot_id": _CURRENT_BOOT.swapcase()},
            None,
            None,
            id="this-boot-in-other-letter-case",
        ),
        _place(
            {},
            {**_OTHER_HOST, "boot_id": _EARLIER_BOOT.swapcase()},
            None,
            None,
            id="earlier-boot-in-other-letter-case",
        ),
        _place({}, {"boot_id": "boot:1700000000"}, None, None, id="clock-derived-boot-id"),
        _place(
            {}, {"timens": "time:[4026539999]"}, None, None, id="other-time-namespace", linux=True
        ),
    ],
)
def test_instance_id_records_get_one_verdict(
    monkeypatch: pytest.MonkeyPatch,
    own_owner: Owner,
    reader_instance_id: str | None,
    record_instance_id: str | None,
    reader: dict[str, str | None],
    record: Owner,
    vary: Callable[[Owner], Owner],
    if_same_instance: Verdict,
    otherwise: Verdict,
) -> None:
    """Rules 6.1 and 6.2 with instance ids (strif's Instance IDs).

    A record under the reader's own id is in scope by that id, without host name or
    machine id, and is dead when it names another exact boot id or another known PID
    namespace. Without that id on both sides, the rules without ids apply.
    """
    local = {"host": _HOST, "machine_id": _MACHINE_ID, "pidns": _INITIAL_PIDNS, **reader}
    _same_local_scope(
        monkeypatch, host=local["host"] or "", machine_id=local["machine_id"], pidns=local["pidns"]
    )
    if reader_instance_id is not None:
        monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, reader_instance_id)
    owner = vary(
        {
            **own_owner,
            "host": _HOST,
            "machine_id": _MACHINE_ID,
            "boot_id": _CURRENT_BOOT,
            "pidns": _INITIAL_PIDNS,
            "instance_id": record_instance_id,
            **record,
        }
    )
    same_instance = reader_instance_id is not None and reader_instance_id == record_instance_id
    expected = if_same_instance if same_instance else otherwise
    assert _verdicts(owner) == (expected, expected)


_INVALID = ValueError


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param("", None, id="empty-means-none"),
        pytest.param("web-0", "web-0", id="pod-name"),
        pytest.param("web-0/agent", "web-0/agent", id="pod-and-container"),
        pytest.param("nightly-2026-12-20", "nightly-2026-12-20", id="role-and-date"),
        pytest.param(" web-0 ", " web-0 ", id="recorded-as-given"),
        pytest.param("x" * 255, "x" * 255, id="255-code-points"),
        pytest.param("x" * 256, _INVALID, id="256-code-points"),
        pytest.param("\u540d\u524d", "\u540d\u524d", id="non-ascii"),
        pytest.param("web-0\u200b", "web-0\u200b", id="zero-width-space-is-not-blank"),
        pytest.param(" ", _INVALID, id="blank"),
        pytest.param("\u00a0\u3000", _INVALID, id="blank-unicode-spaces"),
        pytest.param("\t", _INVALID, id="tab"),
        pytest.param("web\n0", _INVALID, id="newline"),
        pytest.param("web\x7f", _INVALID, id="delete"),
        pytest.param("web\x85", _INVALID, id="c1-control"),
        pytest.param("web\u2028", _INVALID, id="line-separator"),
        pytest.param("web\u200e", _INVALID, id="bidi-mark"),
        pytest.param("web\u202e", _INVALID, id="bidi-override"),
        pytest.param("web\udcff", _INVALID, id="undecodable-byte"),
        pytest.param("$(POD_NAME)", _INVALID, id="unexpanded-kubernetes-reference"),
        pytest.param("${POD_NAME}", _INVALID, id="unexpanded-shell-reference"),
        pytest.param("web-$(POD_NAME)/agent", _INVALID, id="embedded-unexpanded-reference"),
        pytest.param("$(_POD9)", _INVALID, id="underscore-and-digit-reference"),
        pytest.param("$POD_NAME", "$POD_NAME", id="bare-dollar-name"),
        pytest.param("$(9POD)", "$(9POD)", id="not-a-variable-name"),
        pytest.param("$()", "$()", id="empty-reference"),
    ],
)
def test_instance_id_setting_is_read_by_one_rule(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: str | type[ValueError] | None
) -> None:
    """strif's lock and metaproc's leases and slots accept and refuse the same settings."""
    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, value)

    def outcome(read: Callable[[], str | None]) -> str | type[ValueError] | None:
        try:
            return read()
        except ValueError as exc:
            assert LOCK_INSTANCE_ID_ENV in str(exc)
            return ValueError

    strif_outcome = outcome(lambda: strif_dir_lock._resolve_instance_id(None))  # pyright: ignore[reportPrivateUsage]
    assert (strif_outcome, outcome(pl.local_instance_id)) == (expected, expected)


def test_holder_that_exited_gets_one_verdict(tmp_path: Path) -> None:
    lock_path = tmp_path / "crashed.lock"
    crash_lock_holder(lock_path)
    assert _verdicts(_lock_owner(lock_path)) == (False, False)


_ZOMBIE_LEADER_SCRIPT = textwrap.dedent(
    """
    import ctypes, os, sys, threading
    from strif import acquire_mkdir_lock

    def worker():
        sys.stdin.read()  # until the test closes stdin
        os._exit(0)

    acquire_mkdir_lock(sys.argv[1], timeout=0)
    threading.Thread(target=worker).start()
    print("HELD", flush=True)
    ctypes.CDLL(None).pthread_exit(None)  # the main thread exits; the process runs on
    """
)


def _linux_stat_state(pid: int) -> tuple[str, int]:
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    fields = raw[raw.rfind(")") + 2 :].split()
    return fields[0], int(fields[17])


def _wait_for_state(pid: int, state: tuple[str, int]) -> None:
    deadline = time.monotonic() + 10
    while _linux_stat_state(pid) != state and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _linux_stat_state(pid) == state


@linux_only
def test_zombie_leader_gets_one_verdict(tmp_path: Path) -> None:
    """Rule 6.3: a zombie leader with live threads is alive; with none left, dead."""
    lock_path = tmp_path / "zombie.lock"
    child = subprocess.Popen(
        [sys.executable, "-c", _ZOMBIE_LEADER_SCRIPT, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdin is not None and child.stdout is not None
        assert child.stdout.readline().strip() == "HELD"
        owner = _lock_owner(lock_path)
        assert owner["pid"] == child.pid
        _wait_for_state(child.pid, ("Z", 2))
        assert _verdicts(owner) == (True, True)

        child.stdin.close()  # the last thread exits; the unreaped process is a zombie
        _wait_for_state(child.pid, ("Z", 1))
        assert _verdicts(owner) == (False, False)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()


def _unshare_prefix(*flags: str) -> list[str] | None:
    """Return an ``unshare`` command prefix that works on this machine, or ``None``."""
    unshare = shutil.which("unshare")
    if unshare is None or not _LINUX:
        return None
    prefix = [unshare, *flags]
    try:
        probe = subprocess.run([*prefix, "true"], capture_output=True, check=False, timeout=30)
    except OSError:
        return None
    return prefix if probe.returncode == 0 else None


_HIDEPID_HOLDER_SCRIPT = textwrap.dedent(
    """
    import os, sys, time
    from strif import acquire_mkdir_lock
    acquire_mkdir_lock(sys.argv[1], timeout=0)
    print("HELD", os.getpid(), flush=True)
    time.sleep(60)
    """
)

_HIDEPID_READER_SCRIPT = textwrap.dedent(
    """
    import json, os, sys
    from pathlib import Path
    from strif import dir_lock
    from metaproc.io.process_liveness import probe_process_liveness
    holder, lock_path = int(sys.argv[1]), Path(sys.argv[2])
    os.setgroups([]); os.setgid(65534); os.setuid(65534)
    owner = json.loads((lock_path / "lock_info.json").read_text())["owner"]
    print("hidden" if not os.path.exists(f"/proc/{holder}") else "visible")
    print(dir_lock._probe_owner_liveness(owner, instance_id=None))
    print(
        probe_process_liveness(
            pid=owner["pid"], host=owner["host"], machine_id=owner["machine_id"],
            boot_id=owner["boot_id"], pidns=owner["pidns"], timens=owner["timens"],
            start_ticks=owner["start_ticks"], create_time=owner["create_time"],
        )
    )
    """
)

# In a private mount namespace, mount a procfs with hidepid=2 and a world-writable tmpfs,
# then run the holder as root and the reader as `nobody`, who cannot see the holder's /proc
# entry and gets EPERM from kill(pid, 0). The reader imports as root and drops privileges
# before it probes.
_HIDEPID_DRIVER = textwrap.dedent(
    """
    set -eu
    mount -t proc -o hidepid=2 proc /proc
    mount -t tmpfs -o mode=0777 tmpfs /mnt
    umask 000
    "$PY" -c "$HOLDER" /mnt/held.lock > /mnt/holder.out &
    holder=$!
    for _ in $(seq 1 100); do grep -q HELD /mnt/holder.out 2>/dev/null && break; sleep 0.1; done
    chmod -R a+rwX /mnt/held.lock
    "$PY" -c "$READER" "$(cut -d' ' -f2 /mnt/holder.out)" /mnt/held.lock || status=$?
    kill "$holder"
    exit "${status:-0}"
    """
)


@linux_only
def test_holder_hidden_by_procfs_gets_one_verdict() -> None:
    """Rule 6.3: a PID that ``hidepid`` hides but ``kill`` reports as EPERM is alive."""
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
    assert result.stdout.split() == ["hidden", "True", "True"], result.stderr
