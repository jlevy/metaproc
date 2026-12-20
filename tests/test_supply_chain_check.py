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
_SHA = "3f0d18987d53fea554525a19c72af4ced50eea36"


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


# Review D4: each row of the review's table, checked against the tightened gate.
_ALLOW = "# supply-chain: allow-non-registry-source strif until strif-559n"
_PYPI_LOCK = 'registry = "https://pypi.org/simple"'


def _gate_errors(tmp_path: Path, pyproject: str, lock_source: str) -> list[str]:
    (tmp_path / "pyproject.toml").write_text(pyproject)
    (tmp_path / "uv.lock").write_text(_LOCK.format(source=lock_source))
    errors: list[str] = []
    _check_uv_sources(tmp_path, errors)
    return errors


def _project(tail: str = "", *, requires: str = '["hatchling==1.31.0"]') -> str:
    return (
        f'[build-system]\nrequires = {requires}\nbuild-backend = "hatchling.build"\n\n'
        '[project]\nname = "demo"\ndependencies = ["strif>=4.0.0rc1"]\n' + tail
    )


@pytest.mark.parametrize(
    "registry",
    [
        "/tmp/wheels",  # `[tool.uv] find-links` to a local directory, with `no-index`
        "file:///tmp/wheels",
        "https://example.com/simple",  # any index other than PyPI
        "https://pypi.org/simple/../evil",
    ],
)
def test_a_registry_other_than_pypi_fails(tmp_path: Path, registry: str) -> None:
    errors = _gate_errors(tmp_path, _project(), f'registry = "{registry}"')
    assert [e.split(" must ")[0] for e in errors] == ["uv.lock strif"]


@pytest.mark.parametrize(
    ("entry", "lock_source"),
    [
        ('{ path = "/tmp/strif-4.0.0rc1-py3-none-any.whl" }', 'path = "/tmp/strif.whl"'),
        ('{ url = "https://example.com/strif.whl" }', 'url = "https://example.com/strif.whl"'),
        (
            '{ git = "https://github.com/jlevy/strif", branch = "main" }',
            'git = "https://github.com/jlevy/strif?branch=main#' + _SHA + '"',
        ),
        (
            '{ git = "https://github.com/jlevy/strif", tag = "v4.0.0rc1" }',
            'git = "https://github.com/jlevy/strif?tag=v4.0.0rc1#' + _SHA + '"',
        ),
        (
            '{ git = "https://github.com/jlevy/strif", rev = "3f0d189" }',
            'git = "https://github.com/jlevy/strif?rev=3f0d189#' + _SHA + '"',
        ),
        (
            '{ git = "https://github.com/jlevy/strif", rev = "' + _SHA + '", subdirectory = "x" }',
            'git = "https://github.com/jlevy/strif?rev=' + _SHA + "&subdirectory=x#" + _SHA + '"',
        ),
        (
            '{ git = "file:///tmp/strif", rev = "' + _SHA + '" }',
            'git = "file:///tmp/strif?rev=' + _SHA + "#" + _SHA + '"',
        ),
    ],
    ids=["path", "url", "branch", "tag", "short SHA", "subdirectory", "local git"],
)
def test_an_allow_comment_covers_only_a_git_source_pinned_to_a_commit(
    tmp_path: Path, entry: str, lock_source: str
) -> None:
    pyproject = _project(f"\n{_ALLOW}\n[tool.uv.sources]\nstrif = {entry}\n")
    errors = _gate_errors(tmp_path, pyproject, lock_source)
    assert [e.split(" must ")[0] for e in errors] == [
        "pyproject.toml [tool.uv.sources] strif",
        "uv.lock strif",
    ]


