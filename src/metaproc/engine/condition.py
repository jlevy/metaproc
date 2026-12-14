"""Equality predicates for conditional outputs and step repetition.

A tiny grammar: equality against a resolved variable, with the RHS optionally
quoted. Ported from the retired ``packet_manifest.form_is_active`` helper.
"""

from __future__ import annotations

import re

_EQUALITY_CONDITION = re.compile(
    r"""^\s*
    (?P<variable>[A-Za-z_][A-Za-z0-9_]*)
    \s*==\s*
    (?:
        '(?P<single_quoted>[^']*)'
        |"(?P<double_quoted>[^"]*)"
        |(?P<unquoted>[A-Za-z0-9_.:/-]+)
    )
    \s*$""",
    re.VERBOSE,
)


def parse_condition(condition: str) -> tuple[str, str]:
    """Split a supported predicate into its variable name and literal value."""
    match = _EQUALITY_CONDITION.fullmatch(condition)
    if match is None:
        raise ValueError(f"expected NAME == value with an optional quoted value, got {condition!r}")
    expected = next(
        value
        for value in (
            match.group("single_quoted"),
            match.group("double_quoted"),
            match.group("unquoted"),
        )
        if value is not None
    )
    return match.group("variable"), expected


def output_is_active(
    condition: str | None,
    variables: dict[str, str] | None = None,
) -> bool:
    """Unconditional outputs are always active. Missing variables match nothing."""
    if not condition:
        return True
    if variables is None:
        return False
    try:
        name, expected = parse_condition(condition)
    except ValueError as exc:
        raise NotImplementedError(f"unsupported ProcessOutput.condition: {exc}") from exc
    return variables.get(name) == expected
