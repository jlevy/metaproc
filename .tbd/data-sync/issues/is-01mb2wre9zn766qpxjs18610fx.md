---
type: is
id: is-01mb2wre9zn766qpxjs18610fx
title: Upgrade xflock to v0.3.0 (f02 format and ergonomics)
kind: task
status: closed
priority: 1
version: 4
labels: []
dependencies: []
review: null
created_at: 2026-12-30T07:13:45.276Z
updated_at: 2026-12-30T15:02:40.743Z
closed_at: 2026-12-30T15:02:40.743Z
close_reason: "Merged PR #161 (xflock v0.3.0 upgrade) onto main"
resolution: null
duplicate_of: null
---
Upgrade xflock dependency from 0.2.0 to 0.3.0 across pyproject.toml, uv.toml, uv.lock, SUPPLY-CHAIN-SECURITY.md, all src/metaproc/ lock call sites, tests, and shipped/repo documentation. Adopt f02 container semantics, cancel_event, private=True on credential/settings locks, release_command(), and clean_xflock contract tests.

## Notes

Opened PR #161 (head b43f9d6b7a2665a6c201a172709e91b8b61b3e61) with verified Metabrowser guided-review; local make verify and 4/4 GitHub Actions CI checks green. Awaiting merge confirmation.
