---
type: is
id: is-01mawwzpmntr3fh46sn18nvgnb
title: "PR #142 B5: harden curl flags, empty-digest guard, and tmp cleanup in ensure-toolchain.sh"
kind: bug
status: closed
priority: 3
version: 2
labels: []
dependencies: []
parent_id: is-01mawwz39fv2sm6ay5hhb1q778
review: null
created_at: 2026-12-27T23:22:16.596Z
updated_at: 2026-12-27T23:51:35.004Z
closed_at: 2026-12-27T23:51:35.004Z
close_reason: "Fixed in 6022828: added --proto '=https' --tlsv1.2 --max-time 120 to curl calls, 64-hex digest guard in verify_or_die(), and EXIT-trap + failure tmp cleanup; confirmed by shell tests."
resolution: null
duplicate_of: null
---
Severity: Low. PR #142 Review B (https://github.com/jlevy/metaproc/pull/142#pullrequestreview-6523867790). Location: devtools/ensure-toolchain.sh:83-92,158,232. Add --proto '=https' --tlsv1.2 --max-time 120 to curl calls, guard empty/non-hex digests in verify_or_die(), and clean up tmp dir on failure.
