"""Contracts for the uv version specifier used by the toolchain-pin guard.

The guard lets the pinned `UV_VERSION` sit anywhere inside `uv.toml`'s
`required-version` range rather than forcing it onto the floor, so the comparison has to
be a real specifier check. These cases pin the behaviour that a naive tuple compare
would get wrong.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from devtools.check_supply_chain import _check_uv, _check_uv_sources, _satisfies, _version_key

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
[build-system]
requires = ["hatchling==1.31.0"]
build-backend = "hatchling.build"

[project]
name = "demo"
dependencies = ["xflock>=0.1.1"]

{marker}
[tool.uv.sources]
xflock = {{ git = "https://github.com/jlevy/xflock", rev = "{sha}" }}
"""
_HASH = "sha256:" + "0" * 64
_FILES = "https://files.pythonhosted.org/packages/aa/bb/"
_LOCK = """
[[package]]
name = "demo"
source = {{ editable = "." }}

[[package]]
name = "xflock"
source = {{ {source} }}
{artifacts}
"""
_PYPI_XFLOCK_ARTIFACTS = (
    f'sdist = {{ url = "{_FILES}xflock-0.1.1.tar.gz", hash = "{_HASH}", size = 1 }}\n'
    f'wheels = [{{ url = "{_FILES}xflock-0.1.1-py3-none-any.whl", hash = "{_HASH}", size = 1 }}]'
)
_SHA = "f50bd1aef56cc1272f33a458e298954d9306f37a"


def _uv_source_errors(tmp_path: Path, *, marker: str, git: bool) -> list[str]:
    pyproject = _GIT_SOURCE.format(marker=marker, sha=_SHA)
    source = f'git = "https://github.com/jlevy/xflock?rev={_SHA}#{_SHA}"'
    artifacts = ""
    if not git:
        pyproject = pyproject.split("[tool.uv.sources]")[0]
        source = 'registry = "https://pypi.org/simple"'
        artifacts = _PYPI_XFLOCK_ARTIFACTS
    (tmp_path / "pyproject.toml").write_text(pyproject)
    (tmp_path / "uv.lock").write_text(_LOCK.format(source=source, artifacts=artifacts))
    errors: list[str] = []
    _check_uv_sources(tmp_path, errors)
    return errors


def test_a_git_source_without_an_allow_comment_fails(tmp_path: Path) -> None:
    errors = _uv_source_errors(tmp_path, marker="", git=True)
    assert [e.split(" must ")[0] for e in errors] == [
        "pyproject.toml [tool.uv.sources] xflock",
        "uv.lock xflock",
    ]


def test_an_allow_comment_names_the_package_and_an_issue(tmp_path: Path) -> None:
    marker = "# supply-chain: allow-non-registry-source xflock until mp-dutp"
    assert _uv_source_errors(tmp_path, marker=marker, git=True) == []
    for wrong in (
        "# supply-chain: allow-non-registry-source other until mp-dutp",
        "# supply-chain: allow-non-registry-source xflock",
    ):
        assert len(_uv_source_errors(tmp_path, marker=wrong, git=True)) == 2, wrong


def test_registry_sources_need_no_comment(tmp_path: Path) -> None:
    assert _uv_source_errors(tmp_path, marker="", git=False) == []


_ALLOW = "# supply-chain: allow-non-registry-source xflock until mp-dutp"
_PYPI_LOCK = 'registry = "https://pypi.org/simple"'


def _gate_errors(tmp_path: Path, pyproject: str, lock_source: str) -> list[str]:
    (tmp_path / "pyproject.toml").write_text(pyproject)
    artifacts = _PYPI_XFLOCK_ARTIFACTS if lock_source == _PYPI_LOCK else ""
    (tmp_path / "uv.lock").write_text(_LOCK.format(source=lock_source, artifacts=artifacts))
    errors: list[str] = []
    _check_uv_sources(tmp_path, errors)
    return errors


def _project(tail: str = "", *, requires: str = '["hatchling==1.31.0"]') -> str:
    return (
        f'[build-system]\nrequires = {requires}\nbuild-backend = "hatchling.build"\n\n'
        '[project]\nname = "demo"\ndependencies = ["xflock>=0.1.1"]\n' + tail
    )


