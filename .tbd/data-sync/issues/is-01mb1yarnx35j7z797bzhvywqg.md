---
type: is
id: is-01mb1yarnx35j7z797bzhvywqg
title: "C1: Narrow _resolveTaskStepNodeId prefix matching to composite step nodes only"
kind: bug
status: open
priority: 3
version: 1
labels: []
dependencies: []
created_at: 2026-12-29T22:21:59.862Z
updated_at: 2026-12-29T22:21:59.862Z
---
From Review C on PR #158: in viz.js _timelinePanel, build compositePrefixIds from :: parent prefixes and mode==='composite' nodes so a for_each item_key equal to a leaf child step_id cannot match as a composite prefix.
