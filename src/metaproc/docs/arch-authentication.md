---
title: "Architecture: Authentication and Credentials"
description: Credential vehicles (A and B), the per-attempt slot lifecycle, the metaproc auth-pool, and how the system structurally prevents cross-account leakage.
author: metaproc team
status: Approved
---
# Architecture: Authentication and Credentials

**Date:** 2026-04-21 (last updated 2026-12-30) **Status:** Approved

## Overview

Technical reference for every authentication and credential path used by metaproc across
local development, cloud dispatch (GCP Batch orchestrator and workers, and
`metaproc gcp run`), and every registered model adapter (`claude-code-cli`, `codex-cli`,
`gemini-cli`, and `pi-cli`). It covers the environment-variable registry, the GCP
credential resolution chain, the labeled credential pool (Vehicle A static OAuth tokens
and Vehicle B stored login credentials), the legacy two-hop Keychain-to-Secret-Manager
flow, Codex CLI authentication, Pi CLI provider authentication (including Vertex MaaS
token injection and `google-vertex` ADC), the Secret Manager reference registry and
container hydration contract, and the `auth-check` verification command.

Primary sources: [metaproc-design.md](metaproc-design.md),
[arch-cloud-execution.md](arch-cloud-execution.md),
[credential-setup.runbook.md](credential-setup.runbook.md), and the code paths
referenced inline.

## Goals and Non-Goals

### Goals

- Document every credential type, how it enters the process, and how it reaches the
  component that consumes it.
- Make precedence rules for each credential explicit so operators know what wins when
  multiple modes are set.
- Map every auth-relevant environment variable to its consumer and owning module.
- Document the anti-leakage invariant (`SecretRef.resolve`), reference-only Batch secret
  hydration, per-attempt credential slot isolation, and the labeled credential pool.

### Non-Goals

- Operator setup walkthroughs, which live in
  [credential-setup.runbook.md](credential-setup.runbook.md) and
  [cloud-dispatch.runbook.md](cloud-dispatch.runbook.md).
- Model cost or routing policy.
- Non-metaproc authentication (IDE sign-in, external websites).

## System Context

Credentials flow through four surfaces:

1. **Operator shell and `.env` file:** plaintext API keys and a base64 GCP
   service-account key, loaded at Typer startup by `src/metaproc/cli.py`
   (`_load_dotenv`).
2. **Local credential store and OS Keychain:** Vehicle A setup-tokens minted via
   `claude setup-token` (`metaproc auth setup`), local pool storage at
   `~/.metaproc/credentials.json`, macOS Keychain for Claude Code `/login` blobs, and
   `~/.codex/auth.json` for Codex ChatGPT logins.
3. **GCP Secret Manager:** the source of truth for every credential delivered to a Batch
   job, both static/provider refs (`SecretRefSet`) and cloud pool labels
   (`--backend gcp-secret-manager`). Dispatch carries version resource names only; the
   container fetches their values under its attached service account before bootstrap.
4. **GCP service-account ADC:** used on Batch worker and orchestrator VMs via the
   attached service account and the GCE metadata server.

```text
┌────────────────┐    ┌────────────────────────┐    ┌───────────────────────────┐
│ Laptop .env    │    │ Local pool / Keychain  │    │ GCP Secret Manager        │
│ (API keys,     │    │ (~/.metaproc/creds,    │    │ (gh-token, provider keys, │
│  GCP_CREDS_B64)│    │  Claude / Codex OAuth) │    │  auth-pool secrets)       │
└────────┬───────┘    └───────────┬────────────┘    └─────────────┬─────────────┘
         │                        │                               │
         │ _load_dotenv()         │ auth setup / push             │ container-side fetch
         ▼                        ▼                               ▼
   ┌────────────────────────────────────────────────────────────────────┐
   │                            os.environ                               │
   │          (masked via SECRET_VARS in `metaproc env`)                 │
   └──────────────────────────────┬─────────────────────────────────────┘
                                  │
                                  ▼
   ┌────────────────────────────────────────────────────────────────────┐
   │          MetaprocEnv enum (metaproc.config.env_vars)                │
   │       Typed accessors: .read_str / .read_int / .read_path           │
   └──────────────────────────────┬─────────────────────────────────────┘
            ├──► gcp_credentials.py         (ADC and token refresh)
            ├──► adapters/*.py              (check_auth, prepare_env, bootstrap, slot)
            ├──► dispatch/secret_refs.py    (typed reference registry)
            ├──► dispatch/credential_pool.py & slot_coordinator.py (auth pool)
            ├──► cloud/gcp/secret_hydration.py (container-side resolution)
            └──► commands/auth_check.py     (Phase 1/2/2b/3 verification)
```

## Design

### Components

#### 1. `MetaprocEnv`: Typed Env-Var Registry

**File:** `src/metaproc/config/env_vars.py`

Every environment variable read in metaproc flows through one enum member declared with
a factory (`real`, `tunable`, `secret`, `optional`) carrying metadata (kind,
description, example).
Empty strings and the literal `"changeme"` are treated as unset.
The factories live in `src/metaproc/config/env_enum.py`.

**Auth-relevant members** (`src/metaproc/config/env_vars.py`):

| Env var | Kind | Consumers |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | `secret` | `claude-code-cli` (API-key mode), `pi-cli` (`anthropic` provider) |
| `OPENAI_API_KEY` | `secret` | `codex-cli` (Vehicle A API-key mode), `pi-cli` (`openai` provider) |
| `CODEX_API_KEY` | `secret` | Direct env key read by `codex exec`; outranks stored logins and is removed from pooled slots |
| `CODEX_ACCESS_TOKEN` | `secret` | Codex personal access or agent identity token; outranks stored logins and is removed from pooled slots |
| `DEEPSEEK_API_KEY` | `secret` | `pi-cli` (`deepseek` provider, DeepSeek V4 direct API) |
| `MOONSHOT_API_KEY` | `secret` | `pi-cli` (`moonshot` provider, Kimi direct API) |
| `GEMINI_API_KEY` | `secret` | `gemini-cli` (direct API), `pi-cli` (`google` provider) |
| `GOOGLE_API_KEY` | `secret` | `gemini-cli` (Vertex AI Express fallback) |
| `GOOGLE_GENAI_USE_VERTEXAI` | `optional` | `gemini-cli` Vertex AI mode switch (must be exactly `true`) |
| `GOOGLE_GENAI_USE_GCA` | `optional` | `gemini-cli` Login with Google switch, checked first |
| `GOOGLE_GEMINI_BASE_URL` | `optional` | `gemini-cli` gateway mode |
| `GOOGLE_CLOUD_ACCESS_TOKEN` | `optional` | `gemini-cli` Login with Google without a cached login |
| `GEMINI_FORCE_ENCRYPTED_FILE_STORAGE` | `optional` | `gemini-cli` keychain/encrypted-file storage switch |
| `GOOGLE_CLOUD_PROJECT` | `optional` | `pi-cli` (`google-vertex` routing), `gemini-cli` (Vertex ADC mode), Vertex SDK |
| `PERPLEXITY_API_KEY` | `secret` | Web-search provider |
| `GH_TOKEN` | `secret` | Git credential helper on Batch containers |
| `GH_PROMPT_DISABLED` | `real` | `gh` CLI non-interactive prompt suppression |
| `GCP_CREDENTIALS_BASE64` | `secret` | `gcp_credentials.py` (laptop and CI ADC bootstrap) |
| `GOOGLE_APPLICATION_CREDENTIALS` | `optional` | Standard GCP ADC key-file path |
| `CLAUDE_CODE_CREDS_JSON` | `secret` | Legacy Batch Claude OAuth blob hydrated from Secret Manager; consumed by `ClaudeCodeCliAdapter.bootstrap()` |
| `CODEX_CREDS_JSON` | `secret` | Batch Codex ChatGPT-OAuth blob hydrated from Secret Manager; consumed by `CodexCliAdapter.bootstrap()` |
| `CLAUDE_CONFIG_DIR` | `optional` | Overrides Claude Code config directory (default `~/.claude`); used by pool slots |
| `CODEX_HOME` | `optional` | Overrides Codex CLI home directory (default `~/.codex`); used by pool slots and workers |
| `METAPROC_GCP_SERVICE_ACCOUNT` | `tunable` | Explicit SA email attached to Batch VMs; required for Secret Manager bindings and cloud auth pools |
| `METAPROC_GCP_SECRET_REFS_JSON` | `optional` | Dispatcher-owned JSON map of runtime env names to Secret Manager version refs |
| `METAPROC_GCP_SECRET_GH_TOKEN` | `optional` | Secret Manager ref for `GH_TOKEN` |
| `METAPROC_GCP_SECRET_CLAUDE_CREDS` | `optional` | Secret Manager ref for `CLAUDE_CODE_CREDS_JSON` |
| `METAPROC_GCP_SECRET_CODEX_CREDS` | `optional` | Secret Manager ref for `CODEX_CREDS_JSON` |
| `METAPROC_GCP_SECRET_OPENAI_API_KEY` | `optional` | Secret Manager ref for `OPENAI_API_KEY` |
| `METAPROC_GCP_SECRET_DEEPSEEK_API_KEY` | `optional` | Secret Manager ref for `DEEPSEEK_API_KEY` |
| `METAPROC_GCP_SECRET_MOONSHOT_API_KEY` | `optional` | Secret Manager ref for `MOONSHOT_API_KEY` |
| `METAPROC_AUTH_POOL` | `optional` | Pool owner name (defaults to `$USER`) |
| `METAPROC_AUTH_BACKEND` | `optional` | Storage backend (`local` or `gcp-secret-manager`) |
| `METAPROC_AUTH_POOL_RUN` | `optional` | Set to `1` by slot/worker coordinators so legacy adapter `bootstrap()` is a no-op |
| `METAPROC_AUTH_POOL_LOCK_DIR` | `optional` | Override directory for Vehicle B per-label locks (default `~/.metaproc/auth-pool/locks`) |
| `METAPROC_AUTH_POOL_LOCK_TIMEOUT_S` | `optional` | Override Vehicle B lock wait timeout in seconds (default 300) |
| `METAPROC_AUTH_ACCOUNT` | `optional` | Adapter type for pool dispatch (forwarded as `--auth-account`) |
| `METAPROC_AUTH_FALLBACK_POLICY` | `optional` | Fallback policy (`none\|same-provider\|cross-provider\|both`) |
| `METAPROC_AUTH_POLICY` | `optional` | Label selection policy (`priority-order\|round-robin\|least-active`) |
| `METAPROC_AUTH_INCLUDE_LABELS` | `optional` | CSV of included pool labels |
| `METAPROC_AUTH_EXCLUDE_LABELS` | `optional` | CSV of excluded pool labels |
| `METAPROC_AUTH_CROSS_QUOTA_GROUP` | `optional` | Set to `false` to disable cross-quota-group expansion on 429 cooling |

