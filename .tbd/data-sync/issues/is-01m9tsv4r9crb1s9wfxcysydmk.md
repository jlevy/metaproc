---
type: is
id: is-01m9tsv4r9crb1s9wfxcysydmk
title: Upgrade metaproc to strif with file_lock and delegate mkdir_lock to strif.dir_lock
kind: task
status: open
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01m9tstsed4tjp7ww492hx9dhc
created_at: 2026-12-14T17:33:10.782Z
updated_at: 2026-12-15T00:34:28.158Z
---
Future follow-up once jlevy/strif merges and releases its zero-dependency file_lock module (dir_lock, acquire_dir_lock, DirLock, LockTimeoutError, local_file_lock). Follow SUPPLY-CHAIN-SECURITY.md (verify cool-off or first-party package exception in uv.toml + make audit), bump strif in pyproject.toml and uv.lock, replace src/metaproc/io/mkdir_lock.py internals with a thin re-export/wrapper over strif.dir_lock (preserving public names/diagnostics for callers and PR #117), update arch-file-io-utilities.md, and verify make verify. Reference: https://github.com/jlevy/tbd/blob/main/docs/project/research/current/research-2026-12-13-file-locking-and-concurrency.md and https://github.com/jlevy/tbd/pull/387.

## Notes

Upstream PR opened: https://github.com/jlevy/strif/pull/17 (adds zero-dependency dir_lock, acquire_dir_lock, release_dir_lock, DirLock, LockTimeoutError, local_file_lock to strif). Ready to upgrade metaproc once strif#17 merges and releases.
