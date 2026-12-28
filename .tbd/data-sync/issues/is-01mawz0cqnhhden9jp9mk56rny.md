---
type: is
id: is-01mawz0cqnhhden9jp9mk56rny
title: "PR #143 A4: check_repeat_spend_cap reports repeat stops as items not dispatched and fabricates not_dispatched=1 when max_iterations unset"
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
created_at: 2026-12-27T23:57:36.371Z
updated_at: 2026-12-28T00:40:55.096Z
started_at: 2026-12-28T00:01:01.735Z
closed_at: 2026-12-28T00:40:55.096Z
close_reason: Fixed in 7d380be (A4)
resolution: null
duplicate_of: null
---
PR #143 Review A (Medium) https://github.com/jlevy/metaproc/pull/143#pullrequestreview-6524044365
Location: src/metaproc/engine/spend_cap.py:257, src/metaproc/commands/status.py:217-220, 368
