---
type: is
id: is-01mawz0dw21012g0681tdmxf8s
title: "PR #143 A6: Fix symlinked plugin roots and extra_dirs in Node manifest contract shims via fs.realpathSync (split out of PR #143)"
kind: task
status: closed
priority: 2
version: 2
labels: []
dependencies: []
parent_id: is-01mawz0b19ghyd4cysv0em9s85
review: null
created_at: 2026-12-27T23:57:37.537Z
updated_at: 2026-12-29T03:07:46.982Z
closed_at: 2026-12-29T03:07:46.981Z
close_reason: "Merged PR #154 (d1c87b7): resolved symlinked plugin roots and extra_dirs via fs.realpathSync across Node DOM shims while rejecting lexical and symlink escapes."
resolution: null
duplicate_of: null
---
PR #143 Review A (Medium) https://github.com/jlevy/metaproc/pull/143#pullrequestreview-6524044365
Location: tests/dom/load_metabrowser_plugins.js:46, tests/dom/render_metabrowser_view.js:49
