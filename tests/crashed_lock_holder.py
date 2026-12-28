"""Helper subprocess that acquires an xflock directory lock and crashes without releasing."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from xflock import acquire_xflock


def main() -> None:
    lock_path = Path(sys.argv[1])
    acquire_xflock(lock_path, timeout=5.0, make_parents=True)
    os._exit(0)


if __name__ == "__main__":
    main()
