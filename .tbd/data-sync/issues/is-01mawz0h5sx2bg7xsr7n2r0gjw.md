---
type: is
id: is-01mawz0h5sx2bg7xsr7n2r0gjw
title: "PR #143 B5: check_repeat_spend_cap reports phase=in-run on same-cap resumes admitting zero passes and nested composite DispatchStopped is swallowed"
kind: bug
status: closed
priority: 2
version: 3
delegate: antigravity-4549dedd@spud10.local
labels: []
dependencies: []
parent_id: is-01mawz0b19ghyd4cysv0em9s85
hold: null
hold_until: null
review: null
created_at: 2026-12-27T23:57:40.920Z
updated_at: 2026-12-28T00:41:02.035Z
started_at: 2026-12-28T00:01:13.638Z
closed_at: 2026-12-28T00:41:02.035Z
close_reason: Fixed in 7d380be (B5)
resolution: null
duplicate_of: null
---
PR #143 Review B (Medium) https://github.com/jlevy/metaproc/pull/143#pullrequestreview-6524240247
Location: src/metaproc/engine/spend_cap.py:259, src/metaproc/commands/run_process.py:6608-6613,6991-6999
