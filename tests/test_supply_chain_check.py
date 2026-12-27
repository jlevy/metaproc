"""Contracts for supply-chain policy checks and the toolchain bootstrap script.

The guard lets the pinned `UV_VERSION` sit anywhere inside `uv.toml`'s
`required-version` range rather than forcing it onto the floor, so the comparison has to
be a real specifier check that fails closed on malformed inputs. These tests also pin
workflow `setup-uv` cross-checks and `devtools/ensure-toolchain.sh` version/checksum
enforcement.
"""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

from devtools.check_supply_chain import (
    ROOT,
    _check_toolchain_bootstrap,
    _check_uv,
    _check_workflows,
    _satisfies,
    _version_key,
    verify_supply_chain,
)

UV_RANGE = ">=0.13.10,<0.14"
VALID_SHA256 = "bf65ac1a0af10f92c522d91ac096c7c0a39657647b155577e7836c2cbbb4526c"
VALID_ACTION_SHA = "c771a70e6277c0a99b617c7a806ffedaca235ff9"


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("0.13.10", True),  # on the floor and pinned by this repository
        ("0.13.15", True),  # newer patch inside the line
        ("0.13.99", True),  # still inside the line
        ("0.13.9", False),  # below floor (admits GHSA-vjvj-3m3f-fgmm / emSign roots)
        ("0.13.0", False),  # below floor (admits GHSA-hq85-5cpj-mr62)
        ("0.14.0", False),  # the upper bound is exclusive
        ("0.14", False),
        ("0.12.3", False),  # the previous pin no longer satisfies the range
        ("1.0.0", False),
    ],
)
def test_uv_range_admits_only_the_pinned_line(version: str, expected: bool) -> None:
    assert _satisfies(version, UV_RANGE) is expected


def test_shorter_version_is_padded_not_treated_as_lower() -> None:
    """Version 0.12 satisfies >=0.12.0; unpadded tuple comparison reports the reverse."""
    assert _satisfies("0.12", ">=0.12.0") is True


def test_bare_floor_specifier_still_supported() -> None:
    """The single-clause form this file used before the range was adopted."""
    assert _satisfies("0.11.26", ">=0.11.26") is True
    assert _satisfies("0.11.25", ">=0.11.26") is False


def test_every_clause_must_hold() -> None:
    assert _satisfies("0.12.5", ">=0.12.0,<0.13,!=0.12.5") is False


def test_unparsable_clause_fails_closed() -> None:
    """An unreadable specifier must fail the gate rather than silently pass it."""
    assert _satisfies("0.12.3", "~=0.12.0") is False


@pytest.mark.parametrize(
    ("version", "specifier"),
    [
        ("0.13.10", ""),
        ("0.13.10", "   "),
        ("0.13.10", ","),
        ("0.13.10", ">=0.13.10,"),
        ("0.13.10", ",<0.14"),
        ("0.13.10", ">=nonsense"),
        ("latest", "<0.14"),
        ("", "<0.14"),
        ("0.13.10a1", ">=0.13.10,<0.14"),
        ("0.13.10", ">=0.13.0 trailing_garbage"),
        ("0.13.10 trailing", ">=0.13.0,<0.14"),
    ],
)
def test_satisfies_fails_closed_on_malformed_inputs(version: str, specifier: str) -> None:
    assert _satisfies(version, specifier) is False


def test_version_key_ignores_prerelease_suffix() -> None:
    assert _version_key("0.12.3rc1") == (0, 12, 3)
    assert _version_key("nonsense") == ()


def _write_minimal_repo(root: Path) -> None:
    """Create the smallest file tree that satisfies uv, bootstrap, and workflow checks."""
    (root / "uv.toml").write_text(
        dedent("""
            required-version = ">=0.13.10,<0.14"
            exclude-newer = "14 days"
            no-build = true
        """).strip()
        + "\n",
        encoding="utf-8",
    )
    (root / ".python-version").write_text("3.14\n", encoding="utf-8")
    (root / ".node-version").write_text("24.19.0\n", encoding="utf-8")

    devtools_dir = root / "devtools"
    devtools_dir.mkdir(parents=True, exist_ok=True)
    (devtools_dir / "ensure-toolchain.sh").write_text(
        dedent(f"""
            #!/bin/bash
            NODE_VERSION="24.19.0"
            UV_VERSION="0.13.10"
            uv_checksum_for() {{
                case "$1" in
                    x86_64-unknown-linux-gnu) echo "{VALID_SHA256}" ;;
                    *) echo "" ;;
                esac
            }}
        """).strip()
        + "\n",
        encoding="utf-8",
    )

    hook_json = (
        dedent("""
            {
              "hooks": {
                "SessionStart": [
                  {
                    "matcher": "",
                    "hooks": [
                      {"type": "command", "command": "bash devtools/ensure-toolchain.sh"}
                    ]
                  }
                ]
              }
            }
        """).strip()
        + "\n"
    )
    for rel in (".claude/settings.json", ".codex/hooks.json"):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(hook_json, encoding="utf-8")

    wf_dir = root / ".github" / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "ci.yml").write_text(
        dedent(f"""
            name: CI
            on:
              pull_request:
            jobs:
              lint:
                runs-on: ubuntu-latest
                steps:
                  - uses: astral-sh/setup-uv@{VALID_ACTION_SHA}
                    with:
                      version: "0.13.10"
                      checksum: "{VALID_SHA256}"
                  - run: |
                      # uses: unpinned/action@v1 inside a script must be ignored
                      echo ok
        """).strip()
        + "\n",
        encoding="utf-8",
    )
    (wf_dir / "publish.yml").write_text(
        dedent(f"""
            name: Publish
            on:
              release:
                types: [published]
            jobs:
              build-and-publish:
                runs-on: ubuntu-latest
                environment: pypi
                permissions:
                  id-token: write
                  contents: read
                steps:
                  - uses: astral-sh/setup-uv@{VALID_ACTION_SHA}
                    with:
                      version: "0.13.10"
                      checksum: "{VALID_SHA256}"
                  - run: uv --config-file uv.toml publish --trusted-publishing always
        """).strip()
        + "\n",
        encoding="utf-8",
    )


