# Research: Model Catalog and Agent CLI Refresh (2026-12-28)

**Date:** 2026-12-28

**Status:** Complete; implemented on the December refresh branch (epic `mp-qmr0`,
incorporating post-promotion pricing from `mp-qshs`, Argon Vertex-only routing from
`mp-5113`, and GPT-5.6 Codex ChatGPT sign-in retirement notes from `mp-mpkf`; `mp-1395`
1-hour cache-write schema support deferred).

## Overview

This record preserves the evidence behind the December 2026 model-catalog review and
upgrade of the four pinned agent CLIs.
It keeps the four evidence boundaries of
[Model Catalog Maintenance](../model-catalog-maintenance.md) separate: catalog
existence, CLI parsing, provider availability, and live compatibility.
Bounded one-turn read-only live probes ran on 2026-12-28 using existing local
credentials where available; routes whose local credentials were expired or absent are
recorded explicitly rather than inferred.

## Pin Selection

The 14-day cool-off cutoff on 2026-12-28 was 2026-12-14.

| CLI | Previous pin | New pin | Published | Basis |
| --- | --- | --- | --- | --- |
| Claude Code | 2.1.325 | 2.1.358 | 2026-12-24 | Owner exemption: Opus/Sonnet 5.6 and `claude -p` fixes (clears 2027-01-07) |
| Codex | 0.166.0 | 0.177.4 | 2026-12-12 | Newest stable release outside the window |
| Gemini CLI | 0.66.0 | 0.73.0 | 2026-12-08 | Newest stable release outside the window |
| Pi | 1.5.2 | 1.12.0 | 2026-12-25 | Owner exemption: Opus/Sonnet 5.6, Gemini Helium, `semver@7.8.6` (clears 2027-01-08) |

