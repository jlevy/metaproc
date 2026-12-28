---
type: is
id: is-01mawzsm9ax9dewkk5e8rzz0h4
title: "PR #145 A2: _LeaseWriteLock leaks /proc/self/fd alias on __exit__ and non-timeout __enter__ errors"
kind: bug
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawzrnbdvhzxkwv6ghdxysjn
review: null
created_at: 2026-12-28T00:11:23.305Z
updated_at: 2026-12-28T00:45:43.262Z
closed_at: 2026-12-28T00:45:43.262Z
close_reason: "Fixed in a9ff4c30fb6647d7b45c1516bced3f048a84eda9 on feat/adopt-xflock (PR #145); CI run 52196463840 4/4 green."
resolution: null
duplicate_of: null
---
PR #145 finding A2 (Medium) at orchestrator_lease.py:440-469. Review: https://github.com/jlevy/metaproc/pull/145#pullrequestreview-6524427434
