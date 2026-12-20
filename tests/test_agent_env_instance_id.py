"""Agents never inherit strif's instance id (security review B4).

An agent's tools can run in their own PID namespace (Claude Code's bubblewrap sandbox on
Linux). With this run's ``STRIF_LOCK_INSTANCE_ID`` they would judge its live locks and
host slots to be an earlier run's and take them.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
from strif import LOCK_INSTANCE_ID_ENV, acquire_mkdir_lock

from metaproc.adapters.base import AGENT_ENV_DROPPED, agent_seed_env
from metaproc.adapters.registry import ADAPTER_REGISTRY
from metaproc.dispatch.slot_coordinator import apply_slot_env
from metaproc.runpool.host_admission import HostAdmissionGate

_CONTENDER = """
import asyncio, sys
from pathlib import Path
from strif import LockTimeoutError, acquire_mkdir_lock
from metaproc.runpool.host_admission import HostAdmissionGate

root = Path(sys.argv[1])
gate = HostAdmissionGate(
    root_dir=root / "slots", limit=1, poll_interval_s=0.1, acquire_timeout_s=1.0
)
try:
    asyncio.run(gate.acquire(label="nested", pool_id="n"))
    print("slot taken")
except TimeoutError:
    print("slot refused")
try:
    acquire_mkdir_lock(root / "x.lock", timeout=1.0).release()
    print("lock taken")
except LockTimeoutError:
    print("lock refused")
"""


def test_the_seed_env_drops_the_instance_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, "pod-0")
    assert LOCK_INSTANCE_ID_ENV in AGENT_ENV_DROPPED
    assert LOCK_INSTANCE_ID_ENV not in agent_seed_env()
    for adapter_type, adapter in ADAPTER_REGISTRY.items():
        env = adapter.prepare_env(agent_seed_env(), {})
        assert LOCK_INSTANCE_ID_ENV not in env, adapter_type


def test_the_slot_env_drops_the_instance_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Credential probes and pool slots start from ``os.environ``, not the seed env."""
    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, "pod-0")
    env = apply_slot_env(dict(os.environ), scope_env={"A": "1"}, scrub_env={})
    assert LOCK_INSTANCE_ID_ENV not in env
    assert env["A"] == "1"


def _can_unshare_pid() -> bool:
    if sys.platform != "linux" or os.geteuid() != 0:
        return False
    try:
        probe = subprocess.run(
            ["unshare", "--pid", "--fork", "--mount-proc", "true"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return probe.returncode == 0


@pytest.mark.skipif(not _can_unshare_pid(), reason="needs root and unshare --pid on Linux")
@pytest.mark.parametrize("build", ["seed", "slot"])
def test_an_agent_in_its_own_pid_namespace_cannot_take_this_runs_slot_or_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: str
) -> None:
    """The reviewer's nested-namespace reproduction, with the env Metaproc builds."""
    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, "pod-0")
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, acquire_timeout_s=2.0)
    lease = asyncio.run(gate.acquire(label="parent", pool_id="p"))
    child = subprocess.Popen(["sleep", "600"])
    gate.record_child(lease, child_pid=child.pid, external_id=None, backend="local")
    lock = acquire_mkdir_lock(tmp_path / "x.lock", timeout=2.0)
    try:
        env = (
            agent_seed_env()
            if build == "seed"
            else apply_slot_env(dict(os.environ), scope_env={}, scrub_env={})
        )
        result = subprocess.run(
            [
                "unshare",
                "--pid",
                "--fork",
                "--mount-proc",
                sys.executable,
                "-c",
                _CONTENDER,
                str(tmp_path),
            ],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.split("\n")[:2] == ["slot refused", "lock refused"], result.stdout
    finally:
        lock.release()
        child.kill()
        child.wait()
        assert gate.release(lease)