Under Vehicle A, `ClaudeCodeCliAdapter.credential_scope_env` injects
`CLAUDE_CODE_OAUTH_TOKEN` directly into the child slot environment (and
`metaproc auth push` accepts it as a token-sourcing fallback when neither `--token-file`
nor piped stdin is given).

`SECRET_VARS` (`src/metaproc/config/env_vars.py`) is an explicit
`frozenset[MetaprocEnv]` masked by `metaproc env` and introspection outputs.
`METAPROC_GCP_SECRET_*` refs are included in `SECRET_VARS` because they expose project
structure even though they point to secrets rather than holding secret values.

#### 2. `.env` Loading at CLI Startup

**File:** `src/metaproc/cli.py` (`_load_dotenv`)

Walks upward from the current working directory to locate the nearest `.env` and injects
`KEY=VALUE` lines via `os.environ.setdefault()`, so the existing shell environment
always wins over `.env`. Called from the Typer root callback so every subcommand sees
the loaded variables.

#### 3. GCP Credential Resolution (`gcp_credentials.py`)

**File:** `src/metaproc/cloud/gcp/gcp_credentials.py`

Initializes a `google.auth` credentials object with the
`https://www.googleapis.com/auth/cloud-platform` scope and provides `get_access_token()`
with a 10-minute proactive refresh margin (`GCP_TOKEN_REFRESH_MARGIN_MINUTES` from
`settings.py`), synchronized by a module-level `threading.Lock`.

Resolution order (standard `google.auth.default()` chain with one metaproc pre-step):

1. `GOOGLE_APPLICATION_CREDENTIALS`: path to a service-account JSON key file, respected
   verbatim.
2. `GCP_CREDENTIALS_BASE64`: base64-encoded service-account key decoded to
   `${TMPDIR}/gcp/keys/sa-key.json` at mode `0600`
   (`_bootstrap_credentials_from_base64`), then wired into
   `GOOGLE_APPLICATION_CREDENTIALS`.
3. GCE metadata server: used automatically on GCP VMs.
4. User ADC from `gcloud auth application-default login`: final fallback.

**Attached-identity suppression (`_should_prefer_attached_gcp_identity`):** skips base64
decoding when either a nonempty `BATCH_TASK_INDEX` proves GCP Batch execution or a
configured Filestore path is an actual mounted filesystem (a configured server alone
does not trigger suppression).
This preserves the attached service account on Batch and persistent GCP hosts.

**Token refresh (`get_access_token`):** refreshes if `not creds.valid` or expiry is
within the refresh margin, logging only the token’s SHA-256 prefix (first 8 hex chars).

**Related module:** `src/metaproc/cloud/gcp/resolve_token.py` exposes
`resolve_gcp_token()`, called by `pi-cli` Vertex MaaS injection, `auth-check`, and
`run_parallel` / `run_process` batch boundaries.

#### 4. Secret Manager Reference Registry and Hydration

**Files:** `src/metaproc/dispatch/secret_refs.py` and
`src/metaproc/cloud/gcp/secret_hydration.py`

```python
known_refs = SecretRefSet.all_known()
runtime_refs = known_refs.resolve_env_refs()
attach_secret_refs(env_vars, runtime_refs)
```

Every credential delivered to a Batch job flows through this typed registry.
Each `SecretRef` names the target runtime env var, the operator-side env var holding a
Secret Manager version resource, and a human description.

`SecretRef.resolve()` enforces the anti-leakage invariant:

- If the Secret Manager ref env var is set, return the Secret Manager resource name.
- Otherwise, if the plaintext env var is set, raise `RuntimeError` so dispatch fails
  instead of embedding plaintext in the Batch job spec (visible via
  `gcloud batch jobs describe`).
- Otherwise, return `""`.

`SecretRefSet.resolve_env_refs()` returns `{target_env: version_resource}`. Dispatch
serializes that reference-only map into `METAPROC_GCP_SECRET_REFS_JSON`; it does not use
Batch `Environment.secret_variables`, whose expanded values can appear in Batch agent
logs. Each container entrypoint calls `hydrate_secret_env()` before bootstrap, which
validates every binding, fetches all versions through the Secret Manager API under
`METAPROC_GCP_SERVICE_ACCOUNT`, and updates `os.environ` atomically only after every
fetch succeeds.

Adding a direct-API provider credential requires only adding its `ProviderSpec` in
`src/metaproc/config/providers.py` (`gcp_secret_refs()`); static non-provider refs live
in `SecretRefSet.all_known()`.

#### 5. Adapter Protocol: Auth-Relevant Methods

**File:** `src/metaproc/adapters/base.py`

Every registered adapter implements three base auth methods:

- `check_auth() -> AuthStatus`: reports whether the CLI binary exists and credentials
  are discoverable (consumed by `auth-check` Phase 1).
- `prepare_env(env, merged_config) -> dict[str, str]`: transforms the subprocess
  environment (for example, stripping `CLAUDECODE`, setting `PI_SKIP_VERSION_CHECK=1`
  and `PI_TELEMETRY=0`, or passing `OPENAI_API_KEY` as `CODEX_API_KEY` when no stored
  Codex login exists).
- `bootstrap(home: Path) -> None`: materializes container-level credential files once
  per task when not running under pool dispatch (`METAPROC_AUTH_POOL_RUN=1`).

Adapters participating in the labeled credential pool (`claude-code-cli` and
`codex-cli`) also implement the runtime-checkable `AuthCapableCliAdapter` protocol
(probed via `get_auth_capable` in `src/metaproc/adapters/registry.py`):

