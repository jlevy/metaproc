"""Tests for scoped process liveness checks (Linux PID namespace fail-closed and lazy ctypes)."""

from __future__ import annotations

import platform
import subprocess
import sys

import pytest

from metaproc.io import process_liveness as pl


def test_linux_unknown_pidns_on_both_sides_returns_none_without_probing_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Linux with require_pidns=True, two None pidns values return None and never probe PID."""
    probe_called = False

    def fail_if_probed(*_args: object, **_kwargs: object) -> bool:
        nonlocal probe_called
        probe_called = True
        raise AssertionError("probe_local_pid must not be called when Linux pidns is unknown")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(pl, "procfs_is_own_pidns", lambda: True)
    monkeypatch.setattr(pl, "local_boot_id", lambda: "boot-uuid-linux")
    monkeypatch.setattr(pl, "local_machine_id", lambda: None)
    monkeypatch.setattr(pl, "local_pidns", lambda: None)
    monkeypatch.setattr(pl, "probe_local_pid", fail_if_probed)

    assert (
        pl.probe_process_liveness(
            pid=2147483647,
            host=platform.node(),
            boot_id="boot-uuid-linux",
            pidns=None,
            create_time=1.0,
            require_host=True,
            require_boot_id=True,
            require_pidns=True,
        )
        is None
    )
    assert probe_called is False

    # Legacy v1 callers passing require_pidns=False still probe local PID.
    monkeypatch.setattr(pl, "probe_local_pid", lambda _pid, **_kw: False)
    assert (
        pl.probe_process_liveness(
            pid=2147483647,
            host=platform.node(),
            boot_id="boot-uuid-linux",
            pidns=None,
            create_time=1.0,
            require_host=True,
            require_boot_id=True,
            require_pidns=False,
        )
        is False
    )

    # Non-Linux platforms (no PID namespaces) preserve local PID probing when both pidns are None.
    monkeypatch.setattr(sys, "platform", "darwin")
    assert (
        pl.probe_process_liveness(
            pid=2147483647,
            host=platform.node(),
            boot_id="boot-uuid-linux",
            pidns=None,
            create_time=1.0,
            require_host=True,
            require_boot_id=True,
            require_pidns=True,
        )
        is False
    )


def test_process_liveness_imports_without_ctypes() -> None:
    """Importing process_liveness works even when ctypes/_ctypes is unavailable."""
    script = (
        "import builtins\n"
        "real_import = builtins.__import__\n"
        "def block_ctypes(name, *args, **kwargs):\n"
        "    if name == 'ctypes' or name.startswith('ctypes.') or name == '_ctypes':\n"
        "        raise ImportError('ctypes blocked')\n"
        "    return real_import(name, *args, **kwargs)\n"
        "builtins.__import__ = block_ctypes\n"
        "from metaproc.io import process_liveness as pl\n"
        "assert pl._detect_macos_boot_id() is None\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
