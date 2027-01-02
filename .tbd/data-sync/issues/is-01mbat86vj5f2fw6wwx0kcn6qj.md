---
type: is
id: is-01mbat86vj5f2fw6wwx0kcn6qj
title: Verify Gemini cache-write billing by route for January 12
kind: task
status: open
priority: 1
version: 1
spec_path: docs/project/specs/active/plan-2026-09-10-model-catalog-followups.md
labels:
  - model-catalog
dependencies: []
parent_id: is-01m26342tjmj8qh22599bhd3sn
due_date: 2027-01-11T00:00:00.000Z
created_at: 2027-01-02T09:03:51.666Z
updated_at: 2027-01-02T09:03:51.666Z
---
January 2, 2027 review of main 1237925. Before January 12 resolve the scope of the pending cache-write charges. Google’s Developer API notice covers Gemini 4 at 1.25x input for eligible implicit writes by default, with opt-out per request and Batch excluded. It does not explicitly name Helium. Vertex Standard global lists January 12 writes per million tokens at $1.875 for Hydrogen and Helium and $3.75 for Neon, but its Argon and Carbon rows say N/A. Existing pricing.md and the December refresh record describe a blanket $5 for Argon and Carbon and $1.875 for Helium across routes. Verify and qualify those claims by surface. Do not treat the Vertex N/A rows as a confirmed rate. Keep current rates until the effective date, then update the supported estimates and document unknowns. Gemini CLI extraction currently reports input, output and cache reads only. Pi 1.12.0 built-in and packaged Google data use zero cache-write rates. Check for usable write-token evidence and avoid double charging tokens included in input. Document limits if a paid write cannot be distinguished. Sources: https://aistudio.google.com/docs/caching#caching-changes-jan-2027 , https://cloud.google.com/model-garden/pricing , https://docs.cloud.google.com/gemini/platform/models/gemini/4-hydrogen , https://docs.cloud.google.com/gemini/platform/models/gemini/4-carbon , https://docs.cloud.google.com/gemini/platform/models/gemini/4-argon , https://registry.npmjs.org/@earendil-works/pi-ai/-/pi-ai-1.12.0.tgz .
