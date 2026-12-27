---
type: is
id: is-01maagqgr8c39gfv6c89z191ha
title: "Adopt released PyPI xflock>=0.1.0 in Stack #139 and replace io/mkdir_lock.py"
kind: task
status: open
priority: 1
version: 3
labels: []
dependencies:
  - type: blocks
    target: is-01maagqhag122j23kdw4wtbrtq
parent_id: is-01maagqgavmwrzb17f6wnccs6r
created_at: 2026-12-20T20:01:45.736Z
updated_at: 2026-12-27T16:55:09.931Z
---
HOLD until jlevy/xflock v0.1.0 publishes to PyPI. Add xflock>=0.1.0 to pyproject.toml, add first-party cooldown exemption in uv.toml per SUPPLY-CHAIN-SECURITY.md, relock uv.lock from PyPI, replace all 7 io/mkdir_lock.py call sites directly with xflock public API (xflock, acquire_xflock, release_xflock, XfLock, LockTimeoutError, LockLostError, ForeignEntriesLeftoverError), delete io/mkdir_lock.py, link xflock docs/xflock-reference.md at v0.1.0 tag, verify .<name>.locktmp/ sidecars against test_layout_golden.py, and verify 4/4 CI including distribution.
