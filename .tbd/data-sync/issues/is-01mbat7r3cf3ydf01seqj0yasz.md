---
type: is
id: is-01mbat7r3cf3ydf01seqj0yasz
title: Apply January 1 Gemini Flash standard rates to Metaproc cost calculations
kind: task
status: open
priority: 1
version: 1
spec_path: docs/project/specs/active/plan-2026-09-10-model-catalog-followups.md
labels:
  - model-catalog
dependencies: []
parent_id: is-01m26342tjmj8qh22599bhd3sn
due_date: 2027-01-04T00:00:00.000Z
created_at: 2027-01-02T09:03:36.555Z
updated_at: 2027-01-02T09:03:36.555Z
---
January 2, 2027 read-only review of main 1237925. The December refresh closed mp-qshs and recorded a future January 1 cutover. The introductory rates have now expired. pricing.md still stores $0.75 input, $3.75 output and $0.075 cached input per million tokens as actual_price for gemini-3.6-flash, gemini-3.7-flash and gemini-3.8-flash. Apply the current USD Standard rates of $1.50/$7.50/$0.15 to the three rows, keep dated evidence for older runs, and update the comparison text and tests/test_usage.py. Both pinned Pi 1.12.0 google and google-vertex registries already use the new rates and the human table and list_price are correct. The direct compute_cost path still returns $1.20 for the test fixture versus $2.40 for the standard rate. The aggregate report currently uses list estimates or CLI costs and leaves actual spend unknown. Verify both paths, historical treatment and the Developer API cache storage note ($1 per million tokens per hour). On Vertex use exact IDs for 3.6/3.7/3.8. Developer API 3.7 redirects to 3.8. Sources: https://cloud.google.com/model-garden/pricing , https://aistudio.google.com/docs/pricing#gemini-3.6-flash , https://aistudio.google.com/docs/pricing#gemini-3.8-flash , https://registry.npmjs.org/@earendil-works/pi-ai/-/pi-ai-1.12.0.tgz .