def test_the_lock_must_hold_the_commit_that_pyproject_pins(tmp_path: Path) -> None:
    other = "0" * 40
    pyproject = _project(
        f'\n{_ALLOW}\n[tool.uv.sources]\nstrif = {{ git = "https://github.com/jlevy/strif", '
        f'rev = "{_SHA}" }}\n'
    )
    for lock_source in (
        f'git = "https://github.com/jlevy/strif?rev={other}#{other}"',
        f'git = "https://github.com/example/strif?rev={_SHA}#{_SHA}"',
        f'git = "https://github.com/jlevy/strif?rev={_SHA}#{_SHA}", subdirectory = "x"',
    ):
        errors = _gate_errors(tmp_path, pyproject, lock_source)
        assert [e.split(" must ")[0] for e in errors] == ["uv.lock strif"], lock_source
    pinned = f'git = "https://github.com/jlevy/strif?rev={_SHA}#{_SHA}"'
    assert _gate_errors(tmp_path, pyproject, pinned) == []
    assert _gate_errors(tmp_path, pyproject, _PYPI_LOCK) == []


@pytest.mark.parametrize(
    "layout",
    [
        # The allow text inside a TOML multi-line string, not a comment.
        f'description = """\n{_ALLOW}\n"""\n[tool.uv.sources]\n',
        f"description = '''\n{_ALLOW}\n'''\n[tool.uv.sources]\n",
        # A real comment that is not directly above the header.
        f'{_ALLOW}\n[tool.hatch.version]\nsource = "vcs"\n\n[tool.uv.sources]\n',
        f"{_ALLOW}\n\n[tool.uv.sources]\n",
        # A comment that names the package after other text.
        f"# note: {_ALLOW.removeprefix('# ')}\n[tool.uv.sources]\n",
    ],
    ids=[
        "basic string",
        "literal string",
        "above another table",
        "blank line between",
        "after other text",
    ],
)
def test_only_a_comment_line_directly_above_the_sources_allows(tmp_path: Path, layout: str) -> None:
    pyproject = _project(
        f'{layout}strif = {{ git = "https://github.com/jlevy/strif", rev = "{_SHA}" }}\n'
    )
    lock_source = f'git = "https://github.com/jlevy/strif?rev={_SHA}#{_SHA}"'
    errors = _gate_errors(tmp_path, pyproject, lock_source)
    assert [e.split(" must ")[0] for e in errors] == [
        "pyproject.toml [tool.uv.sources] strif",
        "uv.lock strif",
    ]


def test_an_allow_comment_may_follow_other_comment_lines(tmp_path: Path) -> None:
    pyproject = _project(
        f"\n# TEMPORARY: why the pin exists.\n{_ALLOW}\n# More notes.\n[tool.uv.sources]\n"
        f'strif = {{ git = "https://github.com/jlevy/strif", rev = "{_SHA}" }}\n'
    )
    lock_source = f'git = "https://github.com/jlevy/strif?rev={_SHA}#{_SHA}"'
    assert _gate_errors(tmp_path, pyproject, lock_source) == []


@pytest.mark.parametrize(
    "requires",
    [
        '["hatchling @ https://example.com/hatchling-1.31.0-py3-none-any.whl"]',
        '["hatchling @ file:///tmp/hatchling-1.31.0-py3-none-any.whl"]',
        '["hatchling>=1.31.0"]',
        '["hatchling"]',
        "[\"hatchling==1.31.0; python_version >= '3.11'\"]",
        '["hatchling==1.31.0", "uv-dynamic-versioning~=0.14"]',
    ],
    ids=["https URL", "file URL", "range", "unpinned", "marker", "compatible release"],
)
def test_build_requirements_must_be_exact_pins(tmp_path: Path, requires: str) -> None:
    errors = _gate_errors(tmp_path, _project(requires=requires), _PYPI_LOCK)
    assert len(errors) == 1, errors
    assert errors[0].startswith("pyproject.toml [build-system] requires"), errors


def test_exact_build_requirements_pass(tmp_path: Path) -> None:
    requires = '["hatchling==1.31.0", "uv-dynamic-versioning==0.14.0"]'
    assert _gate_errors(tmp_path, _project(requires=requires), _PYPI_LOCK) == []


def test_this_repository_passes_the_gate() -> None:
    errors: list[str] = []
    _check_uv_sources(Path(__file__).resolve().parents[1], errors)
    assert errors == []
