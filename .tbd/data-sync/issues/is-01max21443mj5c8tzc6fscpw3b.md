---
type: is
id: is-01max21443mj5c8tzc6fscpw3b
title: "Trim PR #142 overengineering (pure-bash PEP-440 parser, workflow YAML re-parser, test bloat)"
kind: task
status: closed
priority: 1
version: 3
labels: []
dependencies: []
parent_id: is-01max212s7dzx6rtraw03qrncb
review: null
created_at: 2026-12-28T00:50:26.049Z
updated_at: 2026-12-28T01:05:50.683Z
closed_at: 2026-12-28T01:05:50.683Z
close_reason: "Trimmed PR #142 from +754/-81 to +183/-72 in cbb3f88b1be340a791bdb529a148895ff1d774b9; 4/4 CI green."
resolution: null
duplicate_of: null
---
Keep .python-version (3.14), uv.toml >=0.13.10,<0.14 + no-build = true, checksums, and simple floor+ceiling check; remove 70-line pure-bash PEP-440 parser in ensure-toolchain.sh, 115-line workflow YAML re-parser in check_supply_chain.py, and redundant test bloat in test_supply_chain_check.py.