- `credential_scope_env(slot_dir, *, vehicle=None, blob="")` and
  `credential_scrub_env(*, vehicle=None)`: scope and scrub per-slot environment vars.
- `materialize_credential(slot_dir, blob, *, vehicle=None)`: prepares the slot on disk
  (writes `.credentials.json` or `.codex/auth.json` and `config.toml` under Vehicle B;
  asserts an empty slot under Vehicle A).
- `capture_credential()`: reads the native host credential for `auth push`.
- `classify_failure(exc, stderr, session_log_path) -> AuthFailureClassification`: maps
  failures to pool state transitions and severities.
- `flush_refreshed_credential(slot_dir)`: detects post-run token rotation for Vehicle B.
- `debug_capture_args(slot_dir)` and `diagnostic_filenames()`: capture and preserve
  non-secret adapter debug logs alongside the captured session log.
- `setup_token_command()`: returns interactive mint argv (such as
  `["claude", "setup-token"]`) for `metaproc auth setup`, or `None`.
- `query_quota_usage(slot_dir)` and
  `query_live_quota(slot_dir, *, vehicle=None, blob="")`: report derived and live vendor
  quota headroom.

Adapters that also preserve CLI-owned transcripts implement the separate
`NativeSessionLogCapable` protocol (`native_session_log_sets()`).

`ADAPTER_REGISTRY` (`src/metaproc/adapters/registry.py`) registers all four adapters:
`claude-code-cli`, `codex-cli`, `gemini-cli`, and `pi-cli`.

#### 6. `auth-check` Command (Phase 1, 2, 2b, and 3)

**File:** `src/metaproc/commands/auth_check.py`

Operator-facing credential and connectivity verification:

- **Phase 1 (environment and credential audit):** always runs.
  Checks disk space (`engine.preflight.check_disk_space`), resolves a GCP token via
  `resolve_gcp_token()` (non-fatal when `metaproc[gcp]` is not installed), and calls
  `check_auth()` for every registered adapter (or the selected `--variant`).
- **Phase 2 (`--live`):** writes `"Respond with exactly: OK"` to a temporary file and
  invokes each adapter’s `build_command()` under `prepare_env()`. For `pi-cli` on
  `vertex-maas`, injects a fresh GCP token and runs a `pi --list-models` registration
  gate to prevent silent provider fallback.
- **Phase 2b (`--claude-secret-ref` or `$METAPROC_GCP_SECRET_CLAUDE_CREDS`):** fetches a
  Claude OAuth blob from Secret Manager, validates its payload shape, writes it into a
  throwaway `HOME/.claude/.credentials.json`, unsets inherited `ANTHROPIC_API_KEY`, and
  runs `claude -p`. Scoped out when `--variant` selects a non-Claude adapter.
- **Phase 3 (`--run-dir`):** confirms the run directory exists, is writable, and has a
  readable `progress.md` items list.

Key helpers:

- `_resolve_variant_target(variant)`: resolves an execution-profile name or adapter name
  to its adapter, model, provider, and profile adapter config; unknown names error.
- `_infer_pi_provider(model_name)`: delegates to `config.providers.infer_provider`
  (`*-maas` → `vertex-maas`, `gemini-*` → `google-vertex`, `claude-*` → `anthropic`,
  `gpt-*`/`o3*`/`o4-*` → `openai`, `deepseek-*` → `deepseek`, `kimi-*` → `moonshot`).
- `_run_claude_secret_live_check(secret_ref)`: validates a Secret Manager Claude payload
  in an isolated Claude home.

Exit code is `0` on full pass and `1` on any failure.

#### 7. `claude-auth` and `codex-auth` Commands (Single-Secret Legacy Surface)

**Files:** `src/metaproc/commands/claude_auth.py` and
`src/metaproc/commands/codex_auth.py`

Manage single-secret OAuth blobs in GCP Secret Manager alongside the labeled
`metaproc auth` pool:

- `metaproc claude-auth` (macOS): `push` reads the `Claude Code-credentials` Keychain
  item via `security find-generic-password -w`, validates the top-level `claudeAiOauth`
  key, and pipes it via stdin to `gcloud secrets versions add --data-file=-` (zero
  plaintext on disk). It requires `METAPROC_GCP_SERVICE_ACCOUNT` to grant
  `roles/secretmanager.secretAccessor` (there is no default service account constant;
  `_resolve_batch_sa()` refuses if the variable is unset).
  Default secret name: `claude-code-creds-<username>`. `show` prints metadata and IAM
  policy without the payload; `rotate` pushes a new version and destroys prior enabled
  versions.
- `metaproc codex-auth`: `push`, `show`, and `rotate` manage `~/.codex/auth.json`
  (validating `auth_mode == "chatgpt"` and rejecting API-key blobs) in Secret Manager
  for `METAPROC_GCP_SECRET_CODEX_CREDS`, also requiring `METAPROC_GCP_SERVICE_ACCOUNT`.

### Auth Flows by Use Case

#### UC-1: Laptop Run with `ANTHROPIC_API_KEY` (Pay-Per-Token Claude)

1. Operator exports `ANTHROPIC_API_KEY=sk-ant-...` in the shell or `.env`.
2. `_load_dotenv()` seeds `os.environ`.
3. `ClaudeCodeCliAdapter.check_auth()` detects the key and reports
   `auth_mode="api-key"`.
4. `claude -p` reads `ANTHROPIC_API_KEY` directly from its environment; `prepare_env`
   strips inherited `CLAUDECODE`.

#### UC-2: Laptop Run with Personal Plan (Interactive Login)

1. Operator has run `claude login`; OAuth tokens live in `~/.claude/.credentials.json`
   or macOS Keychain.
2. `check_auth()` sees `~/.claude/` with no `ANTHROPIC_API_KEY` and reports
   `auth_mode="interactive-login"`.
3. The CLI subprocess uses its stored credential directly.

**Precedence trap:** if both `ANTHROPIC_API_KEY` and stored credentials exist, Claude
Code silently prefers `ANTHROPIC_API_KEY` and bills per-token.
Keep `ANTHROPIC_API_KEY` unset for subscription runs.

#### UC-3: GCP Batch Worker with Personal-Plan Claude

