---
type: is
id: is-01mawzswzb0t10y2nk9yqmgzjb
title: "PR #145 C5: Enforce caller-ownership check before running xflock in clear_orchestrator_lease_in"
kind: bug
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawzrnbdvhzxkwv6ghdxysjn
review: null
created_at: 2026-12-28T00:11:32.201Z
updated_at: 2026-12-28T00:46:00.713Z
closed_at: 2026-12-28T00:46:00.713Z
close_reason: "Fixed in a9ff4c30fb6647d7b45c1516bced3f048a84eda9 on feat/adopt-xflock (PR #145); CI run 52196463840 4/4 green."
resolution: null
duplicate_of: null
---
PR #145 finding C5 (Medium) at orchestrator_lease.py:274-327 & kill.py:345-380. Review: https://github.com/jlevy/metaproc/pull/145#pullrequestreview-6524581218
