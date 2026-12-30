---
type: is
id: is-01m46rgjma6cxb5skf2s64z60a
title: Preserve mapped-agent batch-size fallback under the shared run pool
kind: bug
status: closed
priority: 2
version: 4
delegate: codex@spud10.local
labels: []
dependencies: []
hold: null
hold_until: null
review: null
created_at: 2026-10-05T19:26:38.206Z
updated_at: 2026-12-30T15:34:35.401Z
started_at: 2026-10-05T19:27:12.011Z
closed_at: 2026-12-30T15:34:35.401Z
close_reason: "Landed in commit 492969a (fix: preserve mapped admission limits and retire cancelled retries) with regression tests in tests/test_adaptive_leaf_admission.py and tests/test_run_process.py"
resolution: null
duplicate_of: null
---

## Notes

Review reproduced batch_size=1 admitting three concurrent mapped-agent subprocesses when no run maximum was supplied. Two sibling mapped schedulers now retain their local batch-size fallback while sharing the run controller. An explicit run maximum overrides batch size; authored step ceilings and adapter/profile limits still bound admission. Consumers checked: _execute_fan_out_step, _run_agent_pool fill capacity, RunPool global permits, and sibling step schedulers. The four-case provider-free subprocess regression failed on the batch fallback before the fix and passes after it. Lower-layer fix awaits review, commit, and CI.
