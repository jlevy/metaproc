---
title: "Architecture: Testing"
description: How to smoke-test, unit-test, and integration-test standalone Metaproc
author: metaproc team
status: Approved
---
# Architecture: Testing

**Date:** 2026-04-24 (last updated 2026-12-29) **Status:** Approved

Testing is organized into tiers by cost and scope.
Each tier is a named process spec you run via `metaproc run-process`; the table below
maps what to reach for when.

| Tier | Scope | What it covers | Wall clock | Cost |
| --- | --- | --- | --- | --- |
| **smoke-core** | provider-agnostic | standalone lint, type, docs, policy, and unit-test gates | machine-dependent | free |
| **smoke-adapter-\<name\>** | one provider | binary + credential + model-asserted live-prompt round-trip | 10-20s | trivial (1-2 tokens) |
| **smoke-adapters-all** | every provider | Phase-1 auth-check survey + all four per-adapter smokes in parallel | ~45s | trivial (4-8 tokens total) |
| **self-test-local** | local end-to-end | deterministic three-step DAG plus output verification | seconds | free |
| **self-test-cloud-plan** | cloud plan | render a GCP Batch job without dispatch | seconds | free |

Start with `smoke-core`. If it passes, layer on the per-adapter smoke for whichever
provider(s) you are about to use, or run the `smoke-adapters-all` aggregator to probe
every adapter at once.
Only reach for the integration tiers when the smoke tiers are green.

