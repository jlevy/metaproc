---
type: is
id: is-01m9r5wbhvq92dqbwhcfasgh9n
title: Harden mkdir_lock, orchestrator_lease, and host_admission against ABA races and split-brain (#136)
kind: bug
status: in_progress
priority: 1
version: 2
delegate: antigravity-97220417@macbookpro
labels: []
dependencies: []
hold: null
hold_until: null
created_at: 2026-12-13T17:05:49.996Z
updated_at: 2026-12-13T17:05:59.792Z
started_at: 2026-12-13T17:05:59.790Z
---
Tracks https://github.com/jlevy/metaproc/issues/136: shared scoped process liveness helper, owner-generation directory + release-by-rename + deterministic quarantine in mkdir_lock.py, lease-loss abort + scoped liveness + fork reset in orchestrator_lease.py and run_process.py, and symlink-safe release/reclaim + pinned record_child in host_admission.py.
