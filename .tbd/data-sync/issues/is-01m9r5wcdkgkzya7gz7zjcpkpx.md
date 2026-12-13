---
type: is
id: is-01m9r5wcdkgkzya7gz7zjcpkpx
title: Fix concurrency and liveness defects across slot_coordinator, claimed_items, overrides, credential_pool, kill, pulse, status, and JSONL loggers
kind: bug
status: in_progress
priority: 1
version: 2
delegate: antigravity-97220417@macbookpro
labels: []
dependencies: []
hold: null
hold_until: null
created_at: 2026-12-13T17:05:51.026Z
updated_at: 2026-12-13T17:06:00.197Z
started_at: 2026-12-13T17:06:00.196Z
---
Additional high/medium concurrency and process-liveness defects discovered during the #136 audit: SlotLease token-bound V-B lock release with stale_after=None; claimed_items clear lock + FileNotFoundError guard; overrides mkdir_lock around upsert/clear; credential_pool stronger etag with st_ino + SHA-256 and deletion guard; scoped liveness in kill/pulse/runpool status; threading.Lock on JSONL event loggers.
