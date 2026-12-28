---
type: is
id: is-01maagqj22pmvdggthg3yfhw26
title: "Post-merge follow-up: rewrite runpool/host_admission.py on top of xflock (delete ~5,000+ LOC)"
kind: task
status: closed
priority: 2
version: 3
labels: []
dependencies: []
parent_id: is-01maagqgavmwrzb17f6wnccs6r
review: null
created_at: 2026-12-20T20:01:47.073Z
updated_at: 2026-12-28T03:07:42.025Z
closed_at: 2026-12-28T03:07:42.025Z
close_reason: "Superseded by fresh ground-up xflock stack built directly on main (abandoned +14.2k-LOC Stack #146)."
resolution: null
duplicate_of: null
---
Separate post-merge PR after Stack #139 lands (mirrors strif-3l22; do NOT expand Stack #139). Replace host_admission.py's 2,624-LOC hand-reimplemented lock protocol + 335-LOC _lock_fs.py + 3,218-LOC tests (= 6,177 LOC) with a single strif.mkdir_lock guarding an atomic slots.json per namespace (~250-300 LOC), preserving full concurrency and dead-holder safety.
