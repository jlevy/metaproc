"""Contracts for the repository-local Markdown link checker."""

from pathlib import Path

from devtools.check_links import check_local_markdown_links


def test_local_link_checker_reports_missing_targets_and_ignores_urls(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "present.md").write_text("# Present\n\n## Section\n")
    (docs / "index.md").write_text(
        "\n".join(
            [
                "## Local Heading",
                "[present](present.md#section)",
                "[root](/README.md)",
                "[external](https://example.com/missing)",
                "[anchor](#local-heading)",
                "[missing](absent.md)",
            ]
        )
    )
    (tmp_path / "README.md").write_text("# Root\n")

    findings = check_local_markdown_links(tmp_path)

    assert findings == ["docs/index.md:6: missing local link target: absent.md"]


def test_local_link_checker_validates_heading_anchors_and_ignores_code_blocks(
    tmp_path: Path,
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "target.md").write_text(
        "\n".join(
            [
                "---",
                "title: Target",
                "---",
                "# Target",
                "## `for_each`",
                "## Repeat",
                "## Repeat",
                "```markdown",
                "## Not A Real Heading",
                "```",
            ]
        )
    )
    (docs / "index.md").write_text(
        "\n".join(
            [
                "# Index",
                "[ok1](target.md#for_each)",
                "[ok2](target.md#repeat)",
                "[ok3](target.md#repeat-1)",
                "[bad-cross](target.md#not-a-real-heading)",
                "[bad-self](#missing-local)",
                "```markdown",
                "[ignored](missing.md#nope)",
                "```",
                "`[ignored-inline](missing.md#nope)`",
            ]
        )
    )

    findings = check_local_markdown_links(tmp_path)

    assert findings == [
        "docs/index.md:5: missing heading anchor #not-a-real-heading in docs/target.md: target.md#not-a-real-heading",
        "docs/index.md:6: missing heading anchor #missing-local in docs/index.md: #missing-local",
    ]


def test_local_link_checker_handles_gfm_slugs_fences_inline_code_and_titles(
    tmp_path: Path,
) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "x.png").write_bytes(b"")
    (docs / "my file.md").write_text(
        "\n".join(
            [
                "# My File",
                "## Why `bash -lc '! <cmd>'`?",
                "## `__init__`",
                "## _Italic_ Heading",
                "## ![icon](x.png) A &amp; B",
                "## Cafe\u0301",
                "```inline``` text does not start a fence",
                "## After Inline Backticks",
                "```markdown",
                "```python",
                "## Still Inside Fence",
                "```",
                "~~~markdown",
                "## Inside Tilde Fence",
                "~~~",
            ]
        ),
        encoding="utf-8",
    )
    (docs / "index.md").write_text(
        "\n".join(
            [
                "# Index",
                '[cmd](<my file.md#why-bash--lc--cmd> "title")',
                '[dunder](my%20file.md?raw=1#__INIT__\t"tab-title")',
                "[italic](<my file.md#italic-heading>)",
                "[entity](<my file.md#a--b>)",
                "[unicode](<my file.md#cafe%CC%81>)",
                "[after](<my file.md#after-inline-backticks>)",
                "[tel](tel:+15551234567)",
                "Use `` `[ignored](missing.md)` `` safely",
                "Use `` ` `` and [real-missing](missing.md) and `` ` ``",
                "[fenced](<my file.md#still-inside-fence>)",
                "[tilde](<my file.md#inside-tilde-fence>)",
            ]
        ),
        encoding="utf-8",
    )

    findings = check_local_markdown_links(tmp_path)

    assert findings == [
        "docs/index.md:10: missing local link target: missing.md",
        "docs/index.md:11: missing heading anchor #still-inside-fence in docs/my file.md: <my file.md#still-inside-fence>",
        "docs/index.md:12: missing heading anchor #inside-tilde-fence in docs/my file.md: <my file.md#inside-tilde-fence>",
    ]


def test_local_link_checker_skips_generated_agent_directories(tmp_path: Path) -> None:
    generated = tmp_path / ".agents" / "skills" / "example"
    generated.mkdir(parents=True)
    (generated / "SKILL.md").write_text("[managed](missing.md)\n")

    assert check_local_markdown_links(tmp_path) == []


def test_local_link_checker_skips_byte_exact_fixtures(tmp_path: Path) -> None:
    fixture = tmp_path / "tests" / "fixtures" / "captured"
    fixture.mkdir(parents=True)
    (fixture / "README.md").write_text("[captured](missing.md)\n")

    assert check_local_markdown_links(tmp_path) == []


def test_local_link_checker_rejects_targets_outside_repository(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside.md"
    outside.write_text("# Outside\n")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.md").write_text("[outside](../../outside.md)\n")

    assert check_local_markdown_links(tmp_path) == [
        "docs/index.md:1: local link escapes repository: ../../outside.md"
    ]
