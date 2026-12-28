---
type: is
id: is-01max9wfvycav54dbzddemjmhw
title: "Layer 2: Harden orchestrator_lease (#136) and rewrite host_admission on xflock"
kind: task
status: closed
priority: 1
version: 3
labels: []
dependencies: []
parent_id: is-01max9wf5y37x5h9spe6fd3m5m
review: null
created_at: 2026-12-28T03:07:42.845Z
updated_at: 2026-12-28T04:32:23.749Z
closed_at: 2026-12-28T04:32:23.749Z
close_reason: "Implemented, reviewed, and verified 4/4 CI green in Stack #149 (PR #147 @ 381d316, PR #148 @ 0df52c6, Closes #136); ready for merge confirmation"
resolution: null
duplicate_of: null
---
Add lean (~130 LOC) psutil + boot_id/pidns process_liveness helper, fix #136 orchestrator_lease defects (fatal heartbeat lease-loss cancellation in run_process, liveness-before-expiry & monotonic cross-host staleness, fork token reset), rewrite host_admission.py cleanly on one xflock + atomic slots.json (net deletion vs main, zero _lock_fs.py), and leave metaproc kill untouched except LockLostError catch.
