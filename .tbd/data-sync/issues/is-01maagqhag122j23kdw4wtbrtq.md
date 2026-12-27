---
type: is
id: is-01maagqhag122j23kdw4wtbrtq
title: Adapt metaproc#141 to stabilized strif v4.0.0 API (drop STRIF_LOCK_INSTANCE_ID scrubbing & align parity tests)
kind: task
status: closed
priority: 1
version: 4
labels: []
dependencies:
  - type: blocks
    target: is-01maagqhp2kjjwbyv6tgcggcff
parent_id: is-01maagqgavmwrzb17f6wnccs6r
review: null
created_at: 2026-12-20T20:01:46.319Z
updated_at: 2026-12-27T16:55:10.723Z
closed_at: 2026-12-27T16:55:10.723Z
close_reason: "Obsolete: PR #141 (strif.mkdir_lock) closed 2026-12-27; xflock has no STRIF_LOCK_INSTANCE_ID env var and adoption is tracked directly in mp-dutp/mp-eqtq."
resolution: null
duplicate_of: null
---
HOLD until strif v4.0.0 publishes to PyPI. Adapt metaproc#141 to the unified stabilized strif v4.0.0 API (0 production .py files impacted by lock_info.json -> owner-<token>.json!): (1) update ~15 mechanical lines across 5 test files (tests/test_mkdir_lock.py, test_liveness_parity.py, test_orchestrator_lease.py, test_resume_daemon.py, test_lock_recovery_docs.py) and 4 doc snippets (arch-authentication.md, arch-file-io-utilities.md, arch-runpool.md, metaproc-operator-reference.md) from LOCK_INFO_FILE_NAME ('lock_info.json') to owner-<token>.json / strif.mkdir_locking.LOCK_OWNER_FILE_PREFIX; (2) remove LOCK_INSTANCE_ID_ENV / STRIF_LOCK_INSTANCE_ID defensive env-scrubbing and tests (adapters/base.py, io/process_liveness.py, io/orchestrator_lease.py, runpool/host_admission.py, tests/test_agent_env_instance_id.py, tests/test_instance_id_readers.py, test_runpool_host_admission.py; supersedes strif-8kyh); (3) update imports for the 7 core top-level strif exports (constants from strif.mkdir_locking) and verify test_liveness_parity.py and fsync expectations pass against strif==4.0.0.
