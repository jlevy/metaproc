---
type: is
id: is-01max9wf5y37x5h9spe6fd3m5m
title: "Clean ground-up concurrency hardening and xflock>=0.1.1 adoption (closes #136)"
kind: epic
status: closed
priority: 1
version: 5
labels: []
dependencies: []
child_order_hints:
  - is-01max9wfh10ndrsevxmz2zg453
  - is-01max9wfvycav54dbzddemjmhw
review: null
created_at: 2026-12-28T03:07:42.141Z
updated_at: 2026-12-28T04:32:23.754Z
closed_at: 2026-12-28T04:32:23.754Z
close_reason: "Implemented, reviewed, and verified 4/4 CI green in Stack #149 (PR #147 @ 381d316, PR #148 @ 0df52c6, Closes #136); ready for merge confirmation"
resolution: null
duplicate_of: null
---
Replace abandoned +14.2k-LOC Stack #146 with a lean, disciplined 2-layer stack directly on main: Layer 1 adopts xflock>=0.1.1 across all 7 lock callers (+ etag/override/event-logger fixes), deleting mkdir_lock.py; Layer 2 fixes all remaining #136 lease defects and rewrites host_admission.py cleanly on xflock + atomic slots.json with a lean psutil liveness helper and zero metaproc kill pidfd churn.
