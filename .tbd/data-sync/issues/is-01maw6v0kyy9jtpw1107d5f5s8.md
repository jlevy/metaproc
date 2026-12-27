---
type: is
id: is-01maw6v0kyy9jtpw1107d5f5s8
title: "Harden repeat (#135): agent retries, spend cap, archive suffixes, viz/status visibility, and docs alignment"
kind: bug
status: closed
priority: 1
version: 3
labels: []
dependencies: []
review: null
created_at: 2026-12-27T16:55:14.301Z
updated_at: 2026-12-27T17:38:55.374Z
closed_at: 2026-12-27T17:38:55.374Z
close_reason: "PR #143 (fix/harden-repeat) opened and passing 4/4 CI"
resolution: null
duplicate_of: null
---
Pre-release stabilization for PR #135 (repeat): (1) validate repeat.until and preserve_outputs inside _execute_agent_step retry loop so agents get content-retry feedback; (2) enforce SpendLedger (--max-spend-usd) across repeat iterations; (3) preserve compound extensions on compressed preserved artifacts (.json.gz/.json.zst), validate preserve_outputs placeholders, and harden decision_stamp against same-tick equal-length rewrites; (4) drop internal pass_key/fresh_outputs/decision_output from public StepDetails and fix relative prompt_paths resolution in build_plan; (5) add repeat visibility in --dry-run, metaproc status, and Metabrowser viz.js; (6) add mode: agent repeat tests (scalar + composite); (7) reconcile metaproc-concepts.md and process-framework-theory.md with in-workspace repeat.