@pytest.mark.parametrize(
    "registry",
    [
        "/tmp/wheels",
        "file:///tmp/wheels",
        "https://example.com/simple",
        "https://pypi.org/simple/../evil",
    ],
)
def test_a_registry_other_than_pypi_fails(tmp_path: Path, registry: str) -> None:
    errors = _gate_errors(tmp_path, _project(), f'registry = "{registry}"')
    assert [e.split(" must ")[0] for e in errors] == ["uv.lock xflock"]


@pytest.mark.parametrize(
    ("entry", "lock_source"),
    [
        ('{ path = "/tmp/xflock-0.1.0-py3-none-any.whl" }', 'path = "/tmp/xflock.whl"'),
        ('{ url = "https://example.com/xflock.whl" }', 'url = "https://example.com/xflock.whl"'),
        (
            '{ git = "https://github.com/jlevy/xflock", branch = "main" }',
            'git = "https://github.com/jlevy/xflock?branch=main#' + _SHA + '"',
        ),
        (
            '{ git = "https://github.com/jlevy/xflock", tag = "v0.1.0" }',
            'git = "https://github.com/jlevy/xflock?tag=v0.1.0#' + _SHA + '"',
        ),
        (
            '{ git = "https://github.com/jlevy/xflock", rev = "f50bd1a" }',
            'git = "https://github.com/jlevy/xflock?rev=f50bd1a#' + _SHA + '"',
        ),
        (
            '{ git = "https://github.com/jlevy/xflock", rev = "' + _SHA + '", subdirectory = "x" }',
            'git = "https://github.com/jlevy/xflock?rev=' + _SHA + "&subdirectory=x#" + _SHA + '"',
        ),
        (
            '{ git = "file:///tmp/xflock", rev = "' + _SHA + '" }',
            'git = "file:///tmp/xflock?rev=' + _SHA + "#" + _SHA + '"',
        ),
    ],
    ids=["path", "url", "branch", "tag", "short SHA", "subdirectory", "local git"],
)
def test_an_allow_comment_covers_only_a_git_source_pinned_to_a_commit(
    tmp_path: Path, entry: str, lock_source: str
) -> None:
    pyproject = _project(f"\n{_ALLOW}\n[tool.uv.sources]\nxflock = {entry}\n")
    errors = _gate_errors(tmp_path, pyproject, lock_source)
    assert [e.split(" must ")[0] for e in errors] == [
        "pyproject.toml [tool.uv.sources] xflock",
        "uv.lock xflock",
    ]


def test_the_lock_must_hold_the_commit_that_pyproject_pins(tmp_path: Path) -> None:
    other = "0" * 40
    pyproject = _project(
        f'\n{_ALLOW}\n[tool.uv.sources]\nxflock = {{ git = "https://github.com/jlevy/xflock", '
        f'rev = "{_SHA}" }}\n'
    )
    for lock_source in (
        f'git = "https://github.com/jlevy/xflock?rev={other}#{other}"',
        f'git = "https://github.com/example/xflock?rev={_SHA}#{_SHA}"',
        f'git = "https://github.com/jlevy/xflock?rev={_SHA}#{_SHA}", subdirectory = "x"',
    ):
        errors = _gate_errors(tmp_path, pyproject, lock_source)
        assert [e.split(" must ")[0] for e in errors] == ["uv.lock xflock"], lock_source
    pinned = f'git = "https://github.com/jlevy/xflock?rev={_SHA}#{_SHA}"'
    assert _gate_errors(tmp_path, pyproject, pinned) == []
    assert _gate_errors(tmp_path, pyproject, _PYPI_LOCK) == []


@pytest.mark.parametrize(
    "layout",
    [
        f'description = """\n{_ALLOW}\n"""\n[tool.uv.sources]\n',
        f"description = '''\n{_ALLOW}\n'''\n[tool.uv.sources]\n",
        f'{_ALLOW}\n[tool.hatch.version]\nsource = "vcs"\n\n[tool.uv.sources]\n',
        f"{_ALLOW}\n\n[tool.uv.sources]\n",
        f"# note: {_ALLOW.removeprefix('# ')}\n[tool.uv.sources]\n",
        f"k = 1 # note\u0085{_ALLOW}\n[tool.uv.sources]\n",
        f"k = 1 # note\u2028{_ALLOW}\n[tool.uv.sources]\n",
        f"k = 1 # note\u2029{_ALLOW}\n[tool.uv.sources]\n",
    ],
    ids=[
        "basic string",
        "literal string",
        "above another table",
        "blank line between",
        "after other text",
        "after a key and U+0085",
        "after a key and U+2028",
        "after a key and U+2029",
    ],
)
def test_only_a_comment_line_directly_above_the_sources_allows(tmp_path: Path, layout: str) -> None:
    pyproject = _project(
        f'{layout}xflock = {{ git = "https://github.com/jlevy/xflock", rev = "{_SHA}" }}\n'
    )
    lock_source = f'git = "https://github.com/jlevy/xflock?rev={_SHA}#{_SHA}"'
    errors = _gate_errors(tmp_path, pyproject, lock_source)
    assert [e.split(" must ")[0] for e in errors] == [
        "pyproject.toml [tool.uv.sources] xflock",
        "uv.lock xflock",
    ]


