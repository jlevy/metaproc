---
type: is
id: is-01mawwznwmny1drsfcpx1d2wv3
title: "PR #142 B3: fail closed on missing required-version and malformed specifiers in check_supply_chain.py"
kind: bug
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawwz39fv2sm6ay5hhb1q778
review: null
created_at: 2026-12-27T23:22:15.827Z
updated_at: 2026-12-27T23:51:33.163Z
closed_at: 2026-12-27T23:51:33.163Z
close_reason: "Fixed in 6022828: hardened _check_uv(), _check_toolchain_bootstrap(), and _satisfies() to fail closed on missing required-version and malformed specifiers/versions; confirmed by unit tests."
resolution: null
duplicate_of: null
---
Severity: Medium. PR #142 Review B (https://github.com/jlevy/metaproc/pull/142#pullrequestreview-6523867790, #discussion_r5068574624). Location: devtools/check_supply_chain.py:114-141,170-179, tests/test_supply_chain_check.py:15-56. Fail closed on missing/empty required-version, empty specifiers, unparseable versions/bounds, and trailing garbage.
