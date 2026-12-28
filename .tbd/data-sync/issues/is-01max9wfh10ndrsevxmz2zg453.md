---
type: is
id: is-01max9wfh10ndrsevxmz2zg453
title: "Layer 1: Adopt xflock>=0.1.1, delete mkdir_lock.py, and fix concurrent writers"
kind: task
status: closed
priority: 1
version: 4
labels: []
dependencies:
  - type: blocks
    target: is-01max9wfvycav54dbzddemjmhw
parent_id: is-01max9wf5y37x5h9spe6fd3m5m
review: null
created_at: 2026-12-28T03:07:42.496Z
updated_at: 2026-12-28T04:32:23.738Z
closed_at: 2026-12-28T04:32:23.738Z
close_reason: "Implemented, reviewed, and verified 4/4 CI green in Stack #149 (PR #147 @ 381d316, PR #148 @ 0df52c6, Closes #136); ready for merge confirmation"
resolution: null
duplicate_of: null
---
Add xflock>=0.1.1 (PyPI 0.1.1, audited first-party cooldown exception), delete src/metaproc/io/mkdir_lock.py, migrate all 7 callers cleanly, fix LocalFilesystemBackend single-open etag & 0o700 dir, guard overrides.py, add threading.Lock to JSONL event loggers, and add lean contract/caller tests & deduplicated docs (no f01 repetition, no check_supply_chain scope creep).
