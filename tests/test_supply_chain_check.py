"""Contracts for supply-chain policy checks and the toolchain bootstrap script."""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path

import pytest

from devtools.check_supply_chain import (
    ROOT,
    _check_uv,
    _check_workflows,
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


def _write_publish_workflow(tmp_path: Path, body: str) -> list[str]:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / "publish.yml").write_text(body, encoding="utf-8")
    errors: list[str] = []
    _check_workflows(tmp_path, errors)
    return errors


_VALID_TWO_JOB_PUBLISH = """\
name: Publish to PyPI
on:
  release:
    types: [published]
  workflow_dispatch:
permissions: {}
jobs:
  build-and-verify:
    runs-on: ubuntu-latest
    timeout-minutes: 25
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          persist-credentials: false
      - uses: astral-sh/setup-uv@c771a70e6277c0a99b617c7a806ffedaca235ff9
        with:
          enable-cache: false
      - run: make verify
      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9
        with:
          path: dist/
  publish:
    needs: build-and-verify
    if: github.event_name == 'release' && github.event.action == 'published'
    runs-on: ubuntu-latest
    timeout-minutes: 10
    environment: pypi
    permissions:
      id-token: write
    steps:
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333
        with:
          path: dist
      - uses: astral-sh/setup-uv@c771a70e6277c0a99b617c7a806ffedaca235ff9
        with:
          enable-cache: false
      - run: uv publish --trusted-publishing always dist/*.whl dist/*.tar.gz
"""


def test_publish_workflow_accepts_isolated_two_job_topology(tmp_path: Path) -> None:
    assert _write_publish_workflow(tmp_path, _VALID_TWO_JOB_PUBLISH) == []


def test_publish_workflow_rejects_single_job_verify_and_publish(tmp_path: Path) -> None:
    combined = """\
name: Publish to PyPI
on:
  release:
    types: [published]
permissions: {}
jobs:
  build-and-publish:
    runs-on: ubuntu-latest
    timeout-minutes: 25
    environment: pypi
    permissions:
      id-token: write
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          persist-credentials: false
      - run: make verify
      - run: uv publish --trusted-publishing always
"""
    errors = _write_publish_workflow(tmp_path, combined)
    assert any("must grant only id-token: write" in err for err in errors)
    assert any("must not check out the repository" in err for err in errors)
    assert any("must not run verify, test, or build commands" in err for err in errors)
    assert any("must declare needs" in err for err in errors)


def test_publish_workflow_rejects_oidc_or_environment_on_verify_job(tmp_path: Path) -> None:
    leaked = _VALID_TWO_JOB_PUBLISH.replace(
        "    permissions:\n      contents: read\n",
        "    environment: pypi\n    permissions:\n      contents: read\n      id-token: write\n",
        1,
    )
    errors = _write_publish_workflow(tmp_path, leaked)
    assert any("must not grant id-token permission" in err for err in errors)
    assert any("must not bind an environment" in err for err in errors)


def test_publish_workflow_rejects_missing_needs(tmp_path: Path) -> None:
    missing_needs = _VALID_TWO_JOB_PUBLISH.replace("    needs: build-and-verify\n", "")
    errors = _write_publish_workflow(tmp_path, missing_needs)
    assert any("must declare needs" in err for err in errors)


def test_publish_workflow_rejects_unrestricted_dispatch_publish(tmp_path: Path) -> None:
    bad_if = _VALID_TWO_JOB_PUBLISH.replace(
        "if: github.event_name == 'release' && github.event.action == 'published'",
        "if: github.event_name == 'release' || github.event_name == 'workflow_dispatch'",
    )
    errors = _write_publish_workflow(tmp_path, bad_if)
    assert any("published release events only" in err for err in errors)


def test_publish_workflow_rejects_unpinned_action_sha(tmp_path: Path) -> None:
    unpinned = _VALID_TWO_JOB_PUBLISH.replace(
        "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
        "actions/upload-artifact@v7.0.2",
    )
    errors = _write_publish_workflow(tmp_path, unpinned)
    assert any("full commit SHAs" in err for err in errors)


def test_publish_workflow_rejects_nonempty_top_level_permissions(tmp_path: Path) -> None:
    nonempty = _VALID_TWO_JOB_PUBLISH.replace("permissions: {}", "permissions:\n  contents: read")
    errors = _write_publish_workflow(tmp_path, nonempty)
    assert any("top-level permissions: {}" in err for err in errors)
