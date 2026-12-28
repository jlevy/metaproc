---
type: is
id: is-01maagqjwwvgt5ds80hhd0kzyc
title: "Post-merge follow-up: add metaproc lock release CLI subcommand"
kind: task
status: closed
priority: 3
version: 3
labels: []
dependencies: []
parent_id: is-01maagqgavmwrzb17f6wnccs6r
review: null
created_at: 2026-12-20T20:01:47.931Z
updated_at: 2026-12-28T15:47:54.708Z
closed_at: 2026-12-28T15:47:54.708Z
close_reason: "Superseded by xflock==0.2.0's built-in zero-dep CLI (xflock inspect / xflock release --token), adopted in PR #151 (ad23a27)."
resolution: null
duplicate_of: null
---
Follow-up after Stack #149 (PR #147/#148, 2c90186) landed xflock>=0.1.1 without adding a Markdown bash-snippet test harness. Add a small 'metaproc lock release <path> --token <token>' operator CLI subcommand so operators do not have to invoke xflock.release_xflock via a Python one-liner.
