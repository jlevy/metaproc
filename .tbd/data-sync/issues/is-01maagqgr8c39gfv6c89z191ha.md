---
type: is
id: is-01maagqgr8c39gfv6c89z191ha
title: Switch metaproc#141 from strif git pin to released PyPI strif>=4.0.0 and fix CI/distribution
kind: task
status: open
priority: 1
version: 2
labels: []
dependencies:
  - type: blocks
    target: is-01maagqhag122j23kdw4wtbrtq
parent_id: is-01maagqgavmwrzb17f6wnccs6r
created_at: 2026-12-20T20:01:45.736Z
updated_at: 2026-12-20T20:01:46.319Z
---
HOLD until strif v4.0.0 publishes to PyPI. Update pyproject.toml dependency to strif>=4.0.0, remove [tool.uv.sources] git pin and # supply-chain: allow-non-registry-source comment, add strif cooldown exemption in uv.toml per SUPPLY-CHAIN-SECURITY.md, relock uv.lock from PyPI, update 11 commit-pinned docs/mkdir-lock-reference.md URLs to the v4.0.0 tag, and verify CI/distribution (devtools/check_distribution.py --no-project) passes 4/4 green.