No advisory is fixed only after Codex 0.177.4 or Gemini CLI 0.73.0. Codex 0.177.4 ships
byte-identical `models.json` presets to 0.180.0 (including `gpt-6.3-astra` and
`gpt-6.2-*`), and Gemini CLI 0.73.0 ships byte-identical `models.ts` routing to 0.74.1.
Pi 1.12.0 updates `semver` to `7.8.6` (published 2026-11-02, outside the cool-off) for
`GHSA-rfgr-cjwv-66j6`, building on `1.8.0`’s `cross-spawn@7.1.2` and `minimatch@11.0.13`
advisory fixes; a clean gated install resolves 121 packages with zero `npm audit`
findings. The full third-party exemption audits are recorded in
[SUPPLY-CHAIN-SECURITY.md](../../../SUPPLY-CHAIN-SECURITY.md#audited-third-party-cool-off-exceptions).

## Anthropic and Claude Code

Sources: [models](https://platform.claude.com/docs/en/models/overview),
[deprecations](https://platform.claude.com/docs/en/about-claude/model-deprecations),
[pricing](https://platform.claude.com/docs/en/about-claude/pricing),
[Claude Code model configuration](https://code.claude.com/docs/en/model-config), and the
Claude Code 2.1.358 changelog and npm tarball.

- **New models:** `claude-opus-5-6` and `claude-sonnet-5-6` (released 2026-12-21, 1M
  context, flat pricing matching 5.5: $4 / $20 / $0.20 / $5 for Opus 5.6 and $2 / $10 /
  $0.10 / $2.50 for Sonnet 5.6; 1-hour cache writes $8 and $4). Both require Claude Code
  2.1.354+ and Pi 1.11.0+.
- **Data retention policy on Opus 5.6:** `claude-opus-5-6` enforces 30-day data
  retention by default on the Claude API unless an organization is confirmed for Zero
  Data Retention (unconfirmed ZDR requests return HTTP 400). Operators requiring ZDR
  without clearance can select `claude-opus-5-5` explicitly.
- **Moving aliases:** on Claude Code 2.1.358 and Pi 1.12.0, `opus` resolves to
  `claude-opus-5-6` and `sonnet` resolves to `claude-sonnet-5-6`.
  `MODEL_CATALOG.defaults` keeps the `opus` (`claude-code-cli`) and `sonnet` (`pi-cli`)
  keys unchanged, and `_DEFAULT_MODEL_ALIAS_MOVES` in `run_process.py` records the new
  resolved targets so resumed runs warn clearly.
- **Lifecycle updates:** `claude-sonnet-4-5` retired on 2026-11-30 (retained as a
  historical pricing row); Opus 4.8 fast mode was removed on 2026-11-30;
  `claude-sonnet-4-6` was removed from Claude Code’s interactive `/model` picker for
  Pro, Max, and Team plans on 2026-12-17 while remaining an active API model via
  explicit `--model claude-sonnet-4-6`.
- **Headless `claude -p` fixes (2.1.354–2.1.358):** `--json-schema` no longer reports
  success when the content filter stops a reply, `--no-session-persistence` cleans up
  background command and monitor temp output on normal exit, and `mcp_tool` hooks
  recover after session expiry.

## OpenAI and Codex

Sources: [Codex models](https://learn.chatgpt.com/docs/models),
[API models](https://developers.openai.com/api/docs/models),
[GPT-6.3 Astra](https://developers.openai.com/api/docs/models/gpt-6.3-astra),
[GPT-5.6 Sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol),
[deprecations](https://developers.openai.com/api/docs/deprecations), and Codex source at
`rust-v0.177.4` (`models.json`, `openai_models.rs`, `legacy_fields.rs`).

- **New model:** `gpt-6.3-astra` added to `codex-cli` and `pi-cli` (and new experimental
  profile `codex-gpt63`). Bundled in Codex 0.177.4 (`minimal_client_version: 0.177.0`)
  and native in Pi 1.12.0 (`openai` Responses API). Standard pricing matches
  `gpt-6.2-astra`: $8.00 / $40.00 / $0.40 / $10.00 at ≤272K context ($16 / $60 / $0.80 /
  $20 above 272K; 1,050,000 published context window).
- **Bundled presets and `ReasoningEffort`:** `models.json` at `rust-v0.177.4` is
  byte-identical to `rust-v0.180.0` and now includes `gpt-6.3-astra`, `gpt-6.2-astra`,
  and `gpt-6.2-sol`. `ReasoningEffort` in `codex-rs/protocol/src/openai_models.rs`
  parses `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, and
  `persistent`, and `gpt-6.3-astra` explicitly lists `persistent` in
  `supported_reasoning_levels`. `CODEX_VALID_EFFORTS` now accepts `persistent` (effort
  support remains model-specific).
- **Config schema (`legacy_fields.rs`):** verified at
  `codex-rs/utils/cli/src/legacy_fields.rs` in `rust-v0.177.4`: `model`,
  `model_reasoning_effort`, `sandbox_mode`, `approval_policy`, `web_search`,
  `cli_auth_credentials_store`, and `forced_login_method` remain accepted top-level
  config keys, so Metaproc’s config-layer reader and `-c` overrides stay compatible.
- **GPT-5.6 lifecycle and post-promo pricing:** OpenAI retired `gpt-5.6-sol` (including
  the `gpt-5.6` alias) and `gpt-5.6-terra` from Codex with ChatGPT sign-in on 2026-12-23
  (`mp-mpkf`); they remain active on the OpenAI API. Promotional pricing for
  `gpt-5.6-sol` ended 2026-11-30 (`mp-qshs`): `pricing.md` and Pi’s `modelOverrides` now
  store OpenAI’s standard $5.00 / $30.00 / $0.50 / $6.25 short-context rates ($10 / $45
  / $1.00 / $12.50 above 272K), because Pi 1.12.0 still bundles the expired $4 / $20
  promotional rates.

## Google and Gemini CLI

Sources: [Gemini API models](https://aistudio.google.com/docs/models),
[Gemini Helium](https://aistudio.google.com/docs/models/gemini-helium),
[deprecations](https://aistudio.google.com/docs/deprecations),
[changelog](https://aistudio.google.com/docs/changelog),
[pricing](https://aistudio.google.com/docs/pricing),
[Vertex pricing](https://cloud.google.com/model-garden/pricing),
[Vertex open-model deprecations](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/deprecations/open-models),
and Gemini CLI source and bundle at `v0.73.0`.

- **New model:** `gemini-helium` (GA 2026-12-18; 1,048,576 context; 65,536 max output;
  thinking `minimal` through `xhigh`; $1.50 / $7.50 / $0.075 standard paid pricing, plus
  Developer API free tier).
  Added to `gemini-cli`, packaged on `google-vertex` in `pi-models.default.json`, and
  exposed via experimental profiles `gemini-helium` and `pi-gemini-helium`.
- **Gemini 4 Argon redirect (`mp-5113`):** deprecated on the Gemini Developer API on
  2026-12-15; requests from existing projects automatically redirect to
  `gemini-4-carbon`. Gemini CLI’s observed-model guard (`validate_result_event`)
  therefore refuses a Developer API response when `gemini-4-argon` was requested.
  Vertex AI preserves exact `gemini-4-argon` serving until at least 2027-10-13, so
  `_PI_VERTEX_ONLY_MODELS` now restricts `gemini-4-argon` to `provider: google-vertex`.
- **Post-promo and upcoming cache-write pricing:** Gemini 4 Argon and Carbon moved from
  their expired 2026-11-30 promotional rates to Google’s standard $4.00 / $20.00 / $0.20
  (`mp-qshs`). Starting **2027-01-12**, Google begins charging `1.25x` base input for
  cache writes across Gemini 4 and Gemini Helium ($5.00 Argon/Carbon, $3.75 Neon, $1.875
  Hydrogen/Helium); noted in `pricing.md` for the January refresh.
  Gemini 3.6, 3.7, and 3.8 Flash retain their introductory $0.75 / $3.75 / $0.075 rates
  in `actual_price` through 2026-12-31 and $1.50 / $7.50 / $0.15 in `list_price` (pinned
  Pi 1.12.0 already sets its built-in entries to $1.50 / $7.50 / $0.15).
- **Imminent Vertex shutdown:** Vertex AI shuts down `gemini-3.6-flash` and
  `gemini-3.7-flash` on **2027-01-28**. `execution-profiles.default.yaml` and
  `model_catalog.py` warn operators to migrate Vertex workloads to `gemini-hydrogen` or
  `gemini-helium`.
- **Gemini CLI 0.66.0 to 0.73.0:** `models.ts` is byte-identical between `v0.73.0` and
  `v0.74.1`. Compared to `0.66.0`, the diff only refines `gemini-2`/`gemini-3` family
  and `multimodalToolUse` fallbacks; moving aliases (`flash`, `flash-lite`, `pro`,
  `auto`), `chat-base-3` model aliases (`defaultModelConfigs.ts`), dynamic Pro rewrite,
  and the unbounded `getAllSessionFiles` scan in the `0.73.0` bundle are unchanged.
  Neither `gemini-4-*` nor `gemini-helium` has a CLI alias, so they pass through
  unchanged with Metaproc’s `HIGH` thinking-level override.

## DeepSeek, Moonshot, and Vertex MaaS

- **DeepSeek (`deepseek-flash`):** backed by `DeepSeek-V4.1-Flash-1214` (upgraded from
  1017, adding vision/image input at the same $0.30 / $1.20 / $0.006 peak rate card).
- **Moonshot (`moonshot`):** added `kimi-k3.2-flash` ($0.30 / $1.20 / $0.006 / $0.30
  5-minute cache write, $0.60 1-hour write; 1,048,576 context; text and image input).
  Tombstoned `kimi-k2.6` in `REMOVED_MODELS`
  (`replacement="kimi-k3.1-pro or kimi-k3.2-flash"`) and removed it from
  `pi-models.default.json` ahead of Moonshot’s end-of-December K2 shutdown, while
  keeping its historical pricing row.
- **Vertex MaaS (`vertex-maas`):** corrected `deepseek-ai/deepseek-v4.1-flash-maas`
  input modalities from `["text"]` to `["text", "image"]`. Google’s open-models
  deprecation page specifies that the 45-day Preview minimum-availability period is a
  floor rather than a scheduled retirement; no deprecation is announced for
  `glm-5.2-maas` or either `deepseek-v4.1-flash*` MaaS endpoint as of 2026-12-28
  (`mp-jnws` remains open for live MaaS probes).

## Pi 1.5.2 to 1.12.0

Read from the installed Pi 1.12.0 package (`schemas/models.schema.json`, `CHANGELOG.md`,
and `dist/bundle/chunks/`):

- **New built-ins:** Pi 1.12.0 ships `claude-opus-5-6` and `claude-sonnet-5-6`
  (`anthropic`), `gpt-6.3-astra`, `gpt-6.2-astra`, and `gpt-6.2-sol` (`openai`), and
  `gemini-4-carbon`, `gemini-4-hydrogen`, and `gemini-4-neon` (`google` and
  `google-vertex`, alongside `gemini-4-argon` already updated to post-promo $4 / $20 /
  $0.20). All six previously packaged Gemini 4 and GPT-6.2 models moved to
  `MODEL_CATALOG.native_models["pi-cli"]` and were removed from `models[]` in
  `pi-models.default.json`; GPT-6.3 and GPT-6.2 receive `1050000` context-window entries
  in `openai.modelOverrides`.
- **Gemini Helium on `google-vertex`:** Pi 1.12.0 ships `gemini-helium` natively on
  `google` but not `google-vertex`. `pi-models.default.json` defines `gemini-helium` on
  `google-vertex` with Pi 1.11.0+’s required `compat` flags for unversioned Gemini IDs
  (`thinkingConfig: "level"`, `requiresToolCallId: true`, `supportsStrictMode: true`).
- **Schema and adapter checks:** `models.schema.json` accepts `cost` (including `tiers`)
  inside `modelOverrides` and retains `ProviderCompat.supportsMessageThreads` (kept
  `false` on `anthropic`). Pi 1.7.0 removed install telemetry and `PI_TELEMETRY`, so the
  adapter’s `PI_TELEMETRY=0` is now a documented no-op kept for older binaries.
  `--tool-choice` remains absent from `pi --help`; `@google/genai` updated to `3.6.1`.

## Live Smoke Probes (2026-12-28)

All probes used bounded one-turn read-only file-read prompts (reading a temporary
sentinel file) or minimal `"OK"` alias checks via each Metaproc adapter’s own command
builder and environment.

| Adapter | Local CLI | Route | Model / Alias | Observed / Requested ID | Outcome |
| --- | --- | --- | --- | --- | --- |
| `gemini-cli` | 0.73.0 (matches pin) | Vertex AI (`global`, ADC) | `gemini-helium` | Billed `gemini-helium` (18,874 tokens) | **Pass** (`read_file` tool round-trip, `validate_result_event` passed) |
| `pi-cli` | 1.12.0 (matches pin) | `google-vertex` (`global`, ADC, packaged `pi-models.default.json`) | `gemini-helium` | `gemini-helium` | **Pass** (`read` tool round-trip) |
| `pi-cli` | 1.12.0 (matches pin) | `google-vertex` (`global`, ADC, native built-in) | `gemini-4-argon` | `gemini-4-argon` | **Pass** (`read` tool round-trip; confirms Vertex preserves Argon) |
| `pi-cli` | 1.12.0 (matches pin) | `google-vertex` (`global`, ADC, native built-in) | `gemini-4-carbon` | `gemini-4-carbon` | **Pass** (`read` tool round-trip; confirms native migration) |
| `codex-cli` | 0.180.0 (vs pin 0.177.4; identical `models.json`) | ChatGPT sign-in (`~/.codex/auth.json`) | `gpt-6.3-astra` | Rollout requested `gpt-6.3-astra` | **Pass** (shell file-read round-trip; `METAPROC_SKIP_CODEX_VERSION_CHECK=1`) |
| `codex-cli` | 0.180.0 (vs pin 0.177.4; identical `models.json`) | ChatGPT sign-in (`~/.codex/auth.json`) | `gpt-6.2-sol` | Rollout requested `gpt-6.2-sol` | **Pass** (shell file-read round-trip; `METAPROC_SKIP_CODEX_VERSION_CHECK=1`) |
| `claude-code-cli` | 2.1.358 (matches pin) | Anthropic interactive login | `claude-opus-5-6`, `claude-sonnet-5-6`, `opus`, `sonnet` | `system.init.model`: `claude-opus-5-6` (`opus`), `claude-sonnet-5-6` (`sonnet`) | **Auth failure** (local OAuth session expired; CLI parsing and alias resolution verified on 2.1.358, API turn unverified) |
| `pi-cli` | 1.12.0 (matches pin) | `anthropic` (`~/.pi/agent/auth.json`) | `claude-opus-5-6`, `claude-sonnet-5-6`, `opus`, `sonnet` | `message_start`: `claude-opus-5-6` (`opus`), `claude-sonnet-5-6` (`sonnet`) | **Auth failure** (OAuth token refresh HTTP 400; CLI parsing and alias resolution verified on 1.12.0, API turn unverified) |
| `pi-cli` | 1.12.0 | `openai`, `moonshot`, `deepseek`, `vertex-maas` | `gpt-6.3-astra`, `kimi-k3.2-flash`, `deepseek-flash`, MaaS IDs | — | **Unprobed** (no API keys configured locally / MaaS probe deferred under `mp-jnws`) |

## Follow-Up Dates and Open Items

- **2027-01-01:** Gemini 3.6, 3.7, and 3.8 Flash introductory rates ($0.75 / $3.75 /
  $0.075) expire; move `list_price` ($1.50 / $7.50 / $0.15) into `actual_price` in
  `pricing.md`.
- **2027-01-07 / 2027-01-08:** Cool-off exemptions for Claude Code 2.1.358 and Pi 1.12.0
  lapse as both releases clear the 14-day window.
- **2027-01-12:** Google begins billing `1.25x` cache writes across Gemini 4 and Gemini
  Helium; add `cache_write_per_1m` once effective.
- **2027-01-28:** Vertex AI shuts down `gemini-3.6-flash` and `gemini-3.7-flash`; retire
  or migrate `gemini-flash-36` before shutdown.
- **Anthropic live tool-call probe:** re-run bounded `claude-opus-5-6` and
  `claude-sonnet-5-6` probes on Claude Code 2.1.358 and Pi 1.12.0 once local Anthropic
  OAuth credentials are refreshed.
- **Deferred (`mp-1395`):** 1-hour cache-write token accounting in `PriceRates` and
  `logutil/usage.py` remains deferred to a dedicated schema change.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
