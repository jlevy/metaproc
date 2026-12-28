---
type: is
id: is-01maagqgavmwrzb17f6wnccs6r
title: "Finalize and land Stack #139 (#137/#138 + xflock) on released xflock v0.1.0 and schedule post-merge deduplication"
kind: epic
status: closed
priority: 1
version: 11
labels: []
dependencies: []
child_order_hints:
  - is-01maagqgr8c39gfv6c89z191ha
  - is-01maagqhag122j23kdw4wtbrtq
  - is-01maagqhp2kjjwbyv6tgcggcff
  - is-01maagqj22pmvdggthg3yfhw26
  - is-01maagqjh26kdc4kvqf7n44x5x
  - is-01maagqjwwvgt5ds80hhd0kzyc
review: null
created_at: 2026-12-20T20:01:45.306Z
updated_at: 2026-12-28T03:07:41.988Z
closed_at: 2026-12-28T03:07:41.987Z
close_reason: "Superseded by fresh ground-up xflock stack built directly on main (abandoned +14.2k-LOC Stack #146)."
resolution: null
duplicate_of: null
---
HOLD implementation until jlevy/xflock v0.1.0 publishes to PyPI (PR #141 adopting strif.mkdir_lock was closed 2026-12-27 because mkdir_lock moved out of strif into standalone jlevy/xflock). Maps all pre-merge cleanups for Stack #139 (#137 @ 67860e24, #138 @ 5dae406c) adopting xflock f01 (owner-<token>.json, flat format tag, dotfile lock names, zero runtime deps, no STRIF_LOCK_INSTANCE_ID), plus cleanly separated post-merge simplification follow-ups.

## Notes

Stack moved from #139 to formal Stack #146 (#137 -> #138 -> #145) because closed #141 could not be removed from #139. PR #145 adopts released PyPI xflock==0.1.0 and passes 4/4 CI.
