"""Check local Markdown links and heading anchors without fetching external URLs."""

from __future__ import annotations

import html
import re
import unicodedata
from functools import cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
SKIP_PARTS = {
    ".agents",
    ".claude",
    ".codex",
    ".git",
    ".tbd",
    ".venv",
    # Where `tbd shortcut checkout-third-party-repo` clones a dependency's source to
    # read it. Gitignored, frequently present, and not this repository's prose: another
    # project's broken relative links are not this gate's business, and letting them
    # fail it makes the documented workflow unusable.
    "attic",
    "dist",
    "node_modules",
    "__pycache__",
}
SKIP_ROOTS = (Path("tests/fixtures"),)
MARKDOWN_LINK = re.compile(r"!?\[[^\]]*\]\(([^)\n]+)\)")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_INLINE_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]+\)")
_INLINE_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]+\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_UNDERSCORE_EMPHASIS_RE = re.compile(r"(?<![\w])_([^_]+)_(?![\w])")


def _strip_frontmatter(lines: list[str]) -> list[str]:
    if not lines or lines[0].strip() != "---":
        return lines
    for index in range(1, len(lines)):
        if lines[index].strip() in ("---", "..."):
            return lines[index + 1 :]
    return lines


def _update_fence_state(
    line: str, fence_char: str | None, fence_len: int
) -> tuple[bool, str | None, int]:
    """Advance CommonMark fenced-code-block state; return ``(is_fence_line, char, length)``."""
    match = _FENCE_RE.match(line)
    if not match:
        return False, fence_char, fence_len
    marker, rest = match.group(1), match.group(2)
    if fence_char is None:
        # Per CommonMark, a backtick fence's info string cannot contain backticks
        # (e.g. ```inline``` text is an inline code span, not a fenced block).
        if marker[0] == "`" and "`" in rest:
            return False, None, 0
        return True, marker[0], len(marker)
    # A closing fence must match the opening character, be at least as long,
    # and carry only optional trailing whitespace.
    if marker[0] == fence_char and len(marker) >= fence_len and not rest.strip():
        return True, None, 0
    return False, fence_char, fence_len


def _split_inline_code(text: str) -> list[tuple[bool, str]]:
    """Split *text* into ``(is_code, segment)`` parts with CommonMark balanced backticks."""
    parts: list[tuple[bool, str]] = []
    pos = 0
    length = len(text)
    buf_start = 0
    while pos < length:
        if text[pos] != "`":
            pos += 1
            continue
        run_end = pos
        while run_end < length and text[run_end] == "`":
            run_end += 1
        tick_len = run_end - pos
        search = run_end
        close_start = -1
        while search < length:
            idx = text.find("`", search)
            if idx == -1:
                break
            end = idx
            while end < length and text[end] == "`":
                end += 1
            if end - idx == tick_len:
                close_start = idx
                break
            search = end
        if close_start == -1:
            pos = run_end
            continue
        if pos > buf_start:
            parts.append((False, text[buf_start:pos]))
        code_body = text[run_end:close_start]
        if (
            len(code_body) >= 2
            and code_body.startswith(" ")
            and code_body.endswith(" ")
            and code_body.strip(" ")
        ):
            code_body = code_body[1:-1]
        parts.append((True, code_body))
        pos = close_start + tick_len
        buf_start = pos
    if buf_start < length:
        parts.append((False, text[buf_start:]))
    return parts


def _github_heading_slug(heading_text: str) -> str:
    """Compute a GitHub-Flavored Markdown heading anchor slug."""
    rendered_parts: list[str] = []
    for is_code, segment in _split_inline_code(heading_text):
        if is_code:
            rendered_parts.append(segment)
            continue
        cleaned = _INLINE_IMAGE_RE.sub("", segment)
        cleaned = _INLINE_LINK_RE.sub(r"\1", cleaned)
        cleaned = _HTML_TAG_RE.sub("", cleaned)
        cleaned = html.unescape(cleaned)
        cleaned = cleaned.replace("**", "").replace("__", "").replace("~~", "").replace("*", "")
        cleaned = _UNDERSCORE_EMPHASIS_RE.sub(r"\1", cleaned)
        rendered_parts.append(cleaned)
    combined = "".join(rendered_parts).strip().lower()
    out: list[str] = []
    for ch in combined:
        if ch == " ":
            out.append("-")
        elif ch in ("-", "_") or unicodedata.category(ch)[0] in ("L", "N", "M"):
            out.append(ch)
    return "".join(out)


