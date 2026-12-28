---
type: is
id: is-01mayjnjf8n33qwy8kde66z5ca
title: "Adopt xflock v0.2.0: unified XfLockError, is_valid_lock_name, single-dot sidecars, and CLI operator recovery"
kind: task
status: closed
priority: 2
version: 3
labels: []
dependencies: []
review: null
created_at: 2026-12-28T15:00:27.751Z
updated_at: 2026-12-28T15:47:54.127Z
closed_at: 2026-12-28T15:47:54.127Z
close_reason: "Implemented in PR #151 (feat/adopt-xflock-0.2.0, ad23a27): bumped xflock==0.2.0 with full supply-chain audit, migrated XfLockError & is_valid_lock_name & ForeignEntriesLeftoverError handling, updated single-dot sidecar tests and xflock inspect/release operator CLI docs; 4/4 CI green and Round 2 A+B approved."
resolution: null
duplicate_of: null
---
Upgrade Metaproc from xflock==0.1.1 to released xflock>=0.2.0 once jlevy/xflock v0.2.0 (tag 4b0aa1bb, Issue #24 / PRs #25-#29) publishes cleanly to PyPI (currently blocked on upstream loopback NFSv4 sigkill-stress failure in release workflow run 52318296326).

Required breaking-change migrations & cleanups (single lean PR):
1. Supply chain: verify PyPI OIDC release + release-manifest.json wheel/sdist SHA-256 + commit signature + zero deps + xflock console script; bump pyproject.toml (xflock>=0.2.0), uv.toml cutoff, uv.lock, and SUPPLY-CHAIN-SECURITY.md.
2. src/metaproc/dispatch/slot_coordinator.py: delete _WINDOWS_RESERVED_NAME_RE and _is_valid_xflock_stem (~14 LOC) in favor of xflock.is_valid_lock_name(); update line 306 catch from 'except OSError, RuntimeError:' to 'except XfLockError, OSError:' (LockWrongProcessError no longer subclasses RuntimeError).
3. src/metaproc/runpool/host_admission.py: update catches (lines 242, 274, 363) to 'XfLockError, OSError' and handle ForeignEntriesLeftoverError explicitly in _try_acquire_any_slot (no longer subclasses OSError, so it would escape pool.py / scalar_admission.py fail-open handlers if uncaught).
4. src/metaproc/io/orchestrator_lease.py: simplify catches at lines 233 & 443 to 'except XfLockError, OSError:'.
5. src/metaproc/commands/resume_daemon.py: update log hint (line 308) to 'xflock release --token ...' and add XfLockError fallback guards.
6. Tests: update tests/test_orchestrator_lease.py (ForeignEntriesLeftoverError new signature + replace owner-*.json globbing with inspect_xflock), tests/test_gemini_workspace_settings.py (.metaproc-settings.lock.locktmp), and tests/test_xflock_contract.py (single-dot sidecar, inspect_xflock, is_valid_lock_name, XfLockError hierarchy, CLI smoke test).
7. Docs: replace 6-line Python recovery one-liner in src/metaproc/docs/metaproc-operator-reference.md with 'uv run --locked xflock inspect' / 'xflock release --token'; update arch-file-io-utilities.md (v0.2.0 links + APIs) and artifact-catalog.md (dotfile single-dot sidecars).
8. Close mp-5irj as superseded by xflock's built-in CLI, update mp-jq1v to use inspect_xflock + release_xflock (Option 1), and then land mp-n0fg (dispatch_manifest.py) cleanly on v0.2.0.
