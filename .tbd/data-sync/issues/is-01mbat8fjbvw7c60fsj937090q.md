---
type: is
id: is-01mbat8fjbvw7c60fsj937090q
title: Reconcile Kimi K3.2 Flash effort levels with Pi’s packaged model
kind: task
status: open
priority: 2
version: 1
spec_path: docs/project/specs/active/plan-2026-09-10-model-catalog-followups.md
labels:
  - model-catalog
dependencies: []
parent_id: is-01m26342tjmj8qh22599bhd3sn
created_at: 2027-01-02T09:04:00.585Z
updated_at: 2027-01-02T09:04:00.585Z
---
January 2, 2027 review of main 1237925. Kimi lists five reasoning levels for kimi-k3.2-flash, including medium and xhigh. Metaproc’s moonshot model in pi-models.default.json maps medium and xhigh to null, which hides those choices in Pi 1.12.0. The pinned CLI clamps --thinking to a supported level. Check the OpenAI-compatible adapter path for each level and verify the exact outgoing reasoning_effort before extending the mapping. Preserve the low/high/max behavior for K3 and K3.1. Review the packaged text/image-only restriction against the API’s video capability and keep that restriction unless the client supports video. Distinguish source evidence from a separately authorized live probe under mp-jnws. Sources: https://platform.kimi.ai/docs/guide/use-reasoning-effort , https://platform.kimi.ai/docs/guide/kimi-k3-2-flash-quickstart , https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/schemas/models.schema.json , https://github.com/earendil-works/pi/blob/v1.12.0/packages/coding-agent/docs/cli.md .
