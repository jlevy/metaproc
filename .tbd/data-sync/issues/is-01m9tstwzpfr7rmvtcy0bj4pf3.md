---
type: is
id: is-01m9tstwzpfr7rmvtcy0bj4pf3
title: Simplify mkdir_lock.py, _lock_fs.py, and claimed_items.py to 1-syscall rename(stage, lock) fail-closed protocol
kind: task
status: in_progress
priority: 1
version: 3
delegate: antigravity-1ecc7bda@macbookpro
labels: []
dependencies:
  - type: blocks
    target: is-01m9tsv0mvf19g2z0kqd3cdxdd
parent_id: is-01m9tstsed4tjp7ww492hx9dhc
hold: null
hold_until: null
created_at: 2026-12-14T17:33:02.832Z
updated_at: 2026-12-14T17:36:45.657Z
started_at: 2026-12-14T17:36:45.653Z
---
Stacked PR Layer 2 (branch refactor/simplify-mkdir-lock-and-admission on top of PR #137 fix/hardened-file-locking-and-leases via gh stack). Replace 2-step mkdir + .owner install with 1-syscall os.rename(populated_stage_dir, lock_path) where <lock> exclusively owns a single file owner.json (zero subdirs, no recursive tree walkers). Remove timed stale_after: float and is_stale callbacks (strictly proven-dead same-scope local reclaim via reclaim_dead: bool = True; drop stale_after=60.0 in claimed_items.py). Use single-syscall non-empty dead quarantine os.rename(lock_path, .<name>.stale-<owner.token>) (deleting Q/.quarantined + Q/dir wrappers), keep O_DIRECTORY|O_NOFOLLOW dir_fd inspection, EACCES/ELOOP fail-closed refusal, bounded Windows PermissionError retry, contention + post-acquire sidecar pruning, lost NFS RENAME reply recovery, and rich MkdirLockTimeoutError diagnostics. Slim _lock_fs.py to flat-dir helpers shared with host_admission.py. Reference: https://github.com/jlevy/tbd/blob/main/docs/project/research/current/research-2026-12-13-file-locking-and-concurrency.md and https://github.com/jlevy/tbd/pull/387.
