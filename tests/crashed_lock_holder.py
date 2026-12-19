"""Leave a directory lock held by a process that has exited, for reclaim tests.

A child process acquires the lock with strif and exits without releasing it, so the
lock record is strif's own and the tests never depend on its on-disk format.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_HOLD_AND_EXIT = """
import os
import sys

from strif import acquire_mkdir_lock

lock = acquire_mkdir_lock(sys.argv[1], timeout=0, make_parents=True)
sys.stdout.write(lock.token)
sys.stdout.flush()
os._exit(0)
"""


def crash_lock_holder(lock_path: Path) -> str:
    """Acquire *lock_path* in a child process that exits holding it; return its token.

    The child has been reaped when this returns, so its owner record names a process
    that is provably gone on this host.
    """
    result = subprocess.run(
        [sys.executable, "-c", _HOLD_AND_EXIT, str(lock_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    token = result.stdout.strip()
    assert token, f"crashed holder printed no token (stderr: {result.stderr!r})"
    assert lock_path.is_dir(), f"crashed holder left no lock at {lock_path}"
    return token