def test_real_repository_passes_supply_chain_checks() -> None:
    verify_supply_chain(ROOT)


def test_check_uv_fails_closed_on_missing_settings(tmp_path: Path) -> None:
    _write_minimal_repo(tmp_path)
    errors: list[str] = []
    _check_uv(tmp_path, errors)
    assert errors == []

    (tmp_path / "uv.toml").write_text('exclude-newer = "14 days"\n', encoding="utf-8")
    (tmp_path / ".python-version").unlink()
    errors = []
    _check_uv(tmp_path, errors)
    assert any("required-version" in err for err in errors)
    assert any("no-build" in err for err in errors)
    assert any(".python-version" in err for err in errors)


def test_check_toolchain_bootstrap_fails_closed_when_required_version_missing(
    tmp_path: Path,
) -> None:
    _write_minimal_repo(tmp_path)
    errors: list[str] = []
    _check_toolchain_bootstrap(tmp_path, errors)
    assert errors == []

    (tmp_path / "uv.toml").write_text(
        'exclude-newer = "14 days"\nno-build = true\n',
        encoding="utf-8",
    )
    errors = []
    _check_toolchain_bootstrap(tmp_path, errors)
    assert any("required-version" in err for err in errors)

    (tmp_path / "uv.toml").write_text(
        'required-version = ""\nexclude-newer = "14 days"\nno-build = true\n',
        encoding="utf-8",
    )
    errors = []
    _check_toolchain_bootstrap(tmp_path, errors)
    assert any("required-version" in err for err in errors)


