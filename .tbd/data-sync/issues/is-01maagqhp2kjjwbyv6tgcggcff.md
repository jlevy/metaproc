---
type: is
id: is-01maagqhp2kjjwbyv6tgcggcff
title: "Clean up Stack #139 PR metadata and land cleanly via squash/fold (#138 + #141)"
kind: task
status: open
priority: 1
version: 4
labels: []
dependencies:
  - type: blocks
    target: is-01maagqj22pmvdggthg3yfhw26
  - type: blocks
    target: is-01maagqjh26kdc4kvqf7n44x5x
  - type: blocks
    target: is-01maagqjwwvgt5ds80hhd0kzyc
parent_id: is-01maagqgavmwrzb17f6wnccs6r
created_at: 2026-12-20T20:01:46.689Z
updated_at: 2026-12-20T20:01:47.931Z
---
HOLD until C1 and C2 pass 4/4 CI. Fix stale PR bodies (#137 'Layer 1 of 2', #138 'Layer 2 of 2'), remove duplicate stack-review block from #138, remove stale A1/strif-wcoy open item from #141 stack-review, refresh Metabrowser guided/stack reviews, un-draft #141, and fold #138+#141 (or squash-merge Stack #139 together) upon user confirmation so main never lands #138's 5,397 dead interim mkdir_lock.py lines / incompatible owner.json format ahead of #141.
