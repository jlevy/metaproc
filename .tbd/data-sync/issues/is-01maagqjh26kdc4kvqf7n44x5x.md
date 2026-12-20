---
type: is
id: is-01maagqjh26kdc4kvqf7n44x5x
title: "Post-merge follow-up: eliminate process_liveness.py duplication and brittle strif private-API parity tests"
kind: task
status: open
priority: 2
version: 1
labels: []
dependencies: []
parent_id: is-01maagqgavmwrzb17f6wnccs6r
created_at: 2026-12-20T20:01:47.552Z
updated_at: 2026-12-20T20:01:47.552Z
---
Separate post-merge PR after Stack #139 lands. Slim down or share the 1,005-LOC src/metaproc/io/process_liveness.py Rule 6 duplication with strif and remove private-symbol monkeypatching in tests/test_liveness_parity.py (622 LOC), which broke on strif's dir_lock -> mkdir_locking rename.
