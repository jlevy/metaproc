---
type: is
id: is-01mawz0frv5p8mw89damzyd3bw
title: "PR #143 B1: Retryable decision_stamp CLIError triggers uncaught AttemptTerminalConflictError on Attempt 2 leaving status.yaml running"
kind: bug
status: closed
priority: 0
version: 3
delegate: antigravity-4549dedd@spud10.local
labels: []
dependencies: []
parent_id: is-01mawz0b19ghyd4cysv0em9s85
hold: null
hold_until: null
review: null
created_at: 2026-12-27T23:57:39.482Z
updated_at: 2026-12-28T00:40:59.226Z
started_at: 2026-12-28T00:01:08.682Z
closed_at: 2026-12-28T00:40:59.226Z
close_reason: Fixed in 7d380be (B1)
resolution: null
duplicate_of: null
---
PR #143 Review B (Blocker) https://github.com/jlevy/metaproc/pull/143#pullrequestreview-6524240247
Location: src/metaproc/engine/repeat.py:93-108,146-186, src/metaproc/commands/run_process.py:3861-3862,6675-6688
