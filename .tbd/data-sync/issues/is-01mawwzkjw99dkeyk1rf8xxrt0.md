---
type: is
id: is-01mawwzkjw99dkeyk1rf8xxrt0
title: "PR #142 A1: add .python-version pinning Python 3.14"
kind: bug
status: closed
priority: 1
version: 2
labels: []
dependencies: []
parent_id: is-01mawwz39fv2sm6ay5hhb1q778
review: null
created_at: 2026-12-27T23:22:13.467Z
updated_at: 2026-12-27T23:51:28.387Z
closed_at: 2026-12-27T23:51:28.387Z
close_reason: "Fixed in 6022828: added .python-version (3.14), enforced in check_supply_chain.py, verified bare-container selection and 4/4 CI (run 52190257413)."
resolution: null
duplicate_of: null
---
Severity: High. PR #142 Review A (https://github.com/jlevy/metaproc/pull/142#pullrequestreview-6523797527, #discussion_r5068512626). Location: uv.toml:3, devtools/ensure-toolchain.sh:40, missing .python-version. uv 0.13 switched default stable Python to 3.15; commit .python-version containing 3.14.
