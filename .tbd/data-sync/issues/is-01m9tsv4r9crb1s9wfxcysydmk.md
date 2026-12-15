---
type: is
id: is-01m9tsv4r9crb1s9wfxcysydmk
title: Upgrade metaproc to strif >= 4.0.0, replace mkdir_lock.py with strif.mkdir_lock, and reference strif file-locking docs
kind: task
status: open
priority: 2
version: 4
labels: []
dependencies: []
parent_id: is-01m9tstsed4tjp7ww492hx9dhc
created_at: 2026-12-14T17:33:10.782Z
updated_at: 2026-12-15T23:12:33.419Z
---
Follow-up once jlevy/strif#17 merges and strif v4.0.0 is released on PyPI: (1) upgrade strif dependency to >=4.0.0 (after 14-day supply-chain cool-off or approved override per SUPPLY-CHAIN-SECURITY.md); (2) replace src/metaproc/io/mkdir_lock.py with a thin shim or direct imports of strif.mkdir_lock (mkdir_lock, acquire_mkdir_lock, release_mkdir_lock, MkdirLock, LockTimeoutError, LOCK_OWNER_FILE_NAME) and simplify remaining lock helpers/tests accordingly; (3) remove any duplicated general file-locking research/rationale from metaproc docs and reference jlevy/strif docs/file-locking.md.

## Notes

Upstream PR: https://github.com/jlevy/strif/pull/17 exports mkdir_lock, acquire_mkdir_lock, release_mkdir_lock, MkdirLock, LockTimeoutError, and LOCK_OWNER_FILE_NAME (direct 1:1 drop-in for metaproc.io.mkdir_lock with zero local_file_lock). All 6 latent defects found during strif#17 Review B were also backported onto metaproc PR #138 (1127a31e). Ready to upgrade metaproc once strif#17 merges and releases.