For changes to softschema bindings, process output `schema:` declarations, generated
frontmatter reports or structure-report rendering, run
[softschema-validation.runbook.md](https://github.com/jlevy/metaproc/blob/main/docs/runbooks/softschema-validation.runbook.md)
before any live adapter smoke.
Its default path is no-token and validates the softschema boundary map and a
negative-control failure.

## Tier 1 — `smoke-core` (provider-agnostic)

Runs the standalone repository’s committed lint and pytest gates.
No network, no credentials.

```bash
uv --config-file uv.toml run --frozen metaproc run-process \
  process/self-test/smoke-core.process.md \
  --var RUNS_DIR="$(pwd)/.runs" \
  --var RUN_ID=smoke-core
```

A red result always points at a code regression — no environment state affects this
tier.

## Tier 2 — per-adapter smokes (one live prompt each)

One process per registered adapter.
Each exercises three steps serially: binary presence → credential detection → live
prompt through the real provider backend.

```bash
uv run metaproc run-process process/self-test/smoke-adapter-claude.process.md
uv run metaproc run-process process/self-test/smoke-adapter-codex.process.md
uv run metaproc run-process process/self-test/smoke-adapter-gemini.process.md
uv run metaproc run-process process/self-test/smoke-adapter-pi.process.md
```

Credential requirements per adapter:

| Adapter | Credential | Setup |
| --- | --- | --- |
| `claude-code-cli` | macOS Keychain OAuth *or* `ANTHROPIC_API_KEY` | `claude auth` or Claude Desktop login |
| `codex-cli` | `OPENAI_API_KEY` (passed as `CODEX_API_KEY` when no stored login exists) *or* `~/.codex/auth.json` via `codex login` with `cli_auth_credentials_store = "file"` | See [codex setup](credential-setup.runbook.md) |
| `gemini-cli` | one of: (a) `GEMINI_API_KEY`, (b) `GOOGLE_GENAI_USE_VERTEXAI=true` + `GOOGLE_API_KEY`, (c) `GOOGLE_GENAI_USE_VERTEXAI=true` + `GOOGLE_CLOUD_PROJECT` + ADC | See [credential-setup.md § Gemini](credential-setup.runbook.md#gemini-cli-gemini-cli). The smoke uses mode (c) against `$METAPROC_GCP_PROJECT` so it runs with no Gemini-specific key. |
| `pi-cli` | `~/.pi/agent/auth.json` (plus GCP ADC for `vertex-maas`) | `/login` in `pi`; `gcloud auth application-default login` for MaaS |

The `pi-cli` smoke selects `vertex-maas` with `glm-5.2-maas`. Substitute
`--model <other>` and `--provider <other>` to probe another configured route.
Model selection does not establish pricing or account credit eligibility.

### Model assertion (`--assert-model`)

Each per-adapter smoke passes `--assert-model <model>` on its live-probe step so the
harness verifies the observed model — not just the subprocess exit code.
Metaproc rejects unknown explicit names before command execution, but an upstream CLI
can still resolve aliases or change model routing.
A successful exit alone does not establish which model responded.

The helper parses the CLI’s JSONL stdout for the event that names the model:

| Adapter | Event | Model path | Smoke expected model |
| --- | --- | --- | --- |
| `claude-code-cli` | `system.init` | `model` | `opus` |
| `gemini-cli` | terminal `result` | `stats.models` keys that billed tokens | `gemini-3.1-pro-preview-customtools` |
| `pi-cli` | `message_start` (first assistant) | `message.model` | `glm-5.2-maas` |
| `codex-cli` | session rollout `turn_context` (legacy config preamble when printed) | `model` (requested, not served) | `gpt` |

Claude Code and Pi match a substring; Gemini requires an exact billed model, or for an
alias one of the models Gemini CLI 0.73.0 resolves it to.
Only the Gemini check reads which model billed the call.
Its `init` event is emitted from the configured model before any request leaves the
process, so asserting on it would pass a call the CLI rewrote to another model.
`stats.models` also lists a request that failed, with zero tokens, so the check counts
only the entries that billed tokens, and a run refuses a Gemini result by the same rule.
A probe whose terminal event is missing, or in which no model billed, fails the
assertion rather than passing it.

The other three read a model the CLI names for the call, and fail when the event is
missing:

- Claude Code’s `system.init.model` is the model Claude Code resolved the request to,
  before any response arrives.
  Its terminal `result.modelUsage` carries the models that billed, but the assertion
  does not read it yet.
- Pi’s is `message.model` on the first assistant `message_start` event.
- Codex’s is the requested model, read from the thread’s session rollout because
  codex-cli 0.177.4 prints no config preamble and reports no served model.
  It names the configured model, not the one that answered, so the codex model guarantee
  rests on the adapter’s refusal of unknown models and the separate negative-control
  smoke (invalid `-m <model>` must exit non-zero) — see
  [`smoke-adapters-negative-control.process.md`](https://github.com/jlevy/metaproc/blob/main/process/self-test/smoke-adapters-negative-control.process.md).

### Cloud-dispatch claude credential (Phase 2b)

The per-adapter smoke for Claude explicitly unsets `METAPROC_GCP_SECRET_CLAUDE_CREDS` so
the local smoke stays green when the cloud cred is stale — the local and cloud
credential paths are independent concerns.

To explicitly probe the cloud-dispatch credential stored in GCP Secret Manager, run
`auth-check` directly with the ref:

```bash
uv run metaproc auth-check --live --variant claude-code-cli \
  --claude-secret-ref projects/PROJECT/secrets/NAME/versions/latest
```

Or run `auth-check` with no `--variant` and `METAPROC_GCP_SECRET_CLAUDE_CREDS` set in
the shell; Phase 2b auto-triggers for the no-variant and `--variant claude-code-cli`
combinations.

## Tier 2b — `smoke-adapters-all` (every live adapter in one run)

Aggregator that runs the Phase-1 `auth-check` dry survey plus the four per-adapter
smokes in parallel via `mode: composite`. Single green signal confirms every registered
adapter can dispatch laptop-local today, with model assertion closing the
silent-fallback loop.

```bash
uv run metaproc run-process process/self-test/smoke-adapters-all.process.md
```

Wall clock is bounded by the slowest adapter smoke (typically ~15 s) plus composite
overhead — expect ~45 s end-to-end when every credential is present.
Each composite child runs under its own run subdirectory, so a red child’s logs land
there and a re-run in isolation (`smoke-adapter-<name>.process.md`) gives the tightest
diagnostic.

The aggregator intentionally skips the Phase 2b Secret Manager probe (same reasoning as
the per-adapter claude smoke): a stale cloud credential should not red a laptop-local
aggregator.

## Tier 3 — local integration (`self-test-local`)

Runs the deterministic offline example as a nested process and verifies all outputs:

```bash
uv --config-file uv.toml run --frozen metaproc run-process \
  process/self-test/test-local.process.md \
  --var RUNS_DIR="$(pwd)/.runs" \
  --var RUN_ID=self-test-local
```

See
[process/self-test/test-local.process.md](https://github.com/jlevy/metaproc/blob/main/process/self-test/test-local.process.md)
for step details.

## Tier 4 — cloud planning (`self-test-cloud-plan`)

Renders a GCP Batch job without submitting it.
This validates the optional cloud dependencies, project/image inputs, and job
construction while remaining free and consumer-independent.

```bash
uv --config-file uv.toml run --frozen metaproc run-process \
  process/self-test/test-cloud.process.md \
  --var RUNS_DIR="$(pwd)/.runs" \
  --var RUN_ID=self-test-cloud-plan \
  --var GCP_PROJECT=your-project \
  --var IMAGE=us-central1-docker.pkg.dev/your-project/tools/metaproc:latest
```

See
[process/self-test/test-cloud.process.md](https://github.com/jlevy/metaproc/blob/main/process/self-test/test-cloud.process.md)
for step details.

## Standalone pytest / lint

The same checks that `smoke-core` orchestrates can be invoked directly during iteration:

```bash
make lint-check
make test
```

The `-q` flag suppresses per-test output; drop it to see individual test names.
Add `-k <pattern>` to run a subset.

## Known harness quirks

- `auth-check --live --variant codex-cli` requires the codex permission-mode default set
  by the harness. Fixed in `src/metaproc/commands/auth_check.py` — earlier commits raised
  `ValueError` at dispatch time.
- `auth-check --variant <non-claude>` correctly scopes Phase 2b out; setting
  `METAPROC_GCP_SECRET_CLAUDE_CREDS` alongside a non-claude variant no longer pollutes
  the per-adapter signal.
- `--assert-model` for `codex-cli` reads the requested model from the session rollout
  (or a legacy config preamble), because codex-cli 0.177.4 reports no served model.
  The model guarantee for codex comes from the adapter’s refusal of unknown models and
  the separate negative-control smoke, not from stream parsing.
  See
  [`smoke-adapters-negative-control.process.md`](https://github.com/jlevy/metaproc/blob/main/process/self-test/smoke-adapters-negative-control.process.md).
- `--max-concurrency` is not yet honored for sibling code-mode steps.
  Composite children already parallelize, so this only affects code-mode aggregators.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
