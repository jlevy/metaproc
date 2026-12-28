---
type: is
id: is-01mawzstcw4x9mt8ba44x2mm12
title: "PR #145 B6: timeout=0.0 skips _maybe_prune_expired_sidecars on retry_later.yaml.lock"
kind: task
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawzrnbdvhzxkwv6ghdxysjn
review: null
created_at: 2026-12-28T00:11:29.562Z
updated_at: 2026-12-28T00:45:55.996Z
closed_at: 2026-12-28T00:45:55.996Z
close_reason: "Declined: short-lived per-run retry_later checkpoints (bounded by max_retries) intentionally keep documented zero-wait timeout=0.0 try-lock semantics."
resolution: null
duplicate_of: null
---
PR #145 finding B6 (Suggestion) at resume_daemon.py:156. Review: https://github.com/jlevy/metaproc/pull/145#pullrequestreview-6524500207
