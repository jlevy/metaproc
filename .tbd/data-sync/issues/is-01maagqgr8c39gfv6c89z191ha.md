---
type: is
id: is-01maagqgr8c39gfv6c89z191ha
title: "Adopt released PyPI xflock>=0.1.0 in Stack #139 and replace io/mkdir_lock.py"
kind: task
status: closed
priority: 1
version: 6
labels: []
dependencies:
  - type: blocks
    target: is-01maagqhag122j23kdw4wtbrtq
parent_id: is-01maagqgavmwrzb17f6wnccs6r
child_order_hints:
  - is-01mawzrnbdvhzxkwv6ghdxysjn
review: null
created_at: 2026-12-20T20:01:45.736Z
updated_at: 2026-12-28T03:07:41.997Z
closed_at: 2026-12-28T03:07:41.997Z
close_reason: "Superseded by fresh ground-up xflock stack built directly on main (abandoned +14.2k-LOC Stack #146)."
resolution: null
duplicate_of: null
---
HOLD until jlevy/xflock v0.1.0 publishes to PyPI. Add xflock>=0.1.0 to pyproject.toml, add first-party cooldown exemption in uv.toml per SUPPLY-CHAIN-SECURITY.md, relock uv.lock from PyPI, replace all 7 io/mkdir_lock.py call sites directly with xflock public API (xflock, acquire_xflock, release_xflock, XfLock, LockTimeoutError, LockLostError, ForeignEntriesLeftoverError), delete io/mkdir_lock.py, link xflock docs/xflock-reference.md at v0.1.0 tag, verify .<name>.locktmp/ sidecars against test_layout_golden.py, and verify 4/4 CI including distribution.

## Notes

Implemented on branch feat/adopt-xflock (commit 334c3fc9956bc46f5e7da03029d991d6228986aa), PR #145, Layer 3 of formal Stack #146 (#137 -> #138 -> #145; replaces old Stack #139 which trapped closed #141). 4/4 GitHub CI green (run 52186295880), 6,536 passed locally + 127 C-emitter passed. Pending formal Senior/Correctness/Security reviews before Stack #146 merge.
