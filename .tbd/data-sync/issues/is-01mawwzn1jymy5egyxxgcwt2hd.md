---
type: is
id: is-01mawwzn1jymy5egyxxgcwt2hd
title: "PR #142 A5: cross-check workflow setup-uv version and checksum in check_supply_chain.py"
kind: task
status: closed
priority: 3
version: 2
labels: []
dependencies: []
parent_id: is-01mawwz39fv2sm6ay5hhb1q778
review: null
created_at: 2026-12-27T23:22:14.960Z
updated_at: 2026-12-27T23:51:32.003Z
closed_at: 2026-12-27T23:51:32.003Z
close_reason: "Fixed in 6022828: added YAML-parsed setup-uv version and checksum cross-check in check_supply_chain.py; confirmed by test_check_workflows_enforces_setup_uv_version_and_checksum."
resolution: null
duplicate_of: null
---
Severity: Low (suggestion). PR #142 Review A (https://github.com/jlevy/metaproc/pull/142#pullrequestreview-6523797527). Location: devtools/check_supply_chain.py:236-265. Parse workflow YAML and assert setup-uv version and checksum match devtools/ensure-toolchain.sh.
