---
type: is
id: is-01m264kxbhm5z908sfahjstk1c
title: "Model review follow-up: verify retained routes and new-model pricing"
kind: task
status: open
priority: 1
version: 5
spec_path: docs/project/specs/active/plan-2026-09-10-model-catalog-followups.md
labels: []
dependencies: []
parent_id: is-01m26342tjmj8qh22599bhd3sn
due_date: 2026-10-31T00:00:00.000Z
created_at: 2026-09-10T17:07:32.336Z
updated_at: 2026-12-03T09:08:19.682Z
---
Reconcile the remaining model-route evidence and metadata after the November catalog refresh. Confirm account/region access and exact model identity with representative tool calls only in separately authorized probes. Track late-December Moonshot K2.6 migration, validate unprobed Vertex MaaS and Gemini 3.1 Pro/customtools routes, and align route/capability documentation with current sources. Post-promotion pricing is tracked by mp-qshs and Claude one-hour cache rates by mp-1395.

## Notes

2026-12-03 read-only review of main b115dc2. November source review and targeted live probes supersede the October catalog and pricing gaps. The Moonshot K2.6 exact ID is confirmed. Kimi still lists it as restricted to existing users with K2 retirement planned by the end of December. Record an explicit migration choice before month-end and keep historical prices and exact-ID evidence. Sources: https://platform.kimi.ai/docs/models and https://platform.kimi.ai/docs/pricing/chat .

The December 1 Google MaaS catalog still lists GLM 5.2 and both DeepSeek V4.1 Flash snapshots. November 28 (original DeepSeek) and November 30 (GLM) were minimum availability dates, not shutdown announcements. December 31 is likewise a minimum for 1017. The November 21 native Vertex probes do not establish these MaaS routes. Check the original DeepSeek entry’s text-only Pi metadata against the model card, which lists image input, and keep the snapshot-specific cached-input rates ($0.03 original vs $0.006 1017 per million tokens). Sources: https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/maas/use-open-models ; https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/deprecations/open-models ; https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/maas/deepseek/deepseek-v41-flash ; https://cloud.google.com/model-garden/partner-models/pricing . Direct DeepSeek peak/off-peak evidence still matches the November table: https://api-docs.deepseek.com/quick_start/pricing/ .

Claude Code 2.1.325 and Pi 1.5.2 cover the currently listed first-party Claude IDs. Claude Code moving aliases are route-dependent. Mark Sonnet 4.5 historical in pricing.md after its November 30 retirement on Anthropic-operated platforms and mark Opus 4.8 fast pricing historical after its same-day removal. Keep Opus 4.8 standard pricing. Opus 4.5 retires January 22, 2027 on Anthropic-operated platforms and is already absent from both allowlists. Sources: https://code.claude.com/docs/en/model-config#model-aliases ; https://platform.claude.com/docs/en/release-notes/overview#november-30-2026 ; https://platform.claude.com/docs/en/about-claude/model-deprecations . No fresh inference evidence.
