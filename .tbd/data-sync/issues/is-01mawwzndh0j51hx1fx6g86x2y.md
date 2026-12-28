---
type: is
id: is-01mawwzndh0j51hx1fx6g86x2y
title: "PR #142 B2: reject non-numeric and prerelease uv versions and parse operators in ensure-toolchain.sh"
kind: bug
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawwz39fv2sm6ay5hhb1q778
review: null
created_at: 2026-12-27T23:22:15.344Z
updated_at: 2026-12-27T23:51:32.599Z
closed_at: 2026-12-27T23:51:32.599Z
close_reason: "Fixed in 6022828: enforced strict X.Y.Z is_exact_version(), pure-bash numeric version_cmp(), and operator-aware uv_satisfies_spec() in ensure-toolchain.sh; confirmed by shell tests."
resolution: null
duplicate_of: null
---
Severity: Medium. PR #142 Review B (https://github.com/jlevy/metaproc/pull/142#pullrequestreview-6523867790, #discussion_r5068574622). Location: devtools/ensure-toolchain.sh:95-97,109-112,198-204. Strictly validate exact X.Y.Z versions and parse specifier operators explicitly.
