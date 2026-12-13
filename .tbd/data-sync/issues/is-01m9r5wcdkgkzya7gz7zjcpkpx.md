---
type: is
id: is-01m9r5wcdkgkzya7gz7zjcpkpx
title: Fix concurrency and liveness defects across slot_coordinator, claimed_items, overrides, credential_pool, kill, pulse, status, and JSONL loggers
kind: bug
status: closed
priority: 1
version: 3
delegate: antigravity-97220417@macbookpro
labels: []
dependencies: []
hold: null
hold_until: null
review: null
created_at: 2026-12-13T17:05:51.026Z
updated_at: 2026-12-13T21:36:12.831Z
started_at: 2026-12-13T17:06:00.196Z
closed_at: 2026-12-13T21:36:12.831Z
close_reason: "Implemented and verified in PR #137 (HEAD 702673de37a9ed0e7ff76f5847d45998ce4ef240); all 4 CI checks green."
resolution: null
duplicate_of: null
---
Additional high/medium concurrency and process-liveness defects discovered during the #136 audit: SlotLease token-bound V-B lock release with stale_after=None; claimed_items clear lock + FileNotFoundError guard; overrides mkdir_lock around upsert/clear; credential_pool stronger etag with st_ino + SHA-256 and deletion guard; scoped liveness in kill/pulse/runpool status; threading.Lock on JSONL event loggers.
