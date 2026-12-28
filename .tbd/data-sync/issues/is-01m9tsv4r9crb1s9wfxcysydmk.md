---
type: is
id: is-01m9tsv4r9crb1s9wfxcysydmk
title: Adopt xflock>=0.1.0, replace mkdir_lock.py with xflock, and reference xflock docs
kind: task
status: closed
priority: 2
version: 6
labels: []
dependencies: []
parent_id: is-01m9tstsed4tjp7ww492hx9dhc
review: null
created_at: 2026-12-14T17:33:10.782Z
updated_at: 2026-12-28T03:07:42.015Z
closed_at: 2026-12-28T03:07:42.015Z
close_reason: "Superseded by fresh ground-up xflock stack built directly on main (abandoned +14.2k-LOC Stack #146)."
resolution: null
duplicate_of: null
---
Retargeted from strif>=4.0.0 to jlevy/xflock>=0.1.0 (PR #141 closed 2026-12-27). See mp-3vux / mp-dutp for the active Stack #139 adoption checklist.

## Notes

Upstream PR: https://github.com/jlevy/strif/pull/17 exports mkdir_lock, acquire_mkdir_lock, release_mkdir_lock, MkdirLock, LockTimeoutError, and LOCK_OWNER_FILE_NAME (direct 1:1 drop-in for metaproc.io.mkdir_lock with zero local_file_lock). All 6 latent defects found during strif#17 Review B were also backported onto metaproc PR #138 (1127a31e). Ready to upgrade metaproc once strif#17 merges and releases.
