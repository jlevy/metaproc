---
type: is
id: is-01maagqjh26kdc4kvqf7n44x5x
title: "Post-merge follow-up: keep io/process_liveness.py lean without private xflock._* parity tests"
kind: task
status: closed
priority: 2
version: 3
labels: []
dependencies: []
parent_id: is-01maagqgavmwrzb17f6wnccs6r
review: null
created_at: 2026-12-20T20:01:47.552Z
updated_at: 2026-12-28T03:07:42.030Z
closed_at: 2026-12-28T03:07:42.030Z
close_reason: "Superseded by fresh ground-up xflock stack built directly on main (abandoned +14.2k-LOC Stack #146)."
resolution: null
duplicate_of: null
---
Separate post-merge PR after Stack #139 lands. Slim down or share the 1,005-LOC src/metaproc/io/process_liveness.py Rule 6 duplication with strif and remove private-symbol monkeypatching in tests/test_liveness_parity.py (622 LOC), which broke on strif's dir_lock -> mkdir_locking rename.
