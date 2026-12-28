---
type: is
id: is-01mawwzm9bkr1cmgzpggq94zyf
title: "PR #142 A3: raise uv.toml required-version floor to >=0.13.10,<0.14"
kind: bug
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawwz39fv2sm6ay5hhb1q778
review: null
created_at: 2026-12-27T23:22:14.187Z
updated_at: 2026-12-27T23:51:30.362Z
closed_at: 2026-12-27T23:51:30.362Z
close_reason: "Fixed in 6022828: raised uv.toml required-version to >=0.13.10,<0.14 (option 1); confirmed by test_uv_range_admits_only_the_pinned_line and test_ensure_toolchain_uv_version_gate."
resolution: null
duplicate_of: null
---
Severity: Medium (security High per Review B). PR #142 Review A (https://github.com/jlevy/metaproc/pull/142#pullrequestreview-6523797527, #discussion_r5068512630). Location: uv.toml:3, tests/test_supply_chain_check.py:15-28. Raise floor to >=0.13.10,<0.14 to close GHSA-hq85-5cpj-mr62, GHSA-vjvj-3m3f-fgmm, and eMudhra/emSign trust-store gaps.
