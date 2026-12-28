---
type: is
id: is-01maz2wayp2x2yenyavxxdkvkm
title: "Issue 133: opt-in downstream fallback to last archived successful output via repeat.preserve_outputs"
kind: feature
status: open
priority: 2
version: 1
labels: []
dependencies: []
created_at: 2026-12-28T19:43:46.644Z
updated_at: 2026-12-28T19:43:46.644Z
---
GitHub issue jlevy/metaproc#133 (closed PR #134). Native repeat + repeat.preserve_outputs (PRs #135 and #143) now covers the core repeated-attempt workflow with atomic archiving, SHA-256 digests, compound compressed suffixes, and symlink/special-file rejection. Scope the remaining narrow gap cleanly on top of repeat.preserve_outputs: opt-in downstream fallback to the last archived successful pass after a failed final iteration or manual --force rerun, binding explicitly to the verified archived file (with producing attempt ID and digest), keeping the failed attempt visible, rejecting missing/corrupt/cross-run outputs, and avoiding unconditional .state/ copying or hashing when not opted in.
