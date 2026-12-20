"""An invalid instance id stops writers but not read-only commands (follow-up review C2)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
from strif import LOCK_INSTANCE_ID_ENV

from metaproc.io.orchestrator_lease import acquire_lease, release_lease
from metaproc.io.process_liveness import current_process_identity
from metaproc.runpool.host_admission import HostAdmissionGate


def _metaproc(args: list[str], *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "metaproc", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize("invalid", [" ", "$(POD_NAME)"])
def test_read_only_commands_warn_once_and_judge_as_if_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, "pod-0")
    run_dir = tmp_path / "runs" / "r1"
    run_dir.mkdir(parents=True)
    acquire_lease(run_dir)
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, acquire_timeout_s=2.0)
    lease = asyncio.run(gate.acquire(label="parent", pool_id="p"))
    try:
        env = {**os.environ, LOCK_INSTANCE_ID_ENV: invalid}
        commands = [
            ["status", str(run_dir)],
            ["pulse", str(run_dir)],
            ["pool", "host-slots", "--root-dir", str(tmp_path / "slots")],
        ]
        for args in commands:
            result = _metaproc(args, env=env)
            assert "Traceback" not in result.stderr, (args, result.stderr)
            assert result.stderr.count(f"invalid ${LOCK_INSTANCE_ID_ENV}") == 1, (
                args,
                result.stderr,
            )
            assert "as if it were unset" in result.stderr
            # The records carry this process's identity, so judged without the id they
            # are still alive here.
            assert result.returncode == 0, (args, result.stdout, result.stderr)
        slots = _metaproc(
            ["pool", "host-slots", "--root-dir", str(tmp_path / "slots"), "--json"], env=env
        )
        assert '"alive"' in slots.stdout, slots.stdout
    finally:
        assert gate.release(lease)
        release_lease(run_dir)


def test_writers_still_refuse_an_invalid_instance_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(LOCK_INSTANCE_ID_ENV, " ")
    with pytest.raises(ValueError, match="must not be blank"):
        current_process_identity()
    run_dir = tmp_path / "r1"
    run_dir.mkdir()
    with pytest.raises(ValueError, match="must not be blank"):
        acquire_lease(run_dir)
    assert not (run_dir / ".state" / "orchestrator-lease.yaml").exists()
    gate = HostAdmissionGate(root_dir=tmp_path / "slots", limit=1, acquire_timeout_s=1.0)
    with pytest.raises(ValueError, match="must not be blank"):
        asyncio.run(gate.acquire(label="x", pool_id="p"))
