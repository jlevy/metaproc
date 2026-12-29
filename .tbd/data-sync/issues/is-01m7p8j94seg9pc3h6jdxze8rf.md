---
type: is
id: is-01m7p8j94seg9pc3h6jdxze8rf
title: Re-price Gemini 4 Argon/Carbon and GPT-5.6 Sol after 2026-11-30 promos end
kind: task
status: closed
priority: 2
version: 6
spec_path: docs/project/specs/active/plan-2026-09-10-model-catalog-followups.md
labels: []
dependencies: []
parent_id: is-01m26342tjmj8qh22599bhd3sn
review: null
created_at: 2026-11-18T02:42:53.209Z
updated_at: 2026-12-29T03:07:47.627Z
closed_at: 2026-12-29T03:07:47.627Z
close_reason: "Merged PR #155 (ae3e9cf): December 2026 model catalog, expired promo pricing refresh, Gemini 4 Argon Vertex restriction, GPT-6.2/6.3 support, and agent CLI pin refresh."
resolution: null
duplicate_of: null
---
pricing.md stores the promotional actual_price for gemini-4-argon and gemini-4-carbon ($2/$10/$0.10, list $4/$20/$0.20 from 2026-12-01) and gpt-5.6-sol (promo until 2026-11-30, post-promo price unpublished at the 2026-11-18 review). On or after 2026-12-01, move Argon/Carbon actual_price to list, source the GPT-5.6 Sol standard rate, and recheck gemini-3.6-flash/3.8-flash promos ending 2026-12-31.

## Notes

2026-12-03 review of main b115dc2. The promotional amounts remain in pricing.md actual_price for Argon, Carbon, GPT-5.6 Sol and its gpt-5.6 alias. Gemini 4 Argon/Carbon current Standard Developer API and Vertex global rates are USD $4 input, $20 output and $0.20 cache read per million tokens since December 1. The explicit Carbon entry in pi-models.default.json has the old $2/$10/$0.10. Argon inherits the pinned registry, which also still stores $2 input/$10 output/$0.10 cache read. Sources: https://aistudio.google.com/docs/pricing#gemini-4-argon and https://cloud.google.com/model-garden/pricing .

OpenAI now publishes $5 input, $30 output, $0.50 cache reads and $6.25 30-minute cache writes per million tokens at standard <=272K context for GPT-5.6 Sol. Sync the alias row, long-context notes, and Pi inherited-rate/override behavior. Verified the published Pi 1.5.2 pi-ai archive still stores the old short and long Sol rates, including $4/$20/$0.40/$5 at short context. The Metaproc override affects contextWindow only. Registry evidence: https://registry.npmjs.org/@earendil-works/pi-ai/-/pi-ai-1.5.2.tgz . Above 272K the input/read/write rates double and output is $45. Retain dated promo provenance and specify how historical usage is estimated. Source: https://developers.openai.com/api/docs/models/gpt-5.6-sol . Lifecycle is tracked separately in mp-mpkf and mp-5113.

Keep the January 1 rate cutover for Gemini 3.6/3.7/3.8 Flash in scope, covering route-specific pricing and pinned Pi estimates. Vertex 3.6 and 3.7 retire January 28, 2027. Before January 12, audit the paid Vertex explicit cache-write rates for Gemini 4 Hydrogen and Neon and verify what the pinned adapter meters. No provider calls were made.
