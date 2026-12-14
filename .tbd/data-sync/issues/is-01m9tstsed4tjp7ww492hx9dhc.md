---
type: is
id: is-01m9tstsed4tjp7ww492hx9dhc
title: Simplify directory locking & host admission to 1-syscall rename protocol and prepare for strif upgrade
kind: epic
status: open
priority: 1
version: 6
labels: []
dependencies: []
child_order_hints:
  - is-01m9tstwzpfr7rmvtcy0bj4pf3
  - is-01m9tsv0mvf19g2z0kqd3cdxdd
  - is-01m9tsv4r9crb1s9wfxcysydmk
  - is-01m9vcpjh5hfmdykbgvvs5sc54
  - is-01m9vcpkzt75w2905xw695zh7d
created_at: 2026-12-14T17:32:59.182Z
updated_at: 2026-12-14T23:02:45.487Z
---
Follow-up cleanup stack on PR #137 (https://github.com/jlevy/metaproc/pull/137, issue #136) eliminating ~72% (~1,400 LOC) of avoidable legacy compatibility code while keeping identical or stronger reliability invariants. Full primary-source research and invariants: https://github.com/jlevy/tbd/blob/main/docs/project/research/current/research-2026-12-13-file-locking-and-concurrency.md and bundled guideline https://github.com/jlevy/tbd/pull/387. Caller audit confirmed all 7 src/metaproc callers fit fail-closed proven-dead-only reclaim (0 callers of is_stale; claimed_items.py was the only numeric stale_after=60.0 caller; open PR #117 finalization_lock.py only wrote <lock>/owner because old mkdir_lock lacked owner metadata and dead-PID reclaim).
