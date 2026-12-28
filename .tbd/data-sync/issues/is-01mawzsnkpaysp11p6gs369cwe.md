---
type: is
id: is-01mawzsnkpaysp11p6gs369cwe
title: "PR #145 A5: acquire_lease calls _remember_owned_lease before _LeaseWriteLock.__exit__ succeeds"
kind: bug
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawzrnbdvhzxkwv6ghdxysjn
review: null
created_at: 2026-12-28T00:11:24.661Z
updated_at: 2026-12-28T00:45:45.807Z
closed_at: 2026-12-28T00:45:45.806Z
close_reason: "Fixed in a9ff4c30fb6647d7b45c1516bced3f048a84eda9 on feat/adopt-xflock (PR #145); CI run 52196463840 4/4 green."
resolution: null
duplicate_of: null
---
PR #145 finding A5 (Medium) at orchestrator_lease.py:533-536. Review: https://github.com/jlevy/metaproc/pull/145#pullrequestreview-6524427434
