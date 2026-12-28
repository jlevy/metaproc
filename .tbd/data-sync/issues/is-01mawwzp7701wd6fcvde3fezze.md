---
type: is
id: is-01mawwzp7701wd6fcvde3fezze
title: "PR #142 B4: add top-level no-build = true in uv.toml"
kind: bug
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawwz39fv2sm6ay5hhb1q778
review: null
created_at: 2026-12-27T23:22:16.166Z
updated_at: 2026-12-27T23:51:33.921Z
closed_at: 2026-12-27T23:51:33.921Z
close_reason: "Fixed in 6022828: added top-level no-build = true in uv.toml and enforced in _check_uv(); confirmed by fresh .venv sync, make verify, make test-yaml-c-emitter, and 4/4 CI."
resolution: null
duplicate_of: null
---
Severity: Medium. PR #142 Review B (https://github.com/jlevy/metaproc/pull/142#pullrequestreview-6523867790, #discussion_r5068574628). Location: uv.toml:3-4. Add top-level no-build = true above [exclude-newer-package] and enforce in check_supply_chain.py.
