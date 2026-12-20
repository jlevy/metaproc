"""The documented recovery block for a stuck strif lock (Review D, D1, D2 and D5).

The architecture doc and the operator reference each give the same bash block for
releasing a lock whose holder cannot be proven dead. These tests extract it from both
docs and run it in a real bash, with a stand-in `uv` that runs the block's Python under
this interpreter (which has strif installed) instead of resolving `strif==4.0.0rc1`:

- B1: a token that whoever wrote the lock's directory chose runs nothing.
- D1: the block releases with the token the operator checked, so a lock that changed
  hands after that check keeps its successor.
- D2: files planted in the working directory (`json.py`, `strif.py`, and uv's
  `uv.toml` and `.python-version`) never run.
- E1: a `.venv` planted in the working directory runs whatever uv's flags, so only the
  block's `cd ~` keeps it from running.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import strif

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="the recovery block is a POSIX shell block",
)

DOCS_DIR = Path(__file__).resolve().parents[1] / "src" / "metaproc" / "docs"
DOCS = ("arch-file-io-utilities.md", "metaproc-operator-reference.md")
BASH_BLOCK = re.compile(r"^```bash\n(.*?)^```", re.MULTILINE | re.DOTALL)
LOCK_LINE = "LOCK='<absolute lock path>'"
TOKEN_LINE = "TOKEN='<holder_token from the timeout message>'"
READ_TOKEN_PREFIX = "# TOKEN=$("

# Review B's payload tokens, each written into the record by whoever can write the
# lock's directory. `{marker}` is replaced with a file that appears only if one runs.
PAYLOADS = {
    "python": "20261220T000000Z-000001-abc' + str(__import__('os').system('id > {marker}')) + '",
    "shell": "20261220T000000Z-000001-abc$(id > {marker})",
}
PLANTED_MODULE = "import pathlib\npathlib.Path({marker!r}).write_text('ran')\n"

UV_SHIM = """#!/bin/sh
printf '%s\\n' "$@" > "$UV_ARGS_FILE"
while [ "$#" -gt 0 ] && [ "$1" != python ]; do shift; done
shift
exec "$REAL_PYTHON" "$@"
"""
PYTHON3_SHIM = '#!/bin/sh\nexec "$REAL_PYTHON" "$@"\n'


def _recovery_block(doc: str) -> str:
    text = (DOCS_DIR / doc).read_text(encoding="utf-8")
    blocks = [b for b in BASH_BLOCK.findall(text) if "release_mkdir_lock" in b]
    assert len(blocks) == 1, f"{doc} must hold exactly one recovery block"
    return blocks[0]


@pytest.fixture(scope="module")
def block() -> str:
    return _recovery_block(DOCS[0])


def test_both_docs_give_the_same_recovery_block() -> None:
    assert _recovery_block(DOCS[0]) == _recovery_block(DOCS[1])


def test_the_block_takes_the_token_before_the_check_and_isolates_both_pythons(
    block: str,
) -> None:
    lines = block.splitlines()
    assert lines[0].startswith("cd ~ ")
    assert LOCK_LINE in lines
    assert TOKEN_LINE in lines
    # The only line that reads the record is commented out, ahead of the check, so
    # nothing re-reads the token when the lock is released (D1).
    reads = [line for line in lines if "lock_info.json" in line]
    assert len(reads) == 1 and reads[0].startswith(READ_TOKEN_PREFIX)
    assert "python3 -I -c" in reads[0]
    check = next(i for i, line in enumerate(lines) if line.startswith("# Confirm"))
    assert lines.index(TOKEN_LINE) < check and lines.index(reads[0]) < check
    release = next(i for i, line in enumerate(lines) if line.startswith("uv run "))
    assert check < release
    # uv reads no configuration from the working directory, and Python imports nothing
    # from it (D2).
    uv_args = _uv_args(block)
    assert "--no-config" in uv_args and "--no-project" in uv_args
    assert re.search(r" python -I -c ", lines[release])


def _uv_args(block: str) -> list[str]:
    """The arguments the block passes to `uv`, up to and including `python`."""
    command = block[block.index("uv run ") :].replace("\\\n", " ")
    words = shlex.split(command)
    return words[1 : words.index("python") + 1]


def _script(block: str, lock: Path, *, token: str | None, cd_home: bool = True) -> str:
    """The block with the operator's values filled in.

    With ``token=None`` the operator has no timeout message and uncomments the line that
    reads the token from the record instead. ``cd_home=False`` drops the first line, as
    an operator who runs the block from the lock's directory would.
    """
    out: list[str] = []
    for line in block.splitlines():
        if line == LOCK_LINE:
            line = f"LOCK={shlex.quote(str(lock))}"
        elif line == TOKEN_LINE:
            if token is None:
                continue
            line = f"TOKEN={shlex.quote(token)}"
        elif line.startswith(READ_TOKEN_PREFIX) and token is None:
            line = line.removeprefix("# ")
        elif line.startswith("cd ~") and not cd_home:
            continue
        out.append(line)
    return "\n".join(out) + "\n"


class Operator:
    """Runs the block in bash with a private home and stand-ins for `uv` and `python3`."""

    def __init__(self, root: Path) -> None:
        self.home = root / "home"
        self.home.mkdir(mode=0o700, parents=True)
        self.bin = root / "bin"
        self.bin.mkdir()
        for name, text in (("uv", UV_SHIM), ("python3", PYTHON3_SHIM)):
            path = self.bin / name
            path.write_text(text)
            path.chmod(0o755)
        self.uv_args_file = root / "uv-args"

    def run(self, script: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "HOME": str(self.home),
            "REAL_PYTHON": sys.executable,
            "UV_ARGS_FILE": str(self.uv_args_file),
            "LC_ALL": "C.UTF-8",
        }
        return subprocess.run(
            ["bash", "-c", script],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )


@pytest.fixture
def operator(tmp_path: Path) -> Operator:
    return Operator(tmp_path / "operator")


@pytest.fixture
def shared(tmp_path: Path) -> Path:
    """A lock location that others can write, as on a shared lock directory."""
    path = tmp_path / "shared"
    path.mkdir()
    return path


def _plant_record(lock: Path, token: str) -> None:
    lock.mkdir()
    record = {
        "format": "mkdir_lock/v1.0",
        "lock_name": lock.name,
        "owner": {
            "boot_id": "a8ed81aa-a78c-4654-bfa6-25b5eb3830f1",
            "create_time": 1797775770.51,
            "host": "othervm",
            "instance_id": None,
            "machine_id": "dd53477d02a3fdf4a1d557d7049c638e",
            "pid": 4242,
            "pidns": "pid:[4026531836]",
            "start_ticks": 1763251,
            "timens": "time:[4026531834]",
        },
        "token": token,
    }
    (lock / "lock_info.json").write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.parametrize("pasted", [True, False], ids=["pasted token", "token read from record"])
def test_the_block_releases_a_lock_with_its_token(
    block: str, operator: Operator, shared: Path, pasted: bool
) -> None:
    lock = shared / "stuck.lock"
    held = strif.acquire_mkdir_lock(lock, timeout=5)
    result = operator.run(_script(block, lock, token=held.token if pasted else None), shared)
    assert (result.returncode, result.stdout.strip()) == (0, "True"), result.stderr
    assert not lock.exists()
    assert held.release() is False


@pytest.mark.parametrize("payload", sorted(PAYLOADS))
@pytest.mark.parametrize("pasted", [True, False], ids=["pasted token", "token read from record"])
def test_a_token_chosen_by_whoever_wrote_the_record_runs_nothing(
    block: str, operator: Operator, shared: Path, tmp_path: Path, payload: str, pasted: bool
) -> None:
    """Review B1: neither payload runs, whether pasted or read from the record."""
    marker = tmp_path / "pwned"
    token = PAYLOADS[payload].format(marker=marker)
    lock = shared / "stuck.lock"
    _plant_record(lock, token)
    result = operator.run(_script(block, lock, token=token if pasted else None), shared)
    assert result.returncode != 0
    assert "invalid lock token" in result.stderr
    assert not marker.exists()
    assert (lock / "lock_info.json").is_file()


def test_a_lock_that_changed_hands_after_the_check_keeps_its_successor(
    block: str, operator: Operator, shared: Path
) -> None:
    """Review D1: the token the operator checked releases nothing once it is stale."""
    lock = shared / "stuck.lock"
    first = strif.acquire_mkdir_lock(lock, timeout=5)
    checked = first.token
    assert first.release() is True
    successor = strif.acquire_mkdir_lock(lock, timeout=5)
    try:
        result = operator.run(_script(block, lock, token=checked), shared)
        assert (result.returncode, result.stdout.strip()) == (0, "False"), result.stderr
        record = json.loads((lock / "lock_info.json").read_text(encoding="utf-8"))
        assert record["token"] == successor.token
    finally:
        assert successor.release() is True


@pytest.mark.parametrize("cd_home", [True, False], ids=["as documented", "run from the lock dir"])
def test_modules_planted_beside_the_lock_never_run(
    block: str, operator: Operator, shared: Path, tmp_path: Path, cd_home: bool
) -> None:
    """Review D2: `json.py` and `strif.py` in the working directory are not imported.

    This plants only modules. The stand-in uv looks for no interpreter, so a planted
    `.venv` is covered by the real-uv test below instead.
    """
    markers = {name: tmp_path / f"{name}-ran" for name in ("json", "strif")}
    for name, marker in markers.items():
        (shared / f"{name}.py").write_text(PLANTED_MODULE.format(marker=str(marker)))
    lock = shared / "stuck.lock"
    held = strif.acquire_mkdir_lock(lock, timeout=5)
    result = operator.run(_script(block, lock, token=None, cd_home=cd_home), shared)
    assert (result.returncode, result.stdout.strip()) == (0, "True"), result.stderr
    assert [name for name, marker in markers.items() if marker.exists()] == []
    assert held.release() is False
    # The stand-in received the block's own uv arguments.
    passed = operator.uv_args_file.read_text().splitlines()
    assert passed[: passed.index("python") + 1] == _uv_args(block)


def _real_uv() -> str:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("needs uv on PATH")
    return uv


@pytest.mark.parametrize("documented", [True, False], ids=["block's flags", "without --no-config"])
def test_uv_reads_no_python_version_from_the_working_directory(
    block: str, tmp_path: Path, shared: Path, documented: bool
) -> None:
    """Review D2: uv never runs an interpreter that `.python-version` names.

    The block's own uv flags, minus `--with` (which needs the network), run against a
    `.python-version` that names a planted interpreter. The control without
    `--no-config` shows that uv would run it.
    """
    marker = tmp_path / "interpreter-ran"
    planted = shared / "python"
    real = Path(sys.executable).resolve()
    planted.write_text(f'#!/bin/sh\ntouch {shlex.quote(str(marker))}\nexec {real} "$@"\n')
    planted.chmod(0o755)
    (shared / ".python-version").write_text(f"{planted}\n")
    result = _run_real_uv(block, tmp_path, shared, documented=documented)
    assert (result.returncode, result.stdout.strip()) == (0, "ran"), result.stderr
    assert marker.exists() is not documented


@pytest.mark.parametrize("documented", [True, False], ids=["block's flags", "without --no-config"])
def test_uv_reads_no_uv_toml_from_the_working_directory(
    block: str, tmp_path: Path, shared: Path, documented: bool
) -> None:
    """Review D2: uv never reads a `uv.toml` planted in the working directory.

    A malformed `uv.toml` shows whether uv reads it: the control fails on it.
    """
    (shared / "uv.toml").write_text("[[[\n")
    result = _run_real_uv(block, tmp_path, shared, documented=documented)
    if documented:
        assert (result.returncode, result.stdout.strip()) == (0, "ran"), result.stderr
    else:
        assert result.returncode != 0 and "uv.toml" in result.stderr


@pytest.mark.parametrize("cd_home", [True, False], ids=["as documented", "run from the lock dir"])
def test_uv_runs_a_venv_beside_the_lock_unless_the_block_leaves_for_home(
    block: str, tmp_path: Path, shared: Path, cd_home: bool
) -> None:
    """Review E1: uv runs a `.venv/bin/python` in the working directory, whatever its flags.

    uv runs that interpreter to query it, and `python -I` is only an argument the planted
    program can ignore. The block's first line, `cd ~`, is what keeps it from running;
    the control without it shows that it would.
    """
    marker = tmp_path / "venv-ran"
    real = Path(sys.executable).resolve()
    venv = shared / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text(f"home = {real.parent}\n")
    planted = venv / "bin" / "python"
    planted.write_text(f'#!/bin/sh\ntouch {shlex.quote(str(marker))}\nexec {real} "$@"\n')
    planted.chmod(0o755)
    first_line = block.splitlines()[0] if cd_home else None
    result = _run_real_uv(block, tmp_path, shared, documented=True, first_line=first_line)
    assert (result.returncode, result.stdout.strip()) == (0, "ran"), result.stderr
    assert marker.exists() is not cd_home


def _run_real_uv(
    block: str,
    tmp_path: Path,
    cwd: Path,
    *,
    documented: bool,
    first_line: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the block's uv command with real uv, from *cwd*, after *first_line* if given."""
    uv = _real_uv()
    args = _uv_args(block)
    with_index = args.index("--with")
    args = [*args[:with_index], *args[with_index + 2 :]]
    if not documented:
        args.remove("--no-config")
    args.insert(-1, "--offline")
    bin_dir = tmp_path / "uv-bin"
    bin_dir.mkdir(exist_ok=True)
    python3 = bin_dir / "python3"
    if not python3.exists():
        python3.symlink_to(Path(sys.executable).resolve())
    home = tmp_path / "uv-home"
    home.mkdir(exist_ok=True)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": str(home),
        "UV_PYTHON_DOWNLOADS": "never",
        "LC_ALL": "C.UTF-8",
    }
    command = [uv, *args, "-c", "print('ran')"]
    if first_line is not None:
        command = ["bash", "-c", f"{first_line}\nexec {shlex.join(command)}\n"]
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
