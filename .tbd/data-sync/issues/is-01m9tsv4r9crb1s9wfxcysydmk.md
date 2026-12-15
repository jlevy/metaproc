---
type: is
id: is-01m9tsv4r9crb1s9wfxcysydmk
title: Upgrade metaproc to strif with file_lock and delegate mkdir_lock to strif.dir_lock
kind: task
status: open
priority: 2
version: 3
labels: []
dependencies: []
parent_id: is-01m9tstsed4tjp7ww492hx9dhc
created_at: 2026-12-14T17:33:10.782Z
updated_at: 2026-12-15T01:31:54.008Z
---
Future follow-up once jlevy/strif merges and releases its zero-dependency file_lock module (dir_lock, acquire_dir_lock, DirLock, LockTimeoutError, local_file_lock). Follow SUPPLY-CHAIN-SECURITY.md (verify cool-off or first-party package exception in uv.toml + make audit), bump strif in pyproject.toml and uv.lock, replace src/metaproc/io/mkdir_lock.py internals with a thin re-export/wrapper over strif.dir_lock (preserving public names/diagnostics for callers and PR #117), update arch-file-io-utilities.md, and verify make verify. Reference: https://github.com/jlevy/tbd/blob/main/docs/project/research/current/research-2026-12-13-file-locking-and-concurrency.md and https://github.com/jlevy/tbd/pull/387.

## Notes

Upstream PR: https://github.com/jlevy/strif/pull/17 exports mkdir_lock, acquire_mkdir_lock, release_mkdir_lock, MkdirLock, LockTimeoutError, and LOCK_OWNER_FILE_NAME (direct 1:1 drop-in for metaproc.io.mkdir_lock with zero local_file_lock). All 6 latent defects found during strif#17 Review B were also backported onto metaproc PR #138 (1127a31e). Ready to upgrade metaproc once strif#17 merges and releases.
