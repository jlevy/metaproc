---
type: is
id: is-01m8xjh9dc4n9vfa4dzwx9j1n2
title: Record Gemini 4 Argon’s December 15 Developer API redirect
kind: task
status: open
priority: 1
version: 1
spec_path: docs/project/specs/active/plan-2026-09-10-model-catalog-followups.md
labels:
  - model-catalog
dependencies: []
parent_id: is-01m26342tjmj8qh22599bhd3sn
due_date: 2026-12-14T00:00:00.000Z
created_at: 2026-12-03T09:07:29.313Z
updated_at: 2026-12-03T09:07:29.313Z
---
Google announced December 1 that on December 15, 2026 the Gemini Developer API will serve gemini-4-carbon for gemini-4-argon and AI Studio will remove Argon from its picker. The committed gemini-argon execution profile uses google-vertex, where Argon is still scheduled through at least October 13, 2027. Record lifecycle and exact-model expectations by route for Gemini CLI and Pi, update applicable API-key examples, and check that redirected billing/usage evidence is attributed to the observed Carbon model. Evaluate explicitly requested replacements on the Developer API and preserve the explicit Argon route on Vertex. Any live check requires separate scope. Sources: https://aistudio.google.com/docs/changelog#12-01-2026 and https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/model-versions . Pricing is tracked in mp-qshs. Evidence reviewed December 3 on main b115dc2.
