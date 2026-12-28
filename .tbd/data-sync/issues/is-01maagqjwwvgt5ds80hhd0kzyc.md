---
type: is
id: is-01maagqjwwvgt5ds80hhd0kzyc
title: "Post-merge follow-up: add metaproc lock release CLI subcommand"
kind: task
status: open
priority: 3
version: 2
labels: []
dependencies: []
parent_id: is-01maagqgavmwrzb17f6wnccs6r
created_at: 2026-12-20T20:01:47.931Z
updated_at: 2026-12-28T14:50:56.400Z
---
Follow-up after Stack #149 (PR #147/#148, 2c90186) landed xflock>=0.1.1 without adding a Markdown bash-snippet test harness. Add a small 'metaproc lock release <path> --token <token>' operator CLI subcommand so operators do not have to invoke xflock.release_xflock via a Python one-liner.
