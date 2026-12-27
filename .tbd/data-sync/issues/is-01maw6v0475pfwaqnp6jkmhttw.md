---
type: is
id: is-01maw6v0475pfwaqnp6jkmhttw
title: Bump uv toolchain pin from 0.12.3 to 0.13.10
kind: chore
status: closed
priority: 1
version: 3
labels: []
dependencies: []
review: null
created_at: 2026-12-27T16:55:13.798Z
updated_at: 2026-12-27T17:38:55.068Z
closed_at: 2026-12-27T17:38:55.068Z
close_reason: "PR #142 (chore/uv-0.13.10) opened and passing 4/4 CI"
resolution: null
duplicate_of: null
---
Update uv.toml required-version (>=0.13.0,<0.14), devtools/ensure-toolchain.sh (0.13.10 + verified SHA-256 checksums), CI/publish workflows, agent-toolchain-bootstrap.md, and test_supply_chain_check.py so local uv 0.13.10 and CI stay aligned.
