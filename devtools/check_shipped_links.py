"""Fail any relative link in a shipped doc that escapes the shipped directory.

``devtools/check_links.py`` resolves local markdown links against the repository
root, so a document in ``src/metaproc/docs/`` linking ``../../../docs/development.md``
passes: the target exists in a checkout. It does not exist in the wheel, and the
documents in this directory are read from the wheel — that is the point of shipping
them. Every gate in the repository is blind to that difference.

The rule this enforces: a relative link in ``src/metaproc/docs/*.md`` must resolve
to a file inside ``src/metaproc/``. Everything under the package directory ships, and
at the same relative offset, so such a link resolves in a checkout and in an installed
wheel alike. Anything outside the package is either linked absolutely or written
around.

Absolute URLs are not checked here (nothing in the repository checks them), which
is a reason to prefer rewriting a link away over converting it to an absolute one.
"""

from __future__ import annotations

import sys
from pathlib import Path

from devtools.check_links import (
    iter_markdown_links,
    markdown_heading_slugs,
    parse_local_link_target,
)

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = ROOT / "src" / "metaproc"
SHIPPED_DIR = PACKAGE_DIR / "docs"


def check_shipped_links(
    shipped_dir: Path = SHIPPED_DIR, package_dir: Path = PACKAGE_DIR
) -> list[str]:
    """Return one finding per link that escapes ``package_dir``, is missing, or breaks an anchor."""
    findings: list[str] = []
    resolved_dir = package_dir.resolve()
    # Report paths relative to the repository root the package sits in, so findings
    # read the same under the real tree and under a test fixture.
    parents = resolved_dir.parents
    display_root = parents[1] if len(parents) > 1 else resolved_dir.parent
    slug_cache: dict[Path, frozenset[str]] = {}

    def _slugs_for(path: Path) -> frozenset[str]:
        if path not in slug_cache:
            slug_cache[path] = markdown_heading_slugs(path.read_text("utf-8"))
        return slug_cache[path]

    for source in sorted(shipped_dir.glob("*.md")):
        resolved_source = source.resolve()
        relative_source = resolved_source.relative_to(display_root)
        text = source.read_text("utf-8")
        for line_number, raw_target in iter_markdown_links(text):
            parsed = parse_local_link_target(display_root, resolved_source, raw_target)
            if parsed is None:
                continue
            target_path, fragment = parsed
            target = target_path.resolve()
            if target == resolved_source:
                if fragment and fragment.lower() not in _slugs_for(resolved_source):
                    findings.append(
                        f"{relative_source}:{line_number}: missing heading anchor "
                        f"#{fragment}: {raw_target}"
                    )
                continue
            if not target.is_relative_to(resolved_dir):
                findings.append(
                    f"{relative_source}:{line_number}: link escapes the package "
                    f"(dead in the wheel): {raw_target}"
                )
            elif not target.exists():
                findings.append(
                    f"{relative_source}:{line_number}: missing in-package link target: {raw_target}"
                )
            elif fragment and target.is_file() and target.suffix.lower() == ".md":
                if fragment.lower() not in _slugs_for(target):
                    findings.append(
                        f"{relative_source}:{line_number}: missing heading anchor "
                        f"#{fragment} in {target.relative_to(display_root)}: {raw_target}"
                    )
    return findings


def main() -> int:
    """Print findings and return a process exit code."""
    findings = check_shipped_links()
    if findings:
        sys.stderr.write("Shipped-doc link check failed:\n")
        for finding in findings:
            sys.stderr.write(f"- {finding}\n")
        return 1
    sys.stdout.write("Shipped-doc link checks passed.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
