---
type: is
id: is-01m9tsv0mvf19g2z0kqd3cdxdd
title: Simplify host_admission.py slot acquisition and quarantine to 1-syscall rename(stage, slot)
kind: task
status: closed
priority: 1
version: 5
delegate: antigravity-1ecc7bda@macbookpro
labels: []
dependencies:
  - type: blocks
    target: is-01m9tsv4r9crb1s9wfxcysydmk
parent_id: is-01m9tstsed4tjp7ww492hx9dhc
hold: null
hold_until: null
review: null
created_at: 2026-12-14T17:33:06.584Z
updated_at: 2026-12-14T22:43:21.495Z
started_at: 2026-12-14T17:36:47.017Z
closed_at: 2026-12-14T22:43:21.495Z
close_reason: "Implemented and verified in Layer 2 PR #138 (stack #139, branch refactor/simplify-mkdir-lock-and-admission, CI green)"
resolution: null
duplicate_of: null
---
Stacked PR Layer 2 (branch refactor/simplify-mkdir-lock-and-admission on top of PR #137). Acquire slot-N via 1-syscall os.rename(populated_stage_dir_with_lease_json, slot_dir), eliminating EMPTY_SLOT_GRACE_S, .lease.init create-only sentinel, and Q/.quarantined + Q/dir wrappers. Quarantine dead slots via single-syscall os.rename(slot_dir, .slot-<id>.stale-<token>). Keep O_DIRECTORY|O_NOFOLLOW dir_fd-pinned record_child(), BaseException cleanup, EACCES/ELOOP fail-closed inspection, Windows PermissionError retries, and age-bounded flat-dir pruning. Update shipped docs (arch-file-io-utilities.md, arch-runpool.md) and regenerate SKILL.md if required. Reference: https://github.com/jlevy/tbd/blob/main/docs/project/research/current/research-2026-12-13-file-locking-and-concurrency.md and https://github.com/jlevy/tbd/pull/387.

## Notes

Implemented on Layer 2 branch refactor/simplify-mkdir-lock-and-admission (HEAD c4f82be0f6c94909f313a6269ef477fd658077bc), PR #138 (https://github.com/jlevy/metaproc/pull/138), formal GitHub stack #139 on top of Layer 1 PR #137 (8339344b5f53a16467c726b2cac58fcb40bc9615). All 4 CI checks green (https://github.com/jlevy/metaproc/actions/runs/49411108226).
