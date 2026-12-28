---
type: is
id: is-01mawwzky1wrz4js5h3jy2eqm2
title: "PR #142 A2: enforce <0.14 upper bound in devtools/ensure-toolchain.sh"
kind: bug
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawwz39fv2sm6ay5hhb1q778
review: null
created_at: 2026-12-27T23:22:13.824Z
updated_at: 2026-12-27T23:51:29.446Z
closed_at: 2026-12-27T23:51:29.446Z
close_reason: "Fixed in 6022828: replaced floor-only check with full uv_satisfies_spec() range enforcement in ensure-toolchain.sh; confirmed by test_ensure_toolchain_uv_version_gate."
resolution: null
duplicate_of: null
---
Severity: Medium. PR #142 Review A (https://github.com/jlevy/metaproc/pull/142#pullrequestreview-6523797527, #discussion_r5068512627). Location: devtools/ensure-toolchain.sh:106-112,193-208. Parse and enforce upper bound from uv.toml required-version alongside lower bound.