def test_an_allow_comment_counts_in_a_file_with_crlf_line_ends(tmp_path: Path) -> None:
    pyproject = _project(
        f"\n{_ALLOW}\n[tool.uv.sources]\n"
        f'xflock = {{ git = "https://github.com/jlevy/xflock", rev = "{_SHA}" }}\n'
    ).replace("\n", "\r\n")
    lock_source = f'git = "https://github.com/jlevy/xflock?rev={_SHA}#{_SHA}"'
    assert _gate_errors(tmp_path, pyproject, lock_source) == []


def test_an_allow_comment_may_follow_other_comment_lines(tmp_path: Path) -> None:
    pyproject = _project(
        f"\n# TEMPORARY: why the pin exists.\n{_ALLOW}\n# More notes.\n[tool.uv.sources]\n"
        f'xflock = {{ git = "https://github.com/jlevy/xflock", rev = "{_SHA}" }}\n'
    )
    lock_source = f'git = "https://github.com/jlevy/xflock?rev={_SHA}#{_SHA}"'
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
        '["hatchling==1.*"]',
        '["hatchling==1.31.*"]',
    ],
    ids=[
        "https URL",
        "file URL",
        "range",
        "unpinned",
        "marker",
        "compatible release",
        "prefix match",
        "patch prefix match",
    ],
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


_EVIL_BUILD_DEPENDENCY = (
    'xflock = ["evilpkg @ https://example.invalid/evilpkg-0.1-py3-none-any.whl"]'
)


def _uv_errors(tmp_path: Path, *, uv_toml: str = "", pyproject_tail: str = "") -> list[str]:
    (tmp_path / "uv.toml").write_text('exclude-newer = "14 days"\n' + uv_toml)
    (tmp_path / "pyproject.toml").write_text(_project(pyproject_tail))
    (tmp_path / "uv.lock").write_text(
        _LOCK.format(source=_PYPI_LOCK, artifacts=_PYPI_XFLOCK_ARTIFACTS)
    )
    errors: list[str] = []
    _check_uv(tmp_path, errors)
    return errors


@pytest.mark.parametrize(
    "entry",
    [_EVIL_BUILD_DEPENDENCY, 'xflock = ["setuptools==80.9.0"]', '"demo" = ["setuptools"]'],
    ids=["URL", "registry pin", "for the project itself"],
)
@pytest.mark.parametrize("where", ["uv.toml", "pyproject.toml [tool.uv]"])
def test_extra_build_dependencies_fail(tmp_path: Path, where: str, entry: str) -> None:
    """uv adds them to a package's build without locking them, so `uv lock --check` passes."""
    if where == "uv.toml":
        errors = _uv_errors(tmp_path, uv_toml=f"\n[extra-build-dependencies]\n{entry}\n")
    else:
        errors = _uv_errors(
            tmp_path, pyproject_tail=f"\n[tool.uv.extra-build-dependencies]\n{entry}\n"
        )
    assert [e.split(" must ")[0] for e in errors] == [f"{where} extra-build-dependencies"]


def test_an_empty_extra_build_dependencies_table_passes(tmp_path: Path) -> None:
    assert _uv_errors(tmp_path, uv_toml="\n[extra-build-dependencies]\n") == []


_ARTIFACT_LOCK = """
[[package]]
name = "demo"
source = {{ editable = "." }}

[[package]]
name = "termcolor"
version = "3.3.0"
source = {{ registry = "https://pypi.org/simple" }}
sdist = {sdist}
wheels = [
    {wheel},
]
"""


def _artifact_errors(tmp_path: Path, *, sdist: str, wheel: str) -> list[str]:
    (tmp_path / "pyproject.toml").write_text(_project())
    (tmp_path / "uv.lock").write_text(_ARTIFACT_LOCK.format(sdist=sdist, wheel=wheel))
    errors: list[str] = []
    _check_uv_sources(tmp_path, errors)
    return errors


