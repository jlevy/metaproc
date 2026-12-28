---
type: is
id: is-01mawzsmve2tykq0jk3wys8qcc
title: "PR #145 A3: stuck_locks lifecycle/unbounded growth and non-timeout acquire OSError crashes"
kind: bug
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawzrnbdvhzxkwv6ghdxysjn
review: null
created_at: 2026-12-28T00:11:23.885Z
updated_at: 2026-12-28T00:45:44.158Z
closed_at: 2026-12-28T00:45:44.158Z
close_reason: "Fixed in a9ff4c30fb6647d7b45c1516bced3f048a84eda9 on feat/adopt-xflock (PR #145); CI run 52196463840 4/4 green."
resolution: null
duplicate_of: null
---
PR #145 finding A3 (Medium) at resume_daemon.py:144-180. Review: https://github.com/jlevy/metaproc/pull/145#pullrequestreview-6524427434