def test_check_workflows_enforces_setup_uv_version_and_checksum(tmp_path: Path) -> None:
    _write_minimal_repo(tmp_path)
    errors: list[str] = []
    _check_workflows(tmp_path, errors)
    assert errors == []

    ci_path = tmp_path / ".github" / "workflows" / "ci.yml"
    publish_path = tmp_path / ".github" / "workflows" / "publish.yml"
    orig_ci = ci_path.read_text(encoding="utf-8")
    orig_publish = publish_path.read_text(encoding="utf-8")

    # Wrong version in publish.yml must fail the gate.
    publish_path.write_text(orig_publish.replace("0.13.10", "0.12.3"), encoding="utf-8")
    errors = []
    _check_workflows(tmp_path, errors)
    assert any("publish.yml" in err and "version" in err for err in errors)
    publish_path.write_text(orig_publish, encoding="utf-8")

    # Missing checksum in ci.yml must fail the gate (setup-uv v9 silently skips without it).
    ci_path.write_text(
        orig_ci.replace(f'checksum: "{VALID_SHA256}"', "# checksum omitted"),
        encoding="utf-8",
    )
    errors = []
    _check_workflows(tmp_path, errors)
    assert any("ci.yml" in err and "checksum" in err for err in errors)

    # Wrong checksum in ci.yml must fail the gate.
    ci_path.write_text(
        orig_ci.replace(VALID_SHA256, "0" * 64),
        encoding="utf-8",
    )
    errors = []
    _check_workflows(tmp_path, errors)
    assert any("ci.yml" in err and "checksum" in err for err in errors)

    # Zero setup-uv steps in ci.yml must not pass vacuously.
    ci_path.write_text(
        dedent("""
            name: CI
            on:
              pull_request:
            jobs:
              lint:
                runs-on: ubuntu-latest
                steps:
                  - run: echo hello
        """).strip()
        + "\n",
        encoding="utf-8",
    )
    errors = []
    _check_workflows(tmp_path, errors)
    assert any("ci.yml" in err and "setup-uv" in err for err in errors)


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _run_toolchain_script(
    tmp_path: Path,
    *,
    uv_version_line: str,
    curl_body: str,
    script_path: Path = ROOT / "devtools" / "ensure-toolchain.sh",
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir(parents=True, exist_ok=True)
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    curl_log = tmp_path / "curl.args"

    _write_executable(stub_bin / "node", "#!/bin/sh\necho v24.19.0\n")
    _write_executable(stub_bin / "uv", f"#!/bin/sh\necho '{uv_version_line}'\n")
    _write_executable(stub_bin / "curl", curl_body.format(curl_log=curl_log))

    env = {
        "HOME": str(home_dir),
        "TMPDIR": str(tmp_dir),
        "PATH": f"{stub_bin}:/usr/bin:/bin",
        "LC_ALL": "C",
    }
    result = subprocess.run(
        ["/bin/bash", str(script_path)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return result, curl_log, tmp_dir


@pytest.mark.parametrize(
    ("uv_version_line", "should_accept"),
    [
        ("uv 0.13.10 (e3e7c1eac 2026-11-24)", True),
        ("uv 0.13.15 (fake 2026-12-12)", True),
        ("uv 0.14.0 (fake 2026-12-17)", False),
        ("uv 0.13.9 (fake)", False),
        ("uv 0.13.0a1 (fake)", False),
        ("uv 0.13.10rc1 (fake)", False),
        ("uv broken-wrapper", False),
    ],
)
def test_ensure_toolchain_uv_version_gate(
    tmp_path: Path, uv_version_line: str, should_accept: bool
) -> None:
    curl_body = "#!/bin/sh\nprintf '%s\\n' \"$@\" > '{curl_log}'\nexit 22\n"
    result, curl_log, tmp_dir = _run_toolchain_script(
        tmp_path,
        uv_version_line=uv_version_line,
        curl_body=curl_body,
    )
    assert result.returncode == 0
    assert list(tmp_dir.iterdir()) == []
    if should_accept:
        assert not curl_log.exists()
        assert "satisfies the >=0.13.10,<0.14 requirement" in result.stdout
    else:
        assert curl_log.exists()
        args = curl_log.read_text(encoding="utf-8").splitlines()
        assert "--proto" in args
        assert "=https" in args
        assert "--tlsv1.2" in args
        assert "--max-time" in args
        assert "does not satisfy the >=0.13.10,<0.14 requirement" in result.stdout


def test_ensure_toolchain_parses_reordered_uv_specifier(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "devtools").mkdir(parents=True)
    shutil.copy2(
        ROOT / "devtools" / "ensure-toolchain.sh", repo / "devtools" / "ensure-toolchain.sh"
    )
    (repo / ".node-version").write_text("24.19.0\n", encoding="utf-8")
    (repo / "uv.toml").write_text('required-version = "<0.14,>=0.13.10"\n', encoding="utf-8")
    script = repo / "devtools" / "ensure-toolchain.sh"
    curl_body = "#!/bin/sh\nprintf '%s\\n' \"$@\" > '{curl_log}'\nexit 22\n"

    accepted, curl_log, _ = _run_toolchain_script(
        tmp_path / "ok",
        uv_version_line="uv 0.13.10 (fake)",
        curl_body=curl_body,
        script_path=script,
    )
    assert accepted.returncode == 0
    assert not curl_log.exists()

    rejected, curl_log, _ = _run_toolchain_script(
        tmp_path / "too_new",
        uv_version_line="uv 0.14.0 (fake)",
        curl_body=curl_body,
        script_path=script,
    )
    assert rejected.returncode == 0
    assert curl_log.exists()


def test_ensure_toolchain_checksum_mismatch_cleans_up_tmp(tmp_path: Path) -> None:
    curl_body = (
        dedent("""
        #!/bin/sh
        out=""
        while [ "$#" -gt 0 ]; do
            if [ "$1" = "-o" ]; then
                shift
                out="$1"
            fi
            shift
        done
        printf 'tampered' > "$out"
        exit 0
    """).strip()
        + "\n"
    )
    result, _, tmp_dir = _run_toolchain_script(
        tmp_path,
        uv_version_line="uv 0.14.0 (fake)",
        curl_body=curl_body,
    )
    assert result.returncode != 0
    assert "checksum mismatch" in result.stdout
    assert list(tmp_dir.iterdir()) == []


def test_ensure_toolchain_verify_or_die_rejects_empty_digest(tmp_path: Path) -> None:
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    _write_executable(stub_bin / "curl", "#!/bin/sh\nexit 22\n")
    work = tmp_path / "work"
    work.mkdir()
    archive = work / "payload.tar.gz"
    archive.write_bytes(b"payload")
    script = ROOT / "devtools" / "ensure-toolchain.sh"
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            'source "$1" && verify_or_die "$2" "" "$3"',
            "_",
            str(script),
            str(archive),
            str(work),
        ],
        env={"HOME": str(tmp_path), "PATH": f"{stub_bin}:/usr/bin:/bin", "LC_ALL": "C"},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode != 0
    assert not archive.exists()
    assert not work.exists()
