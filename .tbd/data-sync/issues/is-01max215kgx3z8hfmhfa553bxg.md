---
type: is
id: is-01max215kgx3z8hfmhfa553bxg
title: "Trim PR #145 overengineering (912-LOC out-of-scope check_supply_chain expansion, 449-LOC recovery bash test, verbose fd path rewriting)"
kind: task
status: closed
priority: 1
version: 3
labels: []
dependencies: []
parent_id: is-01max212s7dzx6rtraw03qrncb
review: null
created_at: 2026-12-28T00:50:27.562Z
updated_at: 2026-12-28T01:29:52.253Z
closed_at: 2026-12-28T01:29:52.253Z
close_reason: "Cut 1,787 net LOC of out-of-scope supply-chain and doc-harness bloat from PR #145 in bd746bb (now net -4,193 LOC vs #138); 4/4 CI green (run 52202106088)."
resolution: null
duplicate_of: null
---
Keep xflock 0.1.1 adoption, mkdir_lock deletion, and all real concurrency bugfixes (A1, B1-B4, A5, C4, C5, B7, A6, A7, no f01); revert unrelated devtools/check_supply_chain.py (+313) & tests/test_supply_chain_check.py (+599) scope creep, deduplicate operator recovery docs and retire the 449-LOC bash-scraper harness, and simplify _LeaseWriteLock path rewriting.
