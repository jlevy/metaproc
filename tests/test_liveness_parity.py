"""Verdict parity between strif's lock liveness rule and metaproc's lease and slot rule.

strif's ``mkdir_lock`` judges a lock's owner record by ``mkdir_lock/v1.0`` rule 6, and
:mod:`metaproc.io.process_liveness` judges orchestrator-lease and host-slot owners by the
same rule. Equal recorded fields do not give equal verdicts (review A3 on #141), so these
tests feed one owner record to both and assert one verdict.

strif has no public probe over an owner record yet (strif-3l22), so this module, and only
this module, calls its private ``strif.dir_lock._probe_owner_liveness``. The records are
strif's own: written by a real lock, then varied one field at a time.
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
from strif import LOCK_INFO_FILE_NAME, mkdir_lock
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


def _verdicts(owner: Owner) -> tuple[Verdict, Verdict]:
    """Return (strif's lock verdict, metaproc's lease and slot verdict) for *owner*."""
    lock_verdict = strif_dir_lock._probe_owner_liveness(dict(owner))  # pyright: ignore[reportPrivateUsage]
    # The host-slot form: every scope field required, an earlier boot proves death.
    slot_verdict = probe_process_liveness(
        pid=owner.get("pid"),
        host=_text(owner, "host"),
        machine_id=_text(owner, "machine_id"),
        boot_id=_text(owner, "boot_id"),
        pidns=_text(owner, "pidns"),
        timens=_text(owner, "timens"),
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
    print(dir_lock._probe_owner_liveness(owner))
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