New deployments use the labeled credential pool (`metaproc auth setup` and
`--auth-account claude-code-cli`) described under [Credential Pool](#credential-pool).
The single-secret two-hop path remains supported for compatibility; see
[credential-setup.runbook.md](credential-setup.runbook.md#claude-code-cli-claude-code-cli)
and
[cloud-dispatch.runbook.md](cloud-dispatch.runbook.md#4-dispatch-a-multi-vm-process).

```text
macOS Keychain                                  ┐
  │ security find-generic-password -w           │ one-time per user
  ▼                                              │
[stdin pipe]                                     │
  │ gcloud secrets versions add --data-file=-    │
  ▼                                              │
GCP Secret Manager: claude-code-creds-<user>    ┘

Dispatch time (per Batch job):
  METAPROC_GCP_SECRET_CLAUDE_CREDS
  → SecretRefSet.resolve_env_refs()
  → METAPROC_GCP_SECRET_REFS_JSON = {"CLAUDE_CODE_CREDS_JSON": ref}
  → container Secret Manager API fetch under METAPROC_GCP_SERVICE_ACCOUNT
  → container env has CLAUDE_CODE_CREDS_JSON=<json-blob>

Container bootstrap (once per task, when not in pool mode):
  worker_entrypoint.main()
  → bootstrap_container()
  → for adapter in ADAPTER_REGISTRY.values(): adapter.bootstrap(home)
  → ClaudeCodeCliAdapter.bootstrap(home):
       creds_json = os.environ.pop("CLAUDE_CODE_CREDS_JSON")
       validate JSON, require "claudeAiOauth" key
       write home/.claude/.credentials.json (mode 0600, dir 0700)
```

`ANTHROPIC_API_KEY` must stay unset.
See [arch-cloud-execution.md](arch-cloud-execution.md#310-secret-manager-integration).

#### UC-4: Laptop Run with Pi CLI (Direct-API Providers)

1. `check_auth()` checks `~/.pi/agent/auth.json` first (from `pi /login`); if present,
   reports `auth-json`.
2. Otherwise scans the provider API keys registered in
   `src/metaproc/config/providers.py` (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
   `DEEPSEEK_API_KEY`, `MOONSHOT_API_KEY`, `GEMINI_API_KEY`) plus `GOOGLE_CLOUD_PROJECT`
   for Vertex.
3. Pi CLI reads the relevant env var directly.
4. `prepare_env` sets `PI_SKIP_VERSION_CHECK=1` and `PI_TELEMETRY=0`; command
   construction passes `--no-mcp` so Pi’s built-in MCP extension cannot add tools beyond
   the `--tools` allowlist.

Valid providers accepted by `validate_config`: the seven registered providers
(`vertex-maas`, `anthropic`, `openai`, `deepseek`, `moonshot`, `google`,
`google-vertex`), plus Pi’s built-in `azure` and `amazon-bedrock` (not wired for
credential detection or Batch injection).

#### UC-5: Laptop Run with Pi CLI and Vertex MaaS (GLM-5.2, DeepSeek V4.1 Flash)

Vertex MaaS exposes an OpenAI-compatible endpoint at
`https://aiplatform.googleapis.com/v1/projects/<PROJECT>/locations/global/endpoints/openapi`
and requires a GCP access token as the bearer credential:

1. `build_pi_models_json` (`src/metaproc/cloud/gcp/batch_backend.py`) starts from
   `src/metaproc/data/pi-models.default.json` and overlays `~/.pi/agent/models.json`.
2. The packaged `vertex-maas` provider defines an `apiKey` shell command that prints
   `METAPROC_PI_API_KEY` when set and otherwise runs `gcp-access-token.sh`, with
   `"authHeader": true`.
3. Metaproc resolves a GCP access token once per batch boundary (in `run_parallel.py`
   and `run_process.py`) via `resolve_gcp_token()` when `adapter_type == "pi-cli"`,
   `provider.startswith("vertex")`, and `backend == "local"`.
4. The token is stored in `merged_config["api_key"]`, and `prepare_env` passes it to the
   subprocess as `METAPROC_PI_API_KEY`.
5. `google.auth` refreshes tokens proactively before expiry; failures raise with no
   degraded fallback.

#### UC-6: GCP Batch Worker with Pi CLI and Vertex MaaS

Same logical flow as UC-5, except the GCP token comes from ADC via the attached service
account (`METAPROC_GCP_SERVICE_ACCOUNT`) instead of a local base64 key.

Per-container rewrites in `_rewrite_pi_models_json`
(`src/metaproc/cloud/gcp/batch_backend.py`):

- `apiKey` values beginning with `!gcloud` are rewritten to print `METAPROC_PI_API_KEY`
  when set and otherwise run `gcp-access-token.sh` (containers do not ship `gcloud`).
- A bare `*_API_KEY` variable name (such as `"OPENAI_API_KEY"`) is rewritten to
  `"$OPENAI_API_KEY"` with a warning so Pi expands the env var instead of sending a
  literal string.
- Batch dispatch requires `$NAME` environment references (or `Bearer ${NAME}` /
  `Basic ${NAME}` for headers) and refuses literal API keys or custom headers before
  submitting the job.
- Vertex `baseUrl` project paths are normalized to the dispatch project ID.

`GOOGLE_CLOUD_LOCATION=global` is set on every worker and orchestrator container.

#### UC-7: Pi CLI with `google-vertex` Provider (First-Party Gemini on Vertex)

Uses Pi’s native `google-vertex` API (`@google/genai` SDK) with
`"apiKey": "gcp-vertex-credentials"` (ADC), requiring `GOOGLE_CLOUD_PROJECT` and
`GOOGLE_CLOUD_LOCATION=global`. Uses local ADC on laptops and the attached service
account on Batch VMs.

#### UC-8: Gemini CLI Adapter (`gemini-cli`)

**File:** `src/metaproc/adapters/gemini_cli.py`

Modes checked in Gemini CLI’s precedence order (each boolean switch must be exactly
`true`):

- `GOOGLE_GENAI_USE_GCA`: Login with Google.
  Because the default private Gemini home holds no login, `check_auth` reports not ready
  and `prepare_env` refuses launch unless `GOOGLE_CLOUD_ACCESS_TOKEN`,
  `GOOGLE_APPLICATION_CREDENTIALS`, a home template, or a configured auth type supplies
  credentials. `GEMINI_FORCE_ENCRYPTED_FILE_STORAGE` is not counted because without a
  usable OS keychain the CLI stores the login inside the Gemini home.
- `GOOGLE_GENAI_USE_VERTEXAI`: Vertex AI mode; uses `GOOGLE_API_KEY` if present (Vertex
  AI Express), otherwise `GOOGLE_CLOUD_PROJECT` and ADC.
- `GOOGLE_GEMINI_BASE_URL`: gateway mode, sending `GEMINI_API_KEY` if set.
- `GEMINI_API_KEY`: direct API mode.

#### UC-9: `GH_TOKEN` for Private-Repo Clone in Containers

1. Operator sets
   `METAPROC_GCP_SECRET_GH_TOKEN=projects/<proj>/secrets/gh-token/versions/latest`.
2. Dispatch places only the version resource in `METAPROC_GCP_SECRET_REFS_JSON`.
3. The container hydrates `GH_TOKEN`, and `bootstrap_container()`
   (`src/metaproc/cloud/gcp/container_bootstrap.py`) removes it from the environment and
   exposes it only to a temporary git askpass helper during sparse clones.
4. Setting plaintext `GH_TOKEN` locally without `METAPROC_GCP_SECRET_GH_TOKEN` causes
   dispatch to refuse the job.

Both the Batch service account (`METAPROC_GCP_SERVICE_ACCOUNT`) and the Cloud Build
builder service account need `roles/secretmanager.secretAccessor` on the `gh-token`
secret. See
[credential-setup.runbook.md §`GH_TOKEN` via Secret Manager](credential-setup.runbook.md#gh_token-via-secret-manager).

#### UC-10: `metaproc gcp run` Arbitrary Commands

**File:** `src/metaproc/cloud/gcp/gcp_run_entrypoint.py`

Submits a single-task Batch job running an arbitrary command (including a full
single-host `run-process --backend local` DAG) with the dispatcher’s current wheel and
workspace. Shares `batch_backend.py`, `SecretRefSet`, and `secret_hydration.py`:

- Requires `METAPROC_GCP_SERVICE_ACCOUNT` whenever any secret or Secret Manager auth
  pool is bound.
- Uses reference-only dispatch and container-side atomic hydration.
- Invokes `adapter.bootstrap(home)` for every registered adapter before executing the
  command.

### Data Model

#### `AuthStatus`

**File:** `src/metaproc/adapters/base.py`

```python
@dataclass(frozen=True)
class AuthStatus:
    adapter_type: str
    cli_found: bool
    cli_path: str | None
    credentials_found: bool
    auth_mode: str          # "api-key" | "interactive-login" | "auth-json" | "api-key (...)" | "none"
    details: str
    setup_hint: str
```

Returned by every adapter’s `check_auth()` and consumed by `auth-check` and
`metaproc env`.

#### `GCPBatchConfig`

**File:** `src/metaproc/cloud/gcp/batch_backend.py`

Frozen dataclass carrying Batch submission infrastructure (`project`, `region`,
`service_account_email`, `filestore_*`). Secret bindings travel as a separate dispatch
payload, not inside `GCPBatchConfig`.

### Interfaces

#### External Systems Touched

| System | Credential | Used by |
| --- | --- | --- |
| Anthropic API | `ANTHROPIC_API_KEY` | `claude-code-cli` (API mode), `pi-cli` (`anthropic`) |
| Anthropic OAuth (Personal Plan) | `CLAUDE_CODE_OAUTH_TOKEN` (Vehicle A) or `~/.claude/.credentials.json` (Vehicle B) | `claude-code-cli` (subscription and pool) |
| OpenAI API | `OPENAI_API_KEY` (or `CODEX_API_KEY`) | `codex-cli` (Vehicle A), `pi-cli` (`openai`) |
| OpenAI ChatGPT OAuth | `~/.codex/auth.json` | `codex-cli` (Vehicle B and pool) |
| DeepSeek API | `DEEPSEEK_API_KEY` | `pi-cli` (`deepseek`) |
| Moonshot API | `MOONSHOT_API_KEY` | `pi-cli` (`moonshot`) |
| Google AI Studio | `GEMINI_API_KEY` | `gemini-cli`, `pi-cli` (`google`) |
| GCP Vertex AI (MaaS) | GCP access token | `pi-cli` (`vertex-maas`) |
| GCP Vertex AI (native Gemini) | ADC | `pi-cli` (`google-vertex`), `gemini-cli` (Vertex mode) |
| GCP Secret Manager | Attached-service-account ADC | Container entrypoint hydration and cloud auth pool |
| GCP Batch API | ADC | `worker_dispatch`, `orchestrator_dispatch`, `gcp_run_dispatch` |
| GCP Filestore (NFS) | Network-level (VPC) | All cloud VMs |
| GCP Cloud Storage | ADC | `container_bootstrap._download_from_gcs` |
| GitHub (private clone) | `GH_TOKEN` | Container-level git askpass helper |
| Perplexity | `PERPLEXITY_API_KEY` | Web-search provider |

#### Internal Contracts

- `Adapter.check_auth() -> AuthStatus`: verification contract consumed by `auth-check`.
- `Adapter.bootstrap(home) -> None`: container-side credential materialization hook.
- `AuthCapableCliAdapter`: slot scoping, scrubbing, materialization, failure
  classification, diagnostics, setup-token minting, and quota queries.
- `SecretRefSet.resolve_env_refs()` and `hydrate_secret_env()`: reference-only Batch
  credential delivery contract.

## Trade-Offs and Alternatives

### Decision 1: Typed `MetaprocEnv` Enum, Not Scattered `os.getenv` Calls

**Chosen approach:** every environment-variable read goes through a `MetaprocEnv` member
declared with a factory (`real`, `tunable`, `secret`, `optional`).

**Alternatives considered:**

- Scattered `os.getenv("FOO", default)` calls, rejected because drift and per-site
  masking errors are inevitable.
- Pydantic `BaseSettings`, rejected because a flat enum gives a simpler single registry
  for `.env.example` generation (`metaproc env --template`) and explicit `SECRET_VARS`
  masking.

**Rationale:** one source of truth for documentation, template generation, secret
masking, and introspection.
`tests/test_env_vars_coverage.py` enforces that every environment-variable read in
`src/metaproc/` goes through `MetaprocEnv`.

### Decision 2: Secret Manager Required for Every Batch-Injected Credential

**Chosen approach:** typed `SecretRefSet` with fail-closed plaintext refusal and
container-side atomic hydration.

**Alternatives considered:**

- Plaintext env vars on Batch, rejected because `gcloud batch jobs describe` exposes
  job-spec env vars.
- Batch `Environment.secret_variables`, rejected because the Batch agent expands secret
  values into its generated container command and those values can reach agent logs.
- Per-credential custom wiring, rejected because adding a new provider secret should be
  a single registry declaration.

### Decision 3: GCP ADC on Cloud VMs, Base64 Blob on Laptops

**Chosen approach:** `_should_prefer_attached_gcp_identity()` skips
`GCP_CREDENTIALS_BASE64` decoding when `BATCH_TASK_INDEX` is nonempty or when a
configured Filestore path is an actual mounted filesystem.

**Alternatives considered:**

- Shipping base64 service-account JSON to cloud VMs via Secret Manager, rejected because
  attached-service-account ADC refreshes automatically with no key material on disk.
- Requiring operators to unset `GCP_CREDENTIALS_BASE64` on cloud VMs, rejected as
  fragile across inherited environments.

### Decision 4: Adapter `bootstrap(home)` for Credential Materialization

**Chosen approach:** adapters convert hydrated credential env vars into mode-0600 files
under `home` and pop the env var immediately.

**Alternatives considered:**

- Container bootstrap writing adapter-specific files directly, rejected because adapters
  own their credential formats.
- Keeping credential JSON in `os.environ` for the job lifetime, rejected because child
  subprocesses and tools would inherit it.

### Decision 5: GCP Token Injection per Batch, Not per Item

**Chosen approach:** `_refresh_gcloud_token()` resolves a Vertex token once per batch
boundary and stores it in `merged_config["api_key"]`.

**Alternatives considered:**

- Per-item resolution, rejected as unnecessary overhead given `google.auth`’s proactive
  refresh margin.
- Pi’s `!gcloud` shell-command source on laptops, rejected because it requires `gcloud`
  on PATH and forks a subprocess per spawn.

## Security Considerations

### Authentication Approach

- **Laptops:** env-var or file-based API keys, local pool
  (`~/.metaproc/credentials.json` at mode `0600`), or base64 service-account key.
  `.env` is gitignored.
- **Cloud VMs:** ADC via the explicit `METAPROC_GCP_SERVICE_ACCOUNT` identity, with no
  long-lived service-account key on disk.
- **Claude Code Personal Plan:** Vehicle A injects static tokens into isolated per-slot
  environments (scrubbing subprocesses locally); legacy `claude-auth` streams Keychain
  blobs via stdin with zero plaintext on disk and pops `CLAUDE_CODE_CREDS_JSON` after
  writing mode-0600 `.credentials.json`.
- **Batch jobs:** every injected credential travels as a Secret Manager version resource
  and is hydrated atomically inside the container; `SecretRef.resolve()` refuses
  plaintext fallthrough.

### Authorization Model

- The explicit Batch service account (`METAPROC_GCP_SERVICE_ACCOUNT`) needs:
  - `roles/secretmanager.secretAccessor` on each bound secret (`gh-token`, provider API
    keys, and any Secret Manager auth-pool secrets).
  - Batch job execution roles on the project.
  - `roles/storage.objectViewer` on wheel and workspace GCS paths (plus object create
    and delete on the `gcp-run` live prefix when using file consoles).
  - VPC attachment for Filestore.
- Operators running `metaproc gcp ...` locally need ADC with equivalent GCP permissions.
- `claude-auth push` and `codex-auth push` idempotently grant
  `roles/secretmanager.secretAccessor` to `METAPROC_GCP_SERVICE_ACCOUNT`.

### Data Protection Measures

- Secret values and `METAPROC_GCP_SECRET_*` refs are masked by `SECRET_VARS` in
  `metaproc env` and introspection output.
- GCP token logs record only the first 8 hex characters of the SHA-256 digest; pool
  events record only 12-character blob fingerprints.
- `CLAUDE_CODE_CREDS_JSON` and `CODEX_CREDS_JSON` are popped from `os.environ` after
  `bootstrap()` writes mode-0600 credential files inside mode-0700 directories.
- `GCP_CREDENTIALS_BASE64` decodes to `${TMPDIR}/gcp/keys/sa-key.json` at mode `0600`.
- Batch job specs carry only Secret Manager version resource names.

### Known Leakage Risks

- `.env` on a shared filesystem is the operator’s responsibility; no metaproc code
  writes to `.env`.
- `GCP_CREDENTIALS_BASE64` is readable to same-user processes in the shell environment
  (standard Unix posture).
- `${TMPDIR}/gcp/keys/sa-key.json` persists at mode `0600` until OS temp cleanup.
- `auth-check --live` and `auth probe` make real API calls that consume small amounts of
  provider quota.

## Operational Concerns

### Verification

- `uv run metaproc auth-check`: Phase 1 credential audit.
- `uv run metaproc auth-check --live --variant <V>`: end-to-end provider check.
- `uv run metaproc auth-check --claude-secret-ref <projects/.../secrets/.../versions/latest>`:
  end-to-end check of the Secret Manager Claude path.
- `uv run metaproc auth-check --live --variant <V> --run-dir <path>`: pre-flight before
  a long run.
- `uv run metaproc env --only-set`: displays active env vars with secrets masked.
- `uv run metaproc auth status` and `uv run metaproc auth doctor --run-dir <run-dir>`:
  inspect labeled pool state and run consistency.
- `uv run metaproc claude-auth show` / `codex-auth show`: inspect legacy single-secret
  metadata and IAM bindings.

### Monitoring

- GCP token refreshes log at `INFO` with an 8-hex SHA-256 fingerprint.
- Credential initialization (`GCP credentials initialized: <CredsClassName>`) logs once
  per process at `INFO`.
- Pool events (`auth_lease_acquired`, `auth_outcome`, `auth_skipped`) land in
  `events.jsonl` and roll up via `metaproc auth usage <RUN_DIR>`.

### Rotation and Incident Response

- **API keys (Anthropic, OpenAI, DeepSeek, Moonshot, Gemini):** rotate in the vendor
  console and update `.env` or add a new Secret Manager version (`versions/latest`).
- **Claude Code Vehicle A token:** run `metaproc auth setup <label>` to mint, push, and
  probe a replacement token (~yearly).
- **Claude Code or Codex Vehicle B login:** re-login interactively (`claude /login` or
  `codex login`), then run
  `metaproc auth push --adapter <a> --label <label> --vehicle login-credentials --probe`
  (or `claude-auth rotate` / `codex-auth rotate` for single-secret deployments).
- **GCP service-account key:** regenerate key, base64-encode, update
  `GCP_CREDENTIALS_BASE64` in `.env`, and restart the shell.
- **Leaked Claude OAuth token:** revoke in the Anthropic console, then re-run
  `metaproc auth setup <label>`.

### Deployment and Scaling

Credential infrastructure is declarative: `.env` is operator-managed, pool and legacy
secrets are created on first push, and IAM bindings are applied per secret (see
[credential-setup.runbook.md](credential-setup.runbook.md)). All non-pool auth paths are
O(1) per process or batch boundary; pool slot acquisition and teardown run per attempt
off the orchestration event loop via the run-owned executor.

## Credential Pool

Metaproc ships an **opt-in labeled credential pool** alongside the single-secret
`claude-auth` and `codex-auth` paths.
Operators can keep using `METAPROC_GCP_SECRET_CLAUDE_CREDS` unchanged; pool features
activate when labels are pushed and `--auth-account` is passed to `run-process` or
`run-parallel`.

### Command Surface: `metaproc auth`

All 15 subcommands registered in `src/metaproc/commands/auth.py`:

```text
metaproc auth setup     <label> [--adapter <a>] [--backend local|gcp-secret-manager|both] [--probe/--no-probe]
metaproc auth push      --adapter <a> --label <label> [--vehicle oauth-token|login-credentials] [--token-file <path>] [--probe] [--backend <b>]
metaproc auth list      [--adapter <a>] [--status <s>] [--usage] [--backend <b>]
metaproc auth enable    --adapter <a> --label <label> [--backend <b>]
metaproc auth disable   --adapter <a> --label <label> [--backend <b>]
metaproc auth check     --adapter <a> --label <label> [--backend <b>]
metaproc auth probe     --adapter <a> --label <label> [--backend <b>]
metaproc auth rotate    --adapter <a> --label <label> [--backend <b>]
metaproc auth prune     [--adapter <a>] [--status <s>] [--older-than-days N] [--yes] [--backend <b>]
metaproc auth status    [--adapter <a>] [--backend <b>] [--json]
metaproc auth usage     <RUN_DIR> [--adapter <a>] [--backend <b>] [--format text|json|yaml]
metaproc auth doctor    [--run-dir <dir>] [--adapter <a>] [--backend <b>]
metaproc auth quota     [--adapter <a>] [--label <label>] [--include-disabled] [--format text|json]
metaproc auth preflight --estimated-items N [--adapter <a>] [--per-item-tokens T] [--format text|json]
metaproc auth env       <PROCESS_SPEC> [--posture off|warn|refuse] [--format text|json]
```

`<adapter>` is `claude-code-cli` or `codex-cli` (ChatGPT OAuth only; Codex API-key blobs
are rejected and routed through `OPENAI_API_KEY` and cloud secret hydration).
Labels are operator-chosen tags (`laptop`, `alt1`, `alt2`) matching `[a-z0-9-]{1,40}`.

### Storage Backends

- **`--backend gcp-secret-manager`:** one Secret Manager secret per labeled credential,
  `<adapter-short>-auth-<user>-<label>` (for example,
  `claude-code-auth-operator-laptop`). State lives in Secret labels; payload lives in
  versions. An `active_version` label pins reads to a specific version ID so a failed CAS
  on `update_secret` after `add_secret_version` never leaves readers on a
  stale-label/new-blob mismatch.
- **`--backend local`:** single file at `~/.metaproc/credentials.json` (mode `0600`,
  parent `0700`). Its etag is `<ino>:<mtime_ns>:<size>:<sha256>` computed from a single
  open. Writes publish atomically via `strif.atomic_output_file`, with CAS serialized by
  an `xflock` directory lock (NFS-safe).
  Unlike GCP, the local backend stores the full lease-holder string in state for
  debugging.

### Per-Slot Credential Isolation

Pool dispatch materializes each in-flight agent attempt’s credential into a private
slot:

```text
<RUNS_DIR>/<run_id>/.state/auth/<step>/<item>/a<attempt>/
```

Fan-out uses the mapped item key for `<item>`; a scalar agent uses its step key.
`<run_id>` is the path of the current scope relative to `<RUNS_DIR>`, not the logical
task identity that also contains the process name, so nested composite processes bind
slots to their child scope without colliding across sibling scopes.
Both scalar and fan-out paths use `PoolDispatchConfig`, `SlotCoordinator`, the adapter’s
credential scope and scrub rules, and `complete_slot` in `pool_dispatch.py`:

- **Claude Code:** `CLAUDE_CONFIG_DIR=<slot_dir>` and
  `ANTHROPIC_CONFIG_DIR=<slot_dir>/.anthropic` (private profile directory).
  Vehicle A injects `CLAUDE_CODE_OAUTH_TOKEN=<blob>`, `DISABLE_UPDATES=1`, and—on local
  hosts where `METAPROC_WORKER_ID` is unset—`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`
  (omitted on root GCP Batch workers, where the VM provides isolation and env-scrub
  breaks tool execution; see
  [arch-claude-code-harness.md](arch-claude-code-harness.md)). Vehicle B writes
  `<slot_dir>/.credentials.json` at mode `0600`.
- **Codex:** `CODEX_HOME=<slot_dir>/.codex`, with `auth.json` and a minimal
  `config.toml` pinning `cli_auth_credentials_store = "file"` and
  `forced_login_method = "chatgpt"`. The slot removes ambient `CODEX_API_KEY` and
  `CODEX_ACCESS_TOKEN` and refuses acquisition when `OPENAI_API_KEY` is set.

Scalar acquisition and teardown use the run-owned executor because local or GCP-backed
credential storage may block.
A scalar leaf receives run and host admission first, then acquires its credential, and
only then writes durable attempt state, so it never holds a Vehicle B label lock while
queued behind the run semaphore.
The scalar path runs the same quota preflight check as fan-out (with projected size 1)
only under `--auth-preflight-quota-guard refuse`; under the default `warn` posture it
skips the per-step runs-tree scan.
Admission or quota refusal before the first launch creates no durable attempt; if a
retry fails credential acquisition after a prior attempt finalized, task status becomes
`failed` without inventing another attempt.

A pool applies only to steps whose adapter matches the configured `--auth-account`.
Steps using another adapter keep their ambient authentication and emit a CLI warning, a
warning log record, and an `auth_skipped` runpool event naming both adapters.

Higher-precedence OAuth variables (`ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_APIKEY_HELPER`,
cloud-provider flags, profile and federation variables, `CODEX_CREDS_JSON`,
`CODEX_API_KEY`, `CODEX_ACCESS_TOKEN`, and—under Vehicle B—`CLAUDE_CODE_OAUTH_TOKEN`)
are scrubbed before spawn.
`ANTHROPIC_API_KEY` (for Claude Code) and `OPENAI_API_KEY` (for Codex) are deliberately
not scrubbed because they express explicit API-key mode; `compose_slot_env` refuses slot
acquisition via `auth_override_refusal_keys` when either is live for its adapter.

**Concurrency is decoupled from credential count:** many concurrent items can share one
pool label simultaneously.
Label selection is stateless (`priority-order`, `round-robin`—the default for two or
more included labels—or `least-active`), and the scaling constraint is each account’s
provider rate-limit window, observed reactively via `auth_outcome` cooling signals
(`classification: cooling` and `cooling_until_ts`).

### Fallback Policy

`--auth-fallback-policy {none,same-provider,cross-provider,both}` controls the slot
coordinator’s walk when a label’s lease fails on an attempt:

- **`none` (default):** retry is left to the generic classifier; the failing item fails
  with its classified reason.
- **`same-provider`:** selects the next eligible label on the same adapter, ordered by
  `last_quota_ts` ascending (never-hit-quota sorts earliest).
- **`cross-provider`:** walks the source adapter’s `compatible_fallback_adapters` in
  order.
- **`both`:** same-provider first, then cross-provider.

At most one fallback retry occurs across policies (same-provider and cross-provider are
not additive).

### Deferred Recovery Primitives

Metaproc retains an enum, coordinator wait helper, checkpoint format
(`retry_later.yaml`), and `metaproc resume-daemon` command from an earlier recovery
design. `run-process` and `run-parallel` do not expose that policy on the CLI, and no
current scheduler path writes `retry_later.yaml` checkpoints.
Current fan-out code performs an internal cooling-aware reschedule, while scalar
exhaustion fails immediately.

### Resume Daemon

`metaproc resume-daemon --runs-dir <dir> [--poll-interval-s 60] [--once]` polls
`<runs_dir>/*/*/.state/retry_later.yaml`, re-dispatches
`metaproc run-process --from <step_id>` when `now >= cooling_until_ts`, and archives
completed or exhausted checkpoints as `retry_later.resumed.yaml` or
`retry_later.exhausted.yaml` with a `.reason` tombstone.
Because current dispatch paths do not write `retry_later.yaml`, it is not a live
recovery path for new runs.

### Pre-Flight Quota Gate

`--auth-preflight-quota-guard {off,warn,refuse}` runs before fan-out begins, comparing
the sum of eligible labels’ `query_quota_usage` headroom against
`fan_out × mean_cost_per_item × 1.2`:

- **`off`:** skips the check.
- **`warn` (default):** logs a `quota_warn` event on low headroom and proceeds.
- **`refuse`:** stops before launching work when projected demand exceeds 80% of
  remaining pool headroom.

### Startup Failure Circuit Breaker

`StartupFailureCircuit` (`src/metaproc/dispatch/slot_coordinator.py`) trips when N
consecutive workers exit with code 1 in under `short_exit_s` without an interleaved
success, catching rapid rate-limit rejection loops.
It is advisory: `RunPool` owns the resulting lease swap and cooling update.

### Never-Print-Payload Invariant

Credential blobs never leave pool modules via stdout, stderr, logs, or events.
Event schemas (`auth_outcome`, `retry_later`, `quota_warn`) carry labels and
12-character SHA-256 fingerprints only; GCP lease-holder labels carry 16-character
prefixes.

### Stale-Slot Behavior on Claude Code Personal Plan

Under Vehicle B, slot materialization writes `<slot>/.credentials.json` and sets
`CLAUDE_CONFIG_DIR=<slot>`. On macOS, some Claude Code releases have been observed to
write rotated OAuth tokens to the OS Keychain instead of `<slot>/.credentials.json`
([anthropics/claude-code#19456](https://github.com/anthropics/claude-code/issues/19456)),
leaving the pool’s stored refresh token stale so a subsequent dispatch fails with
`oauth_refresh_status=400` (`invalid_grant`).

Two mitigations cover Vehicle B deployments:

- **Pre-flight probe gate (`pre_fan_out_probe`):** runs once before fan-out, probes
  eligible labels against the live API, and marks stale labels `expired` in pool state
  before workers launch.
- **Refresh-race failover:** classifies race-loser failures as `RETRY_AFTER_WAIT` so the
  item re-queues onto an alternate label rather than aborting.

After interactive `claude /login` for a Vehicle B label, always push with `--probe`
(`metaproc auth push --adapter claude-code-cli --label <X> --vehicle login-credentials --probe`)
because structural-only `auth check` cannot detect a server-revoked refresh token.

### Adapter Diagnostic and Native Session Log Preservation

Slot directories hold credentials and are deleted on teardown, while adapters write
non-secret diagnostic files into the slot
(`claude --debug-file <slot>/claude-code-debug.log`) that carry OAuth-refresh
boundaries, per-attempt API errors, and `AxiosError` payloads.

`AuthCapableCliAdapter.diagnostic_filenames()` names the adapter-namespaced diagnostic
files safe to copy (`("claude-code-debug.log",)` for Claude Code, `()` for others).
`SlotCoordinator.preserve_diagnostics(lease, session_log_path)` runs on every teardown
(success and failure) before slot deletion, copying declared files next to the captured
session log as `<step>/.logs/<session-stem>.<filename>`. Everything else in the slot is
treated as credential material and removed.

**Native session logs:** because the slot is also the CLI’s config home
(`CODEX_HOME=<slot>/.codex`, `CLAUDE_CONFIG_DIR=<slot>`), adapters implementing
`NativeSessionLogCapable` declare slot-relative transcript trees via
`native_session_log_sets()`:

| Adapter | Root | Patterns | Preserved as |
| --- | --- | --- | --- |
| `codex-cli` | `.codex/sessions` | `rollout-*.jsonl`, `rollout-*.jsonl.zst` | `.logs/native/<step>[/<item>]/<session-stem>.codex-sessions/` |
| `claude-code-cli` | `projects` | `*.jsonl`, `*.meta.json` | `.logs/native/<step>[/<item>]/<session-stem>.claude-projects/` |

`complete_slot` calls `SlotCoordinator.preserve_native_session_logs` right after
`preserve_diagnostics`. Matching regular files (opened with directory-relative no-follow
descriptors, never following symlinks) are staged in a private mode-0700 sibling
directory and published atomically with one rename.
Any copy failure discards the whole staging tree; preservation is best-effort and never
blocks credential teardown.
Native session records contain full prompts, responses, tool payloads, and file contents
and must be treated as private operational `.logs/` data, never exported or shared by
default.

**Failure-path classifier ordering:** `_classify_and_maybe_retry` runs before
`try_compact_log` on every failure path so the classifier always reads the complete
session log before log compaction swaps files.

### Failover Semantics for Refresh Races and API 401/403

Both refresh-race failures and `api_status in (401, 403)` classify as `RETRY_AFTER_WAIT`
rather than `ABORT`. On retry, the failing label is added to `pool_exclude`, so the next
`acquire_slot` routes to an alternate label—same-label retry is never attempted.
In parallel, `mark_expired(label)` on teardown marks the bad label ineligible for new
acquisitions, allowing a multi-label batch to recover within one dispatch.

### Vehicle A Pool Architecture

Anthropic’s documented credential precedence places `CLAUDE_CODE_OAUTH_TOKEN` above
Anthropic profiles/federation and stored `/login` credentials:

`cloud-provider → ANTHROPIC_AUTH_TOKEN → ANTHROPIC_API_KEY → apiKeyHelper → CLAUDE_CODE_OAUTH_TOKEN → Anthropic profile / federation → stored /login credentials`

Each pool entry carries a `Vehicle` field (`OAUTH_TOKEN` or `LOGIN_CREDENTIALS`) on its
`EntryState`:

- **Vehicle A (`OAUTH_TOKEN`, primary default for `claude-code-cli`):** static bearer
  token (~1 year) minted by `claude setup-token` with no refresh writeback path,
  eliminating snapshot staleness by construction.
  `materialize_credential` creates an empty mode-0700 slot and asserts no
  `.credentials.json` or `settings.json` is present.
  `credential_scope_env` sets `CLAUDE_CONFIG_DIR`, `ANTHROPIC_CONFIG_DIR`,
  `CLAUDE_CODE_OAUTH_TOKEN`, `DISABLE_UPDATES=1`, and—when `METAPROC_WORKER_ID` is
  unset—`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`. `credential_scrub_env` preserves
  `CLAUDE_CODE_OAUTH_TOKEN` while scrubbing every other silently overridable
  higher-precedence variable.
- **Vehicle B (`LOGIN_CREDENTIALS`, ongoing fallback):** writes
  `<slot>/.credentials.json` from stored `/login` state, scrubbed of ambient
  `CLAUDE_CODE_OAUTH_TOKEN`. Default for adapters without a setup-token vehicle (such as
  `codex-cli`).

**Onboarding surface:** `metaproc auth setup <label>` checks
`adapter_impl.setup_token_command()` (returning `["claude", "setup-token"]` for Claude
Code and `None` for adapters without a mint flow), spawns it interactively or reads
piped stdin / `--token-file`, holds the token in memory only, pushes to both `local` and
`gcp-secret-manager` (degrading to `local` when `METAPROC_GCP_PROJECT` is unset), and
probes the live API. `auth status` tags Vehicle A entries `[A]` and Vehicle B `[B]`.

**Quota-group walk on 429:** when a label cools on 429, `_teardown_pool_slot` expands
per-attempt `pool_exclude` to every sibling label sharing the failing label’s
`quota_group` (`organization_uuid` or `account_id`) so retries move to a different
account or org rather than hitting sibling labels on the same limit.
Unknown groups exclude only the failing label.
Operators can opt out with `--no-auth-cross-quota-group`
(`METAPROC_AUTH_CROSS_QUOTA_GROUP=false`) for single-account diagnostics.

**Cloud parity:** `run-process --cloud --auth-*` forwards the complete `AuthPoolFlags`
cohort through `OrchestratorDispatchConfig`, `orchestrator_entrypoint`,
`worker_dispatch`, and `worker_entrypoint` into each worker’s
`run-parallel --backend local --auth-*`.

**Credential option ranking for Claude Code:**

1. **`CLAUDE_CODE_OAUTH_TOKEN` (Vehicle A, primary):** static bearer with no refresh
   writeback.
2. **Stored `/login` credentials in Vehicle B safe mode (fallback):** per-label locking
   serialized via `xflock`.
3. **`apiKeyHelper`:** Anthropic-supported extension hook (whether subscription OAuth
   tokens work through this path remains unverified).
4. **`ANTHROPIC_API_KEY`:** sanctioned high-throughput pay-per-token path.
5. **Bedrock or Vertex MaaS:** sanctioned cloud-billed alternatives.

### Vehicle B Safe Mode and Per-Label Locking

Both Vehicle A and Vehicle B remain supported targets, with Vehicle A as the default
recommendation for `claude-code-cli`. `probe_credential` and `pre_fan_out_probe`
(`src/metaproc/dispatch/pool_dispatch.py`) thread each entry’s `state.vehicle` through
materialization, scoping, and scrubbing.

For Vehicle B leases, `SlotCoordinator.acquire_slot` acquires a per-label `xflock`
directory lock (stored on `SlotLease.label_lock_path`; `None` for Vehicle A) and
releases it on teardown (or immediately if `materialize_credential` raises).
This serializes concurrent Vehicle B attempts on the same label to prevent
refresh-window races:

- Default lock directory: `~/.metaproc/auth-pool/locks` (override via
  `METAPROC_AUTH_POOL_LOCK_DIR` for shared Filestore cross-host coordination).
- Default wait timeout: 300s (override via `METAPROC_AUTH_POOL_LOCK_TIMEOUT_S`).
- Dead same-host lock holders are reclaimed automatically by `xflock`; remote or
  unprovable holders remain fail-closed rather than being evicted by age.

### Typed Dispatch Payload Cohorts

Environment-variable cohorts that travel across dispatch boundaries are wrapped in
frozen dataclasses with `ClassVar` names sourced from `MetaprocEnv` and `from_env()` /
`to_env_vars()` (and `to_cli_flags()` where needed):

| Module | Dataclass | Scope |
| --- | --- | --- |
| `src/metaproc/dispatch/auth_pool_flags.py` | `AuthPoolFlags` | 7-field auth-pool cohort (`auth_account`, `auth_backend`, `auth_fallback_policy`, `auth_policy`, `auth_include_labels`, `auth_exclude_labels`, `auth_cross_quota_group`). |
| `src/metaproc/dispatch/secret_refs.py` | `SecretRef`, `SecretRefSet` | Static refs (`GH_TOKEN`, `CLAUDE_CODE_CREDS_JSON`, `CODEX_CREDS_JSON`), provider-derived refs from `gcp_secret_refs()` (`OPENAI_API_KEY`, `DEEPSEEK_API_KEY`, `MOONSHOT_API_KEY`), and explicit-only Codex targets (`CODEX_API_KEY`, `CODEX_ACCESS_TOKEN`). |
| `src/metaproc/dispatch/repo_sync_payload.py` | `RepoSyncPayload` | 9-field repo and workspace sync cohort (`repo_url`, `run_branch`, `wheel_gcs`, `wheel_sha256`, `workspace_gcs`, `workspace_sha256`, `sparse_paths`, `workspace_packages`, `bundled_repo_dir`). |
| `src/metaproc/dispatch/orchestrator_payload.py` | `OrchestratorDispatchPayload` | 17-field operator-CLI-to-orchestrator cohort (`process_spec`, `variables`, `num_workers`, `machine_type`, `max_concurrency`, `initial_concurrency`, `spot`, `variant`, `adapter_config`, `skip_steps`, `from_step`, `only_step`, `force`, `continue_on_error`, `artifact_namespace`, `step_variants`, `profile_files`); `num_workers` emits both `METAPROC_NUM_WORKERS` and `METAPROC_DEFAULT_NUM_WORKERS`. |
| `src/metaproc/dispatch/worker_payload.py` | `WorkerDispatchPayload` | 13-field orchestrator-to-worker cohort (`worker_id`, `items`, `process_spec`, `step`, `variables`, `max_concurrency`, `initial_concurrency`, `variant`, `max_retries`, `adapter_config_json`, `item_contexts_inline`, `item_contexts_file`, `pi_models_json`). |

### Cancellation-Safe Scalar Lease Handoff

Scalar credential acquisition runs in the run-owned executor because local and GCP
backends can block. Because cancellation cannot interrupt a worker thread already inside
`SlotCoordinator.acquire_slot`, the orchestration task retains its host and run
admission while draining that worker.
If acquisition returns a lease after cancellation, the same executor calls
`complete_slot` before releasing either admission boundary and emits both
`auth_lease_acquired` and `auth_outcome` (with `unknown` classification, since no
adapter process ran).
Cancellation during completion drains `complete_slot` and emits its outcome before
propagating cancellation.

## References

- [Adapter Contract](metaproc-design.md#adapter-contract) in `metaproc-design.md`.
- [arch-cloud-execution.md](arch-cloud-execution.md#310-secret-manager-integration):
  container bootstrap contract (§2.8), Secret Manager integration (§3.10), and Vertex AI
  MaaS integration (§3.12).
- [arch-claude-code-harness.md](arch-claude-code-harness.md): Claude Code subprocess
  scoping, `ENV_SCRUB`, and classifier ordering.
- [credential-setup.runbook.md](credential-setup.runbook.md): operator setup recipes.
- [cloud-dispatch.runbook.md](cloud-dispatch.runbook.md#4-dispatch-a-multi-vm-process):
  multi-VM GCP Batch dispatch procedure.
- `src/metaproc/config/env_vars.py` and `src/metaproc/config/providers.py`: typed
  env-var and provider registries.
- `src/metaproc/cloud/gcp/gcp_credentials.py` and `batch_backend.py`: GCP credential
  resolution, token refresh, and shared Batch assembly.
- `src/metaproc/dispatch/secret_refs.py` and
  `src/metaproc/cloud/gcp/secret_hydration.py`: reference policy and container-side
  hydration.
- `src/metaproc/dispatch/credential_pool.py`, `slot_coordinator.py`, and
  `pool_dispatch.py`: credential pool backends, slot lifecycle, and dispatch
  integration.
- `src/metaproc/adapters/{base,claude_cli,codex_cli,gemini_cli,pi_cli,registry}.py`:
  adapter protocol and implementations.
- `src/metaproc/commands/{auth,auth_check,claude_auth,codex_auth}.py`: operator CLI
  surfaces.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
