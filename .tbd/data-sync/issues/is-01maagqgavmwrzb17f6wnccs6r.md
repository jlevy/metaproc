---
type: is
id: is-01maagqgavmwrzb17f6wnccs6r
title: "Finalize and land Stack #139 (#137/#138/#141) on released strif v4.0.0 and schedule post-merge deduplication"
kind: epic
status: open
priority: 1
version: 8
labels: []
dependencies: []
child_order_hints:
  - is-01maagqgr8c39gfv6c89z191ha
  - is-01maagqhag122j23kdw4wtbrtq
  - is-01maagqhp2kjjwbyv6tgcggcff
  - is-01maagqj22pmvdggthg3yfhw26
  - is-01maagqjh26kdc4kvqf7n44x5x
  - is-01maagqjwwvgt5ds80hhd0kzyc
created_at: 2026-12-20T20:01:45.306Z
updated_at: 2026-12-20T20:53:34.851Z
---
HOLD implementation until jlevy/strif#17 + its stacked Layer 2 (docs/mkdir-lock-v1-spec) & Layer 3 (refactor/mkdir-lock-v1-impl) PRs merge and strif v4.0.0 publishes to PyPI. Maps all pre-merge cleanups for Stack #139 (#137 @ 67860e24, #138 @ 5dae406c, #141 @ a96055b2) adopting the unified token-named owner-file mkdir_lock/v1.0 design, plus cleanly separated post-merge simplification follow-ups. Related: mp-akhb, mp-mkdt, strif-3l22, strif-559n, strif-8kyh.