def _url(url: str) -> str:
    return f'{{ url = "{url}", hash = "{_HASH}", size = 1 }}'


_PYPI_SDIST = _url(f"{_FILES}termcolor-3.3.0.tar.gz")
_PYPI_WHEEL = _url(f"{_FILES}termcolor-3.3.0-py3-none-any.whl")


@pytest.mark.parametrize(
    ("sdist", "wheel", "kind"),
    [
        (_url("https://example.invalid/termcolor-3.3.0.tar.gz"), _PYPI_WHEEL, "sdist"),
        (_PYPI_SDIST, _url("file:///tmp/termcolor-3.3.0-py3-none-any.whl"), "wheel"),
        (_PYPI_SDIST, _url("http://files.pythonhosted.org/packages/aa/bb/t.whl"), "wheel"),
        (
            _PYPI_SDIST,
            _url("https://files.pythonhosted.org.example.invalid/packages/aa/bb/t.whl"),
            "wheel",
        ),
        (f'{{ path = "/tmp/termcolor-3.3.0.tar.gz", hash = "{_HASH}" }}', _PYPI_WHEEL, "sdist"),
    ],
    ids=["sdist elsewhere", "file wheel", "plain http", "lookalike host", "sdist by path"],
)
def test_a_locked_artifact_from_outside_pypi_fails(
    tmp_path: Path, sdist: str, wheel: str, kind: str
) -> None:
    errors = _artifact_errors(tmp_path, sdist=sdist, wheel=wheel)
    assert len(errors) == 1, errors
    assert errors[0].startswith(f"uv.lock termcolor {kind} "), errors
    assert errors[0].endswith(" must be downloaded from https://files.pythonhosted.org/packages/")


def test_locked_artifacts_from_pypi_pass(tmp_path: Path) -> None:
    assert _artifact_errors(tmp_path, sdist=_PYPI_SDIST, wheel=_PYPI_WHEEL) == []


def test_self_named_lock_package_must_be_editable_or_virtual_without_artifacts(
    tmp_path: Path,
) -> None:
    """A4: a uv.lock entry matching [project].name cannot carry external sources/wheels."""
    (tmp_path / "pyproject.toml").write_text(_project())
    evil_self = f"""
[[package]]
name = "demo"
source = {{ url = "https://evil.invalid/demo-0.1.0-py3-none-any.whl" }}
wheels = [{{ url = "https://evil.invalid/demo-0.1.0-py3-none-any.whl", hash = "{_HASH}" }}]
"""
    (tmp_path / "uv.lock").write_text(evil_self)
    errors: list[str] = []
    _check_uv_sources(tmp_path, errors)
    assert any("uv.lock demo must use editable or virtual" in e for e in errors), errors

    dup_self = """
[[package]]
name = "demo"
source = { editable = "." }

[[package]]
name = "demo"
source = { virtual = "." }
"""
    (tmp_path / "uv.lock").write_text(dup_self)
    errors = []
    _check_uv_sources(tmp_path, errors)
    assert any("appears more than once" in e for e in errors), errors


@pytest.mark.parametrize(
    ("sdist", "wheel", "expected_fragment"),
    [
        (
            f'{{ url = "{_FILES}termcolor-3.3.0.tar.gz", size = 1 }}',
            _PYPI_WHEEL,
            "uv.lock termcolor sdist must declare a valid sha256 hash",
        ),
        (
            _PYPI_SDIST,
            f'{{ url = "{_FILES}termcolor-3.3.0-py3-none-any.whl", hash = "", size = 1 }}',
            "uv.lock termcolor wheel must declare a valid sha256 hash",
        ),
        (
            _PYPI_SDIST,
            f'{{ url = "{_FILES}termcolor-3.3.0-py3-none-any.whl", hash = "sha512:{"a" * 64}" }}',
            "uv.lock termcolor wheel must declare a valid sha256 hash",
        ),
        (
            _PYPI_SDIST,
            f'{{ url = "{_FILES}termcolor-3.3.0-py3-none-any.whl", hash = "sha256:abcd" }}',
            "uv.lock termcolor wheel must declare a valid sha256 hash",
        ),
    ],
    ids=["missing sdist hash", "empty wheel hash", "wrong algo", "short hex"],
)
def test_locked_artifacts_require_valid_sha256_hash(
    tmp_path: Path, sdist: str, wheel: str, expected_fragment: str
) -> None:
    """C1: every locked sdist and wheel entry must carry a 64-hex sha256 digest."""
    errors = _artifact_errors(tmp_path, sdist=sdist, wheel=wheel)
    assert expected_fragment in errors, errors


