---
type: is
id: is-01m8xjh9rk2tq0w9wwttsv4v0p
title: Track December 23 Codex GPT-5.6 retirements and qualify GPT-6.2 support
kind: task
status: closed
priority: 1
version: 2
spec_path: docs/project/specs/active/plan-2026-09-10-model-catalog-followups.md
labels:
  - model-catalog
dependencies: []
parent_id: is-01m26342tjmj8qh22599bhd3sn
due_date: 2026-12-22T00:00:00.000Z
review: null
created_at: 2026-12-03T09:07:29.683Z
updated_at: 2026-12-29T03:07:47.729Z
closed_at: 2026-12-29T03:07:47.729Z
close_reason: "Merged PR #155 (ae3e9cf): December 2026 model catalog, expired promo pricing refresh, Gemini 4 Argon Vertex restriction, GPT-6.2/6.3 support, and agent CLI pin refresh."
resolution: null
duplicate_of: null
---
OpenAI’s November 23 notice targets December 23, 2026 for retiring GPT-5.6 Sol and Terra in Work/Codex, with Luna remaining and stated exceptions. Update ChatGPT sign-in lifecycle for gpt-5.6-sol, the gpt-5.6 alias, and gpt-5.6-terra separately from OpenAI API availability and keep historical configuration evidence. Metaproc’s Codex default already uses gpt-6.1-sol. OpenAI documents Codex CLI 0.166.0 as the GPT-6.2 minimum on eligible plans/workspaces. That pinned bundle lacks 6.2 presets, and the November probes were API-key runs that did not prove exact served-model identity in Codex JSON. The November ChatGPT sign-in probe selected 6.1 Sol. Codex 0.171.0 adds bundled 6.2 presets. Review whether its bundle is needed under the normal cool-off policy and distinguish public product support, argv, and account-specific evidence. Sources: https://help.openai.com/en/articles/9624314-model-release-notes ; https://help.openai.com/en/articles/20001275-chatgpt-work-and-codex ; https://github.com/openai/codex/releases/tag/rust-v0.171.0 ; https://developers.openai.com/api/docs/deprecations . Repricing is tracked in mp-qshs. Evidence reviewed December 3 on main b115dc2.
