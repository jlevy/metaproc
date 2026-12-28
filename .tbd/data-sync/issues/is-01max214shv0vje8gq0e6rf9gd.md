---
type: is
id: is-01max214shv0vje8gq0e6rf9gd
title: "Trim PR #143 overengineering (low-level fd/O_NOFOLLOW ceremony in repeat.py/state_io.py, compression.py churn, test bloat)"
kind: task
status: closed
priority: 1
version: 3
labels: []
dependencies: []
parent_id: is-01max212s7dzx6rtraw03qrncb
review: null
created_at: 2026-12-28T00:50:26.736Z
updated_at: 2026-12-28T01:32:55.424Z
closed_at: 2026-12-28T01:32:55.424Z
close_reason: Cut 925 insertions (reverted compression.py, replaced low-level O_NOFOLLOW/fd-streaming in repeat.py & state_io.py with pathlib, consolidated tests/test_repeat.py) in 266e985; 4/4 CI green (run 52202519064).
resolution: null
duplicate_of: null
---
Keep all real repeat bugfixes (B1, A1-A5, B2-B7, A7-A9, hide_input_in_errors); replace ~220 lines of manual O_NOFOLLOW/O_NONBLOCK/fstat/chunked-fd-streaming/double-symlink-walk in repeat.py & state_io.py with clean pathlib checks + copyfile_atomic, revert compression.py API addition, and consolidate sprawling tests in tests/test_repeat.py.
