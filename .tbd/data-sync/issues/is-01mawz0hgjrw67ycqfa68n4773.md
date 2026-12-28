---
type: is
id: is-01mawz0hgjrw67ycqfa68n4773
title: "PR #143 B6: test_decision_stamp_detects_same_tick_equal_length_in_place_rewrite passes without SHA-256 because os.utime updates st_ctime_ns"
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
created_at: 2026-12-27T23:57:41.265Z
updated_at: 2026-12-28T00:41:02.782Z
started_at: 2026-12-28T00:01:15.186Z
closed_at: 2026-12-28T00:41:02.782Z
close_reason: Fixed in 7d380be (B6)
resolution: null
duplicate_of: null
---
PR #143 Review B (Medium) https://github.com/jlevy/metaproc/pull/143#pullrequestreview-6524240247
Location: tests/test_repeat.py:1046-1067