def markdown_heading_slugs(text: str) -> frozenset[str]:
    """Return all GitHub-style heading anchor slugs defined in Markdown *text*."""
    lines = _strip_frontmatter(text.splitlines())
    slugs: set[str] = set()
    counts: dict[str, int] = {}
    fence_char: str | None = None
    fence_len = 0
    for line in lines:
        is_fence, fence_char, fence_len = _update_fence_state(line, fence_char, fence_len)
        if is_fence or fence_char is not None:
            continue
        heading_match = _HEADING_RE.match(line)
        if not heading_match:
            continue
        base = _github_heading_slug(heading_match.group(1))
        if not base:
            continue
        seen = counts.get(base, 0)
        counts[base] = seen + 1
        slugs.add(base if seen == 0 else f"{base}-{seen}")
    return frozenset(slugs)


@cache
def _cached_heading_slugs(path: Path) -> frozenset[str]:
    return markdown_heading_slugs(path.read_text(encoding="utf-8"))


def iter_markdown_links(text: str) -> list[tuple[int, str]]:
    """Return ``(line_number, raw_target)`` for inline links outside fenced/inline code."""
    results: list[tuple[int, str]] = []
    fence_char: str | None = None
    fence_len = 0
    for line_number, line in enumerate(text.splitlines(), start=1):
        is_fence, fence_char, fence_len = _update_fence_state(line, fence_char, fence_len)
        if is_fence or fence_char is not None:
            continue
        scrubbed = "".join(segment for is_code, segment in _split_inline_code(line) if not is_code)
        for match in MARKDOWN_LINK.finditer(scrubbed):
            results.append((line_number, match.group(1)))
    return results


def parse_local_link_target(root: Path, source: Path, raw_target: str) -> tuple[Path, str] | None:
    """Resolve a local Markdown link destination into ``(target_path, fragment)`` or ``None``."""
    target = raw_target.strip()
    if not target:
        return None
    if target.startswith("<"):
        closing = target.find(">")
        if closing != -1:
            target = target[1:closing]
    else:
        target = target.split(None, 1)[0]
    if not target or target.startswith("//"):
        return None
    if target.startswith("#"):
        return source, unquote(target[1:])
    split = urlsplit(target)
    if split.scheme:
        return None
    if not split.path:
        return (source, unquote(split.fragment)) if split.fragment else None
    raw_path = unquote(split.path)
    if raw_path.startswith("/"):
        resolved_target = root / raw_path.lstrip("/")
    else:
        resolved_target = source.parent / Path(raw_path)
    return resolved_target, unquote(split.fragment)


def check_local_markdown_links(root: Path = ROOT) -> list[str]:
    """Return missing local link targets and broken heading anchors in Markdown files."""
    _cached_heading_slugs.cache_clear()
    findings: list[str] = []
    resolved_root = root.resolve()
    for source in sorted(root.rglob("*.md")):
        relative = source.relative_to(root)
        if any(part in SKIP_PARTS for part in relative.parts) or any(
            relative.is_relative_to(skip_root) for skip_root in SKIP_ROOTS
        ):
            continue
        text = source.read_text(encoding="utf-8")
        for line, raw_target in iter_markdown_links(text):
            parsed = parse_local_link_target(root, source, raw_target)
            if parsed is None:
                continue
            target, fragment = parsed
            try:
                resolved_target = target.resolve()
                resolved_target.relative_to(resolved_root)
            except ValueError:
                findings.append(f"{relative}:{line}: local link escapes repository: {raw_target}")
                continue
            if not resolved_target.exists():
                findings.append(f"{relative}:{line}: missing local link target: {raw_target}")
                continue
            if fragment and resolved_target.is_file() and resolved_target.suffix.lower() == ".md":
                slugs = _cached_heading_slugs(resolved_target)
                if fragment.lower() not in slugs:
                    findings.append(
                        f"{relative}:{line}: missing heading anchor #{fragment} in "
                        f"{resolved_target.relative_to(resolved_root)}: {raw_target}"
                    )
    return findings


def main() -> int:
    findings = check_local_markdown_links()
    if findings:
        print("Local Markdown link check failed:")
        print("\n".join(f"- {finding}" for finding in findings))
        return 1
    print("Local Markdown link checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
