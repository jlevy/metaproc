---
type: is
id: is-01mawzsr67sb45cke5a4wcwj1g
title: "PR #145 B1: LeaseHeartbeat._heartbeat_loop treats LockLostError as transient retryable error"
kind: bug
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawzrnbdvhzxkwv6ghdxysjn
review: null
created_at: 2026-12-28T00:11:27.301Z
updated_at: 2026-12-28T00:45:51.686Z
closed_at: 2026-12-28T00:45:51.686Z
close_reason: "Fixed in a9ff4c30fb6647d7b45c1516bced3f048a84eda9 on feat/adopt-xflock (PR #145); CI run 52196463840 4/4 green."
resolution: null
duplicate_of: null
---
PR #145 finding B1 (High) at orchestrator_lease.py:664-685. Review: https://github.com/jlevy/metaproc/pull/145#pullrequestreview-6524500207
