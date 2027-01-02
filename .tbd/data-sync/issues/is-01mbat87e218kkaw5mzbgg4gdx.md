---
type: is
id: is-01mbat87e218kkaw5mzbgg4gdx
title: Migrate Vertex Flash 3.6 and 3.7 before January 28 shutdown
kind: task
status: open
priority: 1
version: 1
spec_path: docs/project/specs/active/plan-2026-09-10-model-catalog-followups.md
labels:
  - model-catalog
dependencies: []
parent_id: is-01m26342tjmj8qh22599bhd3sn
due_date: 2027-01-21T00:00:00.000Z
created_at: 2027-01-02T09:03:52.257Z
updated_at: 2027-01-02T09:03:52.257Z
---
January 2, 2027 review of main 1237925. The December refresh warns about the January 28 Vertex shutdown, but the shipped gemini-flash-36 profile and operator and smoke examples still reference 3.6. The pinned Pi catalog accepts both 3.6 and Vertex-only 3.7. Plan migration of the profile and examples before shutdown, including existing configurations and retained run evidence. Distinguish Vertex retirement from the Gemini Developer API, where 3.6 is still offered and 3.7 routes to 3.8. Google lists gemini-4-hydrogen as the Vertex replacement. Evaluate the existing gemini-hydrogen and gemini-helium profiles by route and account eligibility. Preserve exact-model checks and compatibility for historical records. Update the catalog, provider-specific rejection guidance, profiles, examples and tests on the appropriate dates. Sources: https://docs.cloud.google.com/gemini/platform/models/model-versions , https://aistudio.google.com/docs/deprecations , https://docs.cloud.google.com/gemini/platform/models/start/get-started-with-gemini-4 .
