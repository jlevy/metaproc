"""Contracts for the uv version specifier used by the toolchain-pin guard.

The guard lets the pinned `UV_VERSION` sit anywhere inside `uv.toml`'s
`required-version` range rather than forcing it onto the floor, so the comparison has to
be a real specifier check. These cases pin the behaviour that a naive tuple compare
would get wrong.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from devtools.check_supply_chain import _check_uv_sources, _satisfies, _version_key

UV_RANGE = ">=0.12.0,<0.13"


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("0.12.0", True),  # on the floor
        ("0.12.3", True),  # the version this repository pins
        ("0.12.9", True),  # still inside the line, despite 9 > 3 in the last segment
        ("0.13.0", False),  # the upper bound is exclusive
        ("0.13", False),
        ("0.11.26", False),  # the previous pin no longer satisfies the range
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


def test_version_key_ignores_prerelease_suffix() -> None:
    assert _version_key("0.12.3rc1") == (0, 12, 3)
    assert _version_key("nonsense") == ()


_GIT_SOURCE = """
[project]
name = "demo"
dependencies = ["strif>=4.0.0rc1"]

{marker}
[tool.uv.sources]
strif = {{ git = "https://github.com/jlevy/strif", rev = "{sha}" }}
"""
_LOCK = """
[[package]]
name = "demo"
source = {{ editable = "." }}

[[package]]
name = "strif"
source = {{ {source} }}
"""
_SHA = "9ba82a61d4b80eba6056f4f3fce44f929682c451"


def _uv_source_errors(tmp_path: Path, *, marker: str, git: bool) -> list[str]:
    pyproject = _GIT_SOURCE.format(marker=marker, sha=_SHA)
    source = f'git = "https://github.com/jlevy/strif?rev={_SHA}#{_SHA}"'
    if not git:
        pyproject = pyproject.split("[tool.uv.sources]")[0]
        source = 'registry = "https://pypi.org/simple"'
    (tmp_path / "pyproject.toml").write_text(pyproject)
    (tmp_path / "uv.lock").write_text(_LOCK.format(source=source))
    errors: list[str] = []
    _check_uv_sources(tmp_path, errors)
    return errors


def test_a_git_source_without_an_allow_comment_fails(tmp_path: Path) -> None:
    """Review B3: the git pin's guard must not lapse once the release is on PyPI."""
    errors = _uv_source_errors(tmp_path, marker="", git=True)
    assert [e.split(" must ")[0] for e in errors] == [
        "pyproject.toml [tool.uv.sources] strif",
        "uv.lock strif",
    ]


def test_an_allow_comment_names_the_package_and_an_issue(tmp_path: Path) -> None:
    marker = "# supply-chain: allow-non-registry-source strif until strif-559n"
    assert _uv_source_errors(tmp_path, marker=marker, git=True) == []
    for wrong in (
        "# supply-chain: allow-non-registry-source other until strif-559n",
        "# supply-chain: allow-non-registry-source strif",
    ):
        assert len(_uv_source_errors(tmp_path, marker=wrong, git=True)) == 2, wrong


def test_registry_sources_need_no_comment(tmp_path: Path) -> None:
    assert _uv_source_errors(tmp_path, marker="", git=False) == []
