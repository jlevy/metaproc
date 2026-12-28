---
type: is
id: is-01mawzsrxcaqwkhfphet0qrkzb
title: "PR #145 B2: Transient release OSError discards XfLock handle and self-deadlocks checkpoint"
kind: bug
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawzrnbdvhzxkwv6ghdxysjn
review: null
created_at: 2026-12-28T00:11:28.042Z
updated_at: 2026-12-28T00:45:52.485Z
closed_at: 2026-12-28T00:45:52.473Z
close_reason: "Fixed in a9ff4c30fb6647d7b45c1516bced3f048a84eda9 on feat/adopt-xflock (PR #145); CI run 52196463840 4/4 green."
resolution: null
duplicate_of: null
---
PR #145 finding B2 (Medium) at resume_daemon.py:155-177,263-291. Review: https://github.com/jlevy/metaproc/pull/145#pullrequestreview-6524500207
