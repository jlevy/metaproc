---
type: is
id: is-01maagqhag122j23kdw4wtbrtq
title: Adapt metaproc#141 to stabilized strif v4.0.0 API (drop STRIF_LOCK_INSTANCE_ID scrubbing & align parity tests)
kind: task
status: open
priority: 1
version: 2
labels: []
dependencies:
  - type: blocks
    target: is-01maagqhp2kjjwbyv6tgcggcff
parent_id: is-01maagqgavmwrzb17f6wnccs6r
created_at: 2026-12-20T20:01:46.319Z
updated_at: 2026-12-20T20:01:46.689Z
---
HOLD until strif v4.0.0 stabilizes. Remove LOCK_INSTANCE_ID_ENV / STRIF_LOCK_INSTANCE_ID defensive env-scrubbing and tests added solely to work around STRIF_LOCK_INSTANCE_ID inheritance (src/metaproc/adapters/base.py, src/metaproc/io/process_liveness.py, tests/test_agent_env_instance_id.py, tests/test_instance_id_readers.py, tests/test_runpool_host_admission.py; supersedes strif-8kyh). Update any imports for trimmed strif top-level exports (import protocol constants from strif.mkdir_locking) and verify tests/test_liveness_parity.py and fsync expectations pass against strif==4.0.0.
