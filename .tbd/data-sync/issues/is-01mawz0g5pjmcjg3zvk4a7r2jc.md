---
type: is
id: is-01mawz0g5pjmcjg3zvk4a7r2jc
title: "PR #143 B2: validate_spec_placeholders leaks deferred fan-out/runtime variables into preserve_outputs and run_repeated diverges on run.variant"
kind: bug
status: closed
priority: 1
version: 3
delegate: antigravity-4549dedd@spud10.local
labels: []
dependencies: []
parent_id: is-01mawz0b19ghyd4cysv0em9s85
hold: null
hold_until: null
review: null
created_at: 2026-12-27T23:57:39.893Z
updated_at: 2026-12-28T00:41:00.104Z
started_at: 2026-12-28T00:01:10.040Z
closed_at: 2026-12-28T00:41:00.104Z
close_reason: Fixed in 7d380be (B2)
resolution: null
duplicate_of: null
---
PR #143 Review B (High) https://github.com/jlevy/metaproc/pull/143#pullrequestreview-6524240247
Location: src/metaproc/engine/placeholders.py:261-271, src/metaproc/engine/repeat.py:240-250, src/metaproc/commands/run_process.py:3737-3740,6595-6606
