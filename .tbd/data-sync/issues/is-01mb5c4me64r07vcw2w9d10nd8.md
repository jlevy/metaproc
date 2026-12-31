---
type: is
id: is-01mb5c4me64r07vcw2w9d10nd8
title: Make the SDK qualification procedure reproducible and isolate its browser state
kind: bug
status: in_progress
priority: 2
version: 3
spec_path: TODO.md
refs:
  - kind: pr
    url: https://github.com/jlevy/metaproc/pull/164
    at: 2026-12-31T07:38:07.262Z
delegate: codex@spud10.local
labels: []
dependencies: []
parent_id: is-01kzky2kj5g9f2rxfq0wp15q5j
hold: null
hold_until: null
created_at: 2026-12-31T06:21:02.276Z
updated_at: 2026-12-31T07:38:07.299Z
started_at: 2026-12-31T06:22:50.115Z
---
Astra review A1 to A5 at b500721. Preserve the 14-day cool-off inside nested wheel builds, prepare locked test tools and the exact driver, guard temporary directory creation, isolate browser state and logs, and exercise the CLI even when JavaScript is unavailable. Use mp-qipq and mp-vtpx for the original implementation and acceptance.
