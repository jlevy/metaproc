---
type: is
id: is-01mawzswmgt76bj61qx8b446k2
title: "PR #145 C4: Ensure credential/auth-pool parent dirs are created 0o700 before xflock"
kind: bug
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawzrnbdvhzxkwv6ghdxysjn
review: null
created_at: 2026-12-28T00:11:31.855Z
updated_at: 2026-12-28T00:45:59.831Z
closed_at: 2026-12-28T00:45:59.831Z
close_reason: "Fixed in a9ff4c30fb6647d7b45c1516bced3f048a84eda9 on feat/adopt-xflock (PR #145); CI run 52196463840 4/4 green."
resolution: null
duplicate_of: null
---
PR #145 finding C4 (Medium) at credential_pool.py:949,1028 & slot_coordinator.py:249. Review: https://github.com/jlevy/metaproc/pull/145#pullrequestreview-6524581218
