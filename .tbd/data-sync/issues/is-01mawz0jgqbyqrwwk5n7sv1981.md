---
type: is
id: is-01mawz0jgqbyqrwwk5n7sv1981
title: "PR #143 C2: _preserve allows expanded .. templates and agent-planted directory symlinks to write into .state/.logs and leaves repeat_producers unvalidated"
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
created_at: 2026-12-27T23:57:42.294Z
updated_at: 2026-12-28T00:41:04.419Z
started_at: 2026-12-28T00:01:19.152Z
closed_at: 2026-12-28T00:41:04.419Z
close_reason: Fixed in 7d380be (C2)
resolution: null
duplicate_of: null
---
PR #143 Review C (High) https://github.com/jlevy/metaproc/pull/143#pullrequestreview-6524352393
Location: src/metaproc/engine/repeat.py:240-256, src/metaproc/models/runtime.py:302