def test_registry_package_without_artifacts_or_non_list_wheels_fails(tmp_path: Path) -> None:
    """C1: registry packages must declare at least one sdist or wheel, and wheels must be a list."""
    (tmp_path / "pyproject.toml").write_text(_project())
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "demo"\nsource = { editable = "." }\n\n'
        '[[package]]\nname = "termcolor"\nsource = { registry = "https://pypi.org/simple" }\n'
    )
    errors: list[str] = []
    _check_uv_sources(tmp_path, errors)
    assert any("must declare at least one sdist or wheel" in e for e in errors), errors

    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "demo"\nsource = { editable = "." }\n\n'
        '[[package]]\nname = "termcolor"\nsource = { registry = "https://pypi.org/simple" }\n'
        'wheels = "not-a-list"\n'
    )
    errors = []
    _check_uv_sources(tmp_path, errors)
    assert any("uv.lock termcolor wheels must be a list" in e for e in errors), errors


@pytest.mark.parametrize(
    "override_line",
    [
        "xflock = false",
        'xflock = "2099-01-01T00:00:00Z"',
        'xflock = "2026-12-27"',
        'xflock = "not-a-date"',
    ],
    ids=["false", "future", "date-only", "malformed"],
)
def test_uv_toml_exclude_newer_package_rejects_false_future_and_malformed(
    tmp_path: Path, override_line: str
) -> None:
    """C2: [exclude-newer-package] entries must be non-future ISO-8601 UTC timestamps."""
    errors = _uv_errors(tmp_path, uv_toml=f"\n[exclude-newer-package]\n{override_line}\n")
    assert len(errors) == 1, errors
    assert "uv.toml [exclude-newer-package] xflock" in errors[0]


@pytest.mark.parametrize(
    ("where", "snippet", "expected_key"),
    [
        (
            "uv.toml",
            '\n[extra-build-variables]\nxflock = { PYTHONPATH = "/tmp" }\n',
            "extra-build-variables",
        ),
        (
            "pyproject.toml [tool.uv]",
            '\n[tool.uv.extra-build-variables]\nxflock = { PYTHONPATH = "/tmp" }\n',
            "extra-build-variables",
        ),
        ("uv.toml", "\nno-build-isolation = true\n", "no-build-isolation"),
        (
            "pyproject.toml [tool.uv]",
            "\n[tool.uv]\nno-build-isolation = true\n",
            "no-build-isolation",
        ),
        ("uv.toml", '\nno-build-isolation-package = ["xflock"]\n', "no-build-isolation-package"),
        (
            "pyproject.toml [tool.uv]",
            '\n[tool.uv]\nno-build-isolation-package = ["xflock"]\n',
            "no-build-isolation-package",
        ),
        ("uv.toml", '\nallow-insecure-host = ["example.invalid"]\n', "allow-insecure-host"),
        (
            "pyproject.toml [tool.uv]",
            '\n[tool.uv]\nallow-insecure-host = ["example.invalid"]\n',
            "allow-insecure-host",
        ),
        ("uv.toml", '\n[[index]]\nurl = "https://evil.invalid/simple"\n', "index"),
        (
            "pyproject.toml [tool.uv]",
            '\n[[tool.uv.index]]\nurl = "https://evil.invalid/simple"\n',
            "index",
        ),
        ("uv.toml", '\ndefault-index = "https://evil.invalid/simple"\n', "default-index"),
        (
            "pyproject.toml [tool.uv]",
            '\n[tool.uv]\ndefault-index = "https://evil.invalid/simple"\n',
            "default-index",
        ),
        ("uv.toml", '\nindex-url = "https://evil.invalid/simple"\n', "index-url"),
        (
            "pyproject.toml [tool.uv]",
            '\n[tool.uv]\nindex-url = "https://evil.invalid/simple"\n',
            "index-url",
        ),
        ("uv.toml", '\nextra-index-url = ["https://evil.invalid/simple"]\n', "extra-index-url"),
        (
            "pyproject.toml [tool.uv]",
            '\n[tool.uv]\nextra-index-url = ["https://evil.invalid/simple"]\n',
            "extra-index-url",
        ),
        ("uv.toml", '\nfind-links = ["/tmp/wheels"]\n', "find-links"),
        ("pyproject.toml [tool.uv]", '\n[tool.uv]\nfind-links = ["/tmp/wheels"]\n', "find-links"),
        ("uv.toml", '\n[pip]\nindex-url = "https://evil.invalid/simple"\n', "pip"),
        (
            "pyproject.toml [tool.uv]",
            '\n[tool.uv.pip]\nindex-url = "https://evil.invalid/simple"\n',
            "pip",
        ),
        ("pyproject.toml [tool.uv]", "\n[tool.uv]\nexclude-newer = false\n", "exclude-newer"),
        (
            "pyproject.toml [tool.uv]",
            "\n[tool.uv.exclude-newer-package]\nxflock = false\n",
            "exclude-newer-package",
        ),
    ],
)
def test_forbidden_uv_build_index_and_cool_off_settings_fail(
    tmp_path: Path, where: str, snippet: str, expected_key: str
) -> None:
    """C2 + A9: unlocked build settings, custom indices, and [tool.uv] cool-off overrides fail."""
    if where == "uv.toml":
        errors = _uv_errors(tmp_path, uv_toml=snippet)
    else:
        errors = _uv_errors(tmp_path, pyproject_tail=snippet)
    assert any(f"{where} {expected_key} must not be set" in e for e in errors), errors


