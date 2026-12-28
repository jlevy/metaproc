---
type: is
id: is-01mawz0jvmmt7f9gk4x1r4jt67
title: "PR #143 C3: Unbounded decompression and Pydantic input_value leakage in _read_decision wired into agent retry loop"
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
created_at: 2026-12-27T23:57:42.643Z
updated_at: 2026-12-28T00:41:04.992Z
started_at: 2026-12-28T00:01:20.342Z
closed_at: 2026-12-28T00:41:04.991Z
close_reason: Fixed in 7d380be (C3)
resolution: null
duplicate_of: null
---
PR #143 Review C (Medium) https://github.com/jlevy/metaproc/pull/143#pullrequestreview-6524352393
Location: src/metaproc/engine/repeat.py:173-185,260-275
