"""Contracts for supply-chain policy checks and the toolchain bootstrap script."""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path

import pytest

from devtools.check_supply_chain import (
    ROOT,
    _check_uv,
    _satisfies,
    _version_key,
    verify_supply_chain,
)

UV_RANGE = ">=0.13.10,<0.14"


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("0.13.10", True),  # on the floor and pinned by this repository
        ("0.13.15", True),  # newer patch inside the line
        ("0.13.99", True),  # still inside the line
        ("0.13.9", False),  # below floor
        ("0.14.0", False),  # the upper bound is exclusive
        ("0.14", False),
        ("0.12.3", False),  # the previous pin no longer satisfies the range
        ("1.0.0", False),
    ],
)
def test_uv_range_admits_only_the_pinned_line(version: str, expected: bool) -> None:
    assert _satisfies(version, UV_RANGE) is expected


def test_shorter_version_is_padded_not_treated_as_lower() -> None:
    assert _satisfies("0.12", ">=0.12.0") is True


def test_bare_floor_specifier_still_supported() -> None:
    assert _satisfies("0.11.26", ">=0.11.26") is True
    assert _satisfies("0.11.25", ">=0.11.26") is False


def test_every_clause_must_hold() -> None:
    assert _satisfies("0.12.5", ">=0.12.0,<0.13,!=0.12.5") is False


@pytest.mark.parametrize(
    ("version", "specifier"),
    [
        ("0.12.3", "~=0.12.0"),
        ("0.13.10", ""),
        ("0.13.10", ","),
        ("0.13.10", ">=nonsense"),
        ("latest", "<0.14"),
        ("0.13.10a1", UV_RANGE),
    ],
)
def test_satisfies_fails_closed_on_malformed_inputs(version: str, specifier: str) -> None:
    assert _satisfies(version, specifier) is False


def test_version_key_ignores_prerelease_suffix() -> None:
    assert _version_key("0.12.3rc1") == (0, 12, 3)
    assert _version_key("nonsense") == ()


def test_real_repository_passes_supply_chain_checks() -> None:
    verify_supply_chain(ROOT)


def test_check_uv_fails_closed_on_missing_settings(tmp_path: Path) -> None:
    (tmp_path / "uv.toml").write_text('exclude-newer = "14 days"\n', encoding="utf-8")
    errors: list[str] = []
    _check_uv(tmp_path, errors)
    assert any("required-version" in err for err in errors)
    assert any("no-build" in err for err in errors)
    assert any(".python-version" in err for err in errors)


@pytest.mark.parametrize(
    ("uv_version_line", "should_accept"),
    [
        ("uv 0.13.10 (e3e7c1eac 2026-11-24)", True),
        ("uv 0.13.15 (fake)", True),
        ("uv 0.14.0 (fake)", False),
        ("uv 0.13.9 (fake)", False),
        ("uv 0.13.0a1 (fake)", False),
        ("uv broken-wrapper", False),
    ],
)
def test_ensure_toolchain_uv_version_gate(
    tmp_path: Path, uv_version_line: str, should_accept: bool
) -> None:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    curl_log = tmp_path / "curl.called"
    for name, body in (
        ("node", "#!/bin/sh\necho v24.19.0\n"),
        ("uv", f"#!/bin/sh\necho '{uv_version_line}'\n"),
        ("curl", f"#!/bin/sh\ntouch '{curl_log}'\nexit 22\n"),
    ):
        p = stub_bin / name
        p.write_text(body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    result = subprocess.run(
        ["/bin/bash", str(ROOT / "devtools" / "ensure-toolchain.sh")],
        env={"HOME": str(tmp_path / "home"), "PATH": f"{stub_bin}:/usr/bin:/bin", "LC_ALL": "C"},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0
    assert curl_log.exists() is (not should_accept)