def test_build_system_missing_empty_requires_or_backend_path_fails(tmp_path: Path) -> None:
    """C2: [build-system] must exist with non-empty requires and no backend-path."""
    no_build = '[project]\nname = "demo"\ndependencies = ["xflock>=0.1.1"]\n'
    assert any(
        "must declare a [build-system]" in e for e in _gate_errors(tmp_path, no_build, _PYPI_LOCK)
    )

    empty_req = _project(requires="[]")
    assert any("non-empty list" in e for e in _gate_errors(tmp_path, empty_req, _PYPI_LOCK))

    backend_path = (
        '[build-system]\nrequires = ["hatchling==1.31.0"]\n'
        'build-backend = "hatchling.build"\nbackend-path = ["."]\n\n'
        '[project]\nname = "demo"\ndependencies = ["xflock>=0.1.1"]\n'
    )
    assert any("backend-path" in e for e in _gate_errors(tmp_path, backend_path, _PYPI_LOCK))


def test_comment_probe_key_collision_cannot_bypass_allow_comment_check(tmp_path: Path) -> None:
    """B5: pre-existing top-level supply-chain-comment-probe key does not defeat comment probing."""
    pyproject = "supply-chain-comment-probe = 1\n\n" + _project(
        f'\ndescription = """\n{_ALLOW}\n"""\n[tool.uv.sources]\n'
        f'xflock = {{ git = "https://github.com/jlevy/xflock", rev = "{_SHA}" }}\n'
    )
    lock_source = f'git = "https://github.com/jlevy/xflock?rev={_SHA}#{_SHA}"'
    errors = _gate_errors(tmp_path, pyproject, lock_source)
    assert [e.split(" must ")[0] for e in errors] == [
        "pyproject.toml [tool.uv.sources] xflock",
        "uv.lock xflock",
    ]


@pytest.mark.parametrize(
    "bad_git_url",
    [
        "https://",
        "https:///path/only",
        r"https://github.com\jlevy\xflock",
        "https://github.com/jlevy/xflock ",
        "https://github.com/jlevy/\txflock",
        "https://user@example.invalid/jlevy/xflock",
    ],
    ids=["empty host", "slash only", "backslash", "trailing space", "tab control", "userinfo"],
)
def test_git_pin_rejects_malformed_urls(tmp_path: Path, bad_git_url: str) -> None:
    """C6: _git_pin validates git URLs with urlsplit and rejects malformed/control inputs."""
    escaped = bad_git_url.replace("\\", "\\\\").replace("\t", "\\t")
    pyproject = _project(
        f'\n{_ALLOW}\n[tool.uv.sources]\nxflock = {{ git = "{escaped}", rev = "{_SHA}" }}\n'
    )
    lock_source = f'git = "{escaped}?rev={_SHA}#{_SHA}"'
    errors = _gate_errors(tmp_path, pyproject, lock_source)
    assert [e.split(" must ")[0] for e in errors] == [
        "pyproject.toml [tool.uv.sources] xflock",
        "uv.lock xflock",
    ]
