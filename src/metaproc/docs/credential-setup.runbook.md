---
runbook:
  title: Credential Setup
  description: How to configure credentials for each metaproc adapter—Claude OAuth pool, Codex ChatGPT-plan, Gemini modes, pi-cli providers, and GCP Secret Manager.
  category: metaproc
---
# Credential Setup

How to configure credentials for each metaproc adapter.

Bootstrap context (tool installs, gcloud, first-time `auth-check`):
[`environment-bootstrap.runbook.md`](https://github.com/jlevy/metaproc/blob/main/docs/runbooks/environment-bootstrap.runbook.md).
Routine command surface (`run-process`, `auth status`, `status`, `pool`, `trace`):
[`metaproc-operator-reference.md`](metaproc-operator-reference.md).

## Quick Verification

```bash
# Check all adapters and credentials
metaproc auth-check

# Also test live API connectivity
metaproc auth-check --live
```

## Adapters

### Claude Code CLI (`claude-code-cli`)

**Vehicle A (`CLAUDE_CODE_OAUTH_TOKEN`) is the primary path metaproc deploys.**
Long-lived static bearer tokens minted by `claude setup-token` flow through the labeled
credential pool. The default for `metaproc auth push --adapter claude-code-cli` is
`--vehicle oauth-token`; no flag is needed for the common case.

Vehicle B (stored `/login` credentials) is preserved as a **fallback escape hatch** for
accounts that fail Vehicle A on the pinned CLI version.
Operators opt into it explicitly with `--vehicle login-credentials`. `ANTHROPIC_API_KEY`
is the pay-per-token sidecar for non-subscription dispatch.

#### Vehicle A: `CLAUDE_CODE_OAUTH_TOKEN` (Primary Path)

Static long-lived OAuth token (~1 year per Anthropic).
The token is the credential: slot bootstrap injects it via environment variable, and no
`.credentials.json` is materialized into the slot.
This eliminates the snapshot-staleness failure mode of Vehicle B fan-out; see
[the authentication architecture](arch-authentication.md) for the design.

**Per-account, once per token rotation (~yearly):**

The fast path is `metaproc auth setup`. On a machine signed into the target Anthropic
account, run:

```bash
metaproc auth setup alt1
```

metaproc spawns `claude setup-token` interactively (operator follows the OAuth flow in
their terminal or browser), captures the minted token, pushes it to **both** backends
(local and GCP Secret Manager when `METAPROC_GCP_PROJECT` is set), and runs a real-API
probe. `--backend both` degrades gracefully to local-only when no GCP project is
configured.
The label is operator-chosen (`[a-z0-9-]{1,40}`); pick names that distinguish
accounts clearly (`laptop`, `alt1`, `alt2`).

Other input modes against the same command:

```bash
claude setup-token | metaproc auth setup alt1     # piped
metaproc auth setup alt1 --token-file <path>      # file (rare)
```

Single-backend variants:

```bash
metaproc auth setup alt1 --backend local
metaproc auth setup alt1 --backend gcp-secret-manager
metaproc auth setup alt1 --no-probe               # skip live API probe
```

Verify what the pool sees:

```bash
metaproc auth status --backend local           # text dashboard
metaproc auth status --backend local --json    # machine-readable
```

Vehicle A labels are tagged `[A]` in the text view.

**Token-handling discipline:** the token is held in-memory only and never written to
disk by `auth setup`. Inner `auth push` calls bridge it via the
`CLAUDE_CODE_OAUTH_TOKEN` env var scoped to the duration of each push; any pre-existing
operator value is restored on exit.
`--token-file` (when used) is read once and not retained.

**Low-level fallback:** `auth push --vehicle oauth-token` is the underlying operation
and remains available for scripted onboarding without an interactive terminal,
recovering a backend after partial failure, or push-only without a probe:

```bash
metaproc auth push --adapter claude-code-cli --label alt1 \
  --vehicle oauth-token --token-file /tmp/token-alt1.txt --probe \
  --backend gcp-secret-manager
```

**Per dispatch (no per-dispatch ritual; pool labels stay valid for ~1y):**

```bash
metaproc run-process <spec> \
  --auth-account claude-code-cli \
  --auth-include-labels alt1 --auth-include-labels alt2 \
  --auth-fallback-policy same-provider
```

Cloud dispatch defaults this pool to the GCP Secret Manager backend and therefore
requires `METAPROC_GCP_SERVICE_ACCOUNT`. Every agent launch acquires its own isolated
pool slot; no label is exported as an ambient credential for the run.

Cloud dispatch is identical with `--cloud --backend gcp-worker`; the orchestrator and
worker entrypoints both consume the pool transparently.

**Optional quota-group annotation on push:** annotate quota-group identity so the
classifier’s 429 walk routes to a different account on rate-limit:

```bash
metaproc auth push --adapter claude-code-cli --label alt1 \
  --vehicle oauth-token --token-file /tmp/token-alt1.txt --probe \
  --account-id <16-hex-hash-of-account-identity> \
  --organization-uuid <organizationUuid-from-account>
```

When set, a 429 on `alt1` skips every label sharing `alt1`’s `organization_uuid` (or
`account_id`) and routes to a different account.

#### Vehicle B: Stored `/login` Credentials (Escape Hatch)

Refresh-rotating OAuth session snapshot from `claude /login`. **Preserved as a
fallback** for accounts where Vehicle A fails on the pinned CLI version.
It is not recommended for new deployments because the snapshot’s refresh token can be
invalidated by external rotation events the pool cannot observe (Keychain rotation,
parallel `claude` processes, MFA re-prompts, or server-side revocation).
See
[Vehicle B Safe Mode](arch-authentication.md#vehicle-b-safe-mode-and-per-label-locking)
for how per-label locking mitigates concurrent-refresh races.

```bash
# Local backend
metaproc auth push --adapter claude-code-cli --label laptop \
  --vehicle login-credentials --probe

# GCP Secret Manager backend
metaproc auth push --adapter claude-code-cli --label laptop \
  --vehicle login-credentials --backend gcp-secret-manager --probe
```

`auth push --vehicle login-credentials` reads from macOS Keychain (where `claude /login`
stored the credential).

`metaproc claude-auth` is the single-secret pre-pool path (pushes to
`claude-code-creds-<user>` via `METAPROC_GCP_SECRET_CLAUDE_CREDS`); use
`metaproc auth push` for new deployments.

#### Vehicle C: `ANTHROPIC_API_KEY` (Pay-Per-Token)

For non-subscription dispatch where per-token billing is acceptable:

| Variable | Required | Notes |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | Yes | Get from https://console.anthropic.com/settings/keys |

```bash
export ANTHROPIC_API_KEY=sk-ant-...
```

**`ANTHROPIC_API_KEY` MUST be unset on subscription-backed workers.** Claude Code’s
precedence chain silently prefers `ANTHROPIC_API_KEY` over both Vehicle A and Vehicle B
if all are present, so a stray inherited value bypasses the pool and bills per-token.

#### Which Vehicle to Use

| Scenario | Use |
| --- | --- |
| Default, multi-account, cloud, or single-account | **Vehicle A** (no flag needed; it is the default) |
| An account that fails Vehicle A push (rare) | Vehicle B via `--vehicle login-credentials` |
| Backwards compatibility with pre-pool deploys | Vehicle B via legacy `claude-auth` push |
| Pay-per-token (subscription not in use) | `ANTHROPIC_API_KEY` |

Architecture: [arch-authentication.md](arch-authentication.md).
Multi-VM cloud dispatch procedure:
[cloud-dispatch.runbook.md](cloud-dispatch.runbook.md#4-dispatch-a-multi-vm-process).

### Pi CLI (`pi-cli`)

Pi supports multiple providers registered in `src/metaproc/config/providers.py`, each
with its own credential path.

**Direct-API providers:**

| Provider | Local API key variable | GCP Batch Secret Manager ref | Notes |
| --- | --- | --- | --- |
| `anthropic` (default) | `ANTHROPIC_API_KEY` | *(not wired via Batch SM)* | Same key as Claude Code CLI API mode |
| `openai` | `OPENAI_API_KEY` | `METAPROC_GCP_SECRET_OPENAI_API_KEY` | GPT-5.5, GPT-5.6, and GPT-6 families |
| `deepseek` | `DEEPSEEK_API_KEY` | `METAPROC_GCP_SECRET_DEEPSEEK_API_KEY` | DeepSeek V4 direct API |
| `moonshot` | `MOONSHOT_API_KEY` | `METAPROC_GCP_SECRET_MOONSHOT_API_KEY` | Kimi direct API (`kimi-k3*`) |
| `google` | `GEMINI_API_KEY` | *(not wired via Batch SM)* | Direct Google AI Studio API |

Pi also accepts its built-in `azure` and `amazon-bedrock` provider names, though
Metaproc does not actively wire credentials or Batch injection for them.

**Google Vertex AI provider (`google-vertex`):**

Uses Pi’s native `google-vertex` API (`@google/genai` SDK) with Application Default
Credentials (ADC) so Gemini models (including `gemini-helium`, `gemini-4-*`, and
`gemini-3.*`) preserve thought-signature round trips.

| Variable | Required | Notes |
| --- | --- | --- |
| `GOOGLE_CLOUD_PROJECT` | Yes | GCP project ID for Vertex AI routing |
| `GOOGLE_CLOUD_LOCATION` | Yes | Set to `global` (forwarded automatically on Batch VMs) |

Credentials come from the GCP ADC chain below.

**Vertex AI MaaS provider (`vertex-maas`):**

Requires the `metaproc[gcp]` extra (included automatically in the dev dependency group
via `uv sync`). Uses `google.auth.default()` with auto-refreshing credentials so tokens
never expire mid-run.

The `vertex-maas` provider and its MaaS models come from Pi’s `models.json`. For cloud
jobs, Metaproc combines the packaged `pi-models.default.json` with
`~/.pi/agent/models.json`, letting operator settings override individual providers and
models. Dispatch rewrites the project path and Vertex credential helper for the
container. Use `$NAME` for a credential supplied through a Secret Manager binding.
Dispatch refuses literal API keys and custom headers before submitting the Batch job.
See
[Pi CLI credentials in GCP Batch](arch-authentication.md#uc-6-gcp-batch-worker-with-pi-cli-and-vertex-maas).

GCP ADC resolution (in priority order, used by both `google-vertex` and `vertex-maas`):

| Method | Variable | Notes |
| --- | --- | --- |
| SA key file path | `GOOGLE_APPLICATION_CREDENTIALS` | Standard GCP env var. Points to a JSON key file. |
| Base64-encoded SA key | `GCP_CREDENTIALS_BASE64` | Portable alternative for CI and `.env` files. Auto-decoded to a temp file. |
| Cloud environment | *(none)* | Auto-detected on GCE, GKE, Cloud Run. |
| User credentials | *(none)* | Via `gcloud auth application-default login`. |

```bash
# Option A: point to a key file
export GOOGLE_APPLICATION_CREDENTIALS=/path/to/sa-key.json

# Option B: base64-encode the key (good for .env files and CI secrets)
#   macOS: base64 -i sa-key.json
#   Linux: base64 -w0 sa-key.json
GCP_CREDENTIALS_BASE64=<base64-encoded-key>

# Verify
metaproc auth-check
```

### Codex CLI (`codex-cli`)

Two authentication modes, depending on where you are running:

**Laptop, dev shell, or CI: API key (pay-per-token, Vehicle A):**

| Variable | Required | Notes |
| --- | --- | --- |
| `OPENAI_API_KEY` | Yes | Get from https://platform.openai.com/api-keys. Used by both pi-cli (`openai` provider) and the codex-cli adapter. This is API-platform billing, not ChatGPT Pro Codex allowance. |

```bash
export OPENAI_API_KEY=sk-...
```

**Laptop: ChatGPT-plan subscription (OAuth, Vehicle B):**

Use this path when you want Codex usage to attach to the signed-in ChatGPT account and
its Codex allowance.

```bash
codex login                           # opens browser, writes ~/.codex/auth.json
# Required once to enable headless push to Secret Manager:
#   ~/.codex/config.toml should contain  cli_auth_credentials_store = "file"
```

**GCP Batch workers: ChatGPT-plan subscription (via Secret Manager, Vehicle B):**

| Variable | Required | Notes |
| --- | --- | --- |
| `METAPROC_GCP_SECRET_CODEX_CREDS` | Yes | Secret Manager resource name carrying the `~/.codex/auth.json` blob. Workers materialize the file at 0600 under a 0700 parent. |
| `OPENAI_API_KEY` | Leave unset | `codex exec` never reads it. The adapter passes it to Codex as `CODEX_API_KEY` only when no stored Codex login can exist (no `auth.json`, a `file` credential store, no `CODEX_ACCESS_TOKEN`), so a materialized `auth.json` keeps the subscription. Leaving it unset means a worker whose `auth.json` is missing fails instead of billing per token. Never set `CODEX_API_KEY` here: Codex prefers it over the stored login. |

```bash
metaproc codex-auth push              # push ~/.codex/auth.json to Secret Manager
metaproc codex-auth show              # inspect metadata and IAM (never the payload)
metaproc codex-auth rotate            # push new version, destroy prior enabled versions
```

Then point workers at the secret:

```bash
export METAPROC_GCP_SECRET_CODEX_CREDS=projects/exampletool/secrets/codex-creds-$USER/versions/latest
```

The adapter’s `bootstrap(home)` hook reads `CODEX_CREDS_JSON`, validates that
`auth_mode == "chatgpt"` (read at the top level, where Codex writes it, or from the
legacy nested `tokens.auth_mode`; rejecting `apikey` blobs, which should arrive as
`OPENAI_API_KEY` directly), writes `{home}/.codex/auth.json` (mode 0600, parent 0700),
and pops the env var so it does not leak to child processes.
See [arch-authentication.md](arch-authentication.md) for the design context.

### Gemini CLI (`gemini-cli`)

Three auth modes; pick one.
gemini-cli chooses the mode from the launch environment in this order:
`GOOGLE_GENAI_USE_GCA=true`, then `GOOGLE_GENAI_USE_VERTEXAI=true` (Modes 2 and 3), then
`GOOGLE_GEMINI_BASE_URL`, then `GEMINI_API_KEY` (Mode 1). Each switch takes effect only
when it is exactly `true`. `metaproc auth-check` reports the mode the CLI will select;
detection logic lives in `src/metaproc/adapters/gemini_cli.py`. Two variables outrank
the modes below and are easy to leave set by accident:

| Variable | Effect |
| --- | --- |
| `GOOGLE_GENAI_USE_GCA` | `true` selects Login with Google ahead of every mode below. The default private Gemini home holds no login, so the adapter refuses the launch unless `GOOGLE_CLOUD_ACCESS_TOKEN` or `GOOGLE_APPLICATION_CREDENTIALS` supplies one, a home template carries `oauth_creds.json`, or the settings name an auth type. `GEMINI_FORCE_ENCRYPTED_FILE_STORAGE=true` alone does not count: the CLI reads that login from the OS keychain only where the host has a usable one, and otherwise from inside the Gemini home. Where the keychain holds it, set `security.auth.selectedType: oauth-personal` in the step’s `native_settings`. The check reads the launch environment before a step’s `env` is applied, so a step `env` that sets `GOOGLE_GENAI_USE_GCA=true` is not checked and one that clears it does not lift the refusal. |
| `GOOGLE_GEMINI_BASE_URL` | Selects gateway auth ahead of Mode 1: requests go to that URL, with `GEMINI_API_KEY` if it is set. |

**Mode 1: Direct Gemini API (personal key).** One env var, no GCP needed.

| Variable | Required | Notes |
| --- | --- | --- |
| `GEMINI_API_KEY` | Yes | Get from https://aistudio.google.com/app/apikey |

```bash
export GEMINI_API_KEY=AIza...
```

**Mode 2: Vertex AI Express (API-key-scoped Vertex).** Useful when you need Vertex
routing without setting up ADC.

| Variable | Required | Notes |
| --- | --- | --- |
| `GOOGLE_GENAI_USE_VERTEXAI` | Yes | Set to `true` to flip the adapter into Vertex AI mode |
| `GOOGLE_API_KEY` | Yes | Get from https://aistudio.google.com/app/apikey |

```bash
export GOOGLE_GENAI_USE_VERTEXAI=true
export GOOGLE_API_KEY=AIza...
```

**Mode 3: Vertex AI and ADC (service-account or gcloud ADC).** Recommended for this
repository: reuses the GCP credentials operators already have for Batch dispatch and for
the `pi-cli` Vertex providers, with no Gemini-specific key needed.

| Variable | Required | Notes |
| --- | --- | --- |
| `GOOGLE_GENAI_USE_VERTEXAI` | Yes | Set to `true` to flip the adapter into Vertex AI mode |
| `GOOGLE_CLOUD_PROJECT` | Yes | Set to `$METAPROC_GCP_PROJECT` (already in `.env`) |

ADC itself comes from one of (in order): `GOOGLE_APPLICATION_CREDENTIALS` pointing at a
service-account key file, `GCP_CREDENTIALS_BASE64` (decoded at metaproc startup by
`src/metaproc/cloud/gcp/gcp_credentials.py`), or
`gcloud auth application-default login`.

```bash
export GOOGLE_GENAI_USE_VERTEXAI=true
export GOOGLE_CLOUD_PROJECT="$METAPROC_GCP_PROJECT"
# Then: `gcloud auth application-default login` or set GCP_CREDENTIALS_BASE64.
```

The `smoke-adapter-gemini` process uses Mode 3 so the smoke is green on any operator
laptop already set up for Batch dispatch; see [arch-testing.md](arch-testing.md) and
[process/self-test/smoke-adapter-gemini.process.md](https://github.com/jlevy/metaproc/blob/main/process/self-test/smoke-adapter-gemini.process.md).

#### Isolated Native Settings

Every Gemini launch gets a private Gemini home (`native_settings_scope: user`, the
default). The adapter writes its resolved native settings to that home’s
`.gemini/settings.json` and sets `GEMINI_CLI_HOME` for the child, while retaining
`HOME`, the working directory, provider environment, and any inherited
`GEMINI_CLI_SYSTEM_SETTINGS_PATH`. Concurrent steps that share a working directory can
therefore run with different settings, and no launch reads or writes the settings,
login, hooks, instructions, project registry, or session history in the operator’s
`~/.gemini`.

Three operator-home files can still reach a launch, because gemini-cli does not find
them through `GEMINI_CLI_HOME`:

- **`.env` files:** The CLI loads the nearest `.gemini/.env` or `.env` it finds walking
  up from the working directory, so a working directory under the operator’s home can
  pick up `~/.gemini/.env` or `~/.env`. Keep provider keys in the shell environment or
  the project’s `.env`; a key kept in `~/.gemini/.env` works only for steps whose
  working directory lies under the home.
- **The sandbox policy file:** With `sandbox` configured, the CLI resolves
  `~/.gemini/policies/sandbox.toml` against the real home.
- **The home’s own settings, as a workspace:** A working directory equal to the
  operator’s home makes `~/.gemini/settings.json` that launch’s workspace settings,
  which the check below then applies to.

The adapter never writes Gemini’s system settings file.
Since gemini-cli 0.60.0 the CLI reads that file only when it and every directory above
it are owned by root and writable by neither group nor others, and otherwise skips it
with a `Security Warning` line in the transcript, so a file Metaproc wrote would be lost
without an error. `native_settings_scope: system` is rejected.

Without a template, the home holds only the native settings.
Gemini then takes its authentication from the launch environment, one of the modes
above, because the settings name no auth type.
A login or auth type stored in the operator’s `~/.gemini` is not visible.

When the workflow needs more, name a template:

```yaml
config:
  native_settings_scope: user
  native_settings_home_template: /path/to/prepared-home
```

The template contains `.gemini/settings.json` as a JSON object, plus the operator
instructions, authentication configuration, policies, hooks and their dependencies,
skills, and other assets the workflow requires.
It must contain only regular files and directories; symlinks and special files are
rejected. Do not include historical session state or caches.
The template is a prepared directory, never a real home: every file in it, credentials
included, is copied into each launch’s home and kept until the process exits.
The adapter does not copy the ambient operator home or choose an authentication
fallback. Each launch gets a separate private copy, and resolved `native_settings` are
deep-merged over the template settings, preserving unrelated template keys.

Gemini ranks a trusted working directory’s `.gemini/settings.json`, and an
administrator’s system settings, above the home, and every Metaproc launch trusts its
working directory: the step’s `working_directory`, or Metaproc’s own when unset.
A working directory file that sets one of the native settings Metaproc asserts to a
different value would undo the step’s tool list, subagent overrides, or session
retention, so the adapter refuses that launch and names the file and the keys, as
`workspace` scope refuses a conflicting file.
Equal values and keys Metaproc does not set pass.
Gemini takes everything else in that directory’s `.gemini/`, and the `.env` files it
finds from there, as trusted too, so a Gemini step’s working directory must be
operator-authored: never writable by agent steps and never a third-party checkout.
This option does not bypass administrator policy.

Private directories are owner-only; copied files are owner-readable and writable, with
the owner’s executable bit preserved for scripts.
Homes live in the adapter’s temporary directory, `$TMPDIR/metaproc-gemini-*`, one per
launch, until the Metaproc process exits.
Each collects that launch’s Gemini state: the full session transcript, including the
contents of every file the agent read, tool outputs, shell history and logs, and, when a
template carries `oauth_creds.json`, the tokens the CLI refreshes into its copy.
Use a private `TMPDIR` on a volume with room for every launch the process makes, and
retain required session evidence before the process exits.
A normal exit removes the homes; a process killed by a signal or the out-of-memory
killer leaves its `metaproc-gemini-*` directory behind, to be removed by hand.
A template requires POSIX no-follow directory descriptors and is rejected on platforms
without them.

For composite processes, put these scalar settings in an execution profile supplied to
the run. Profile selection and profile files propagate to child scopes; a root
`--adapter-config` override does not.
Verify explicit child profile pins and per-step overrides in the resolved plans.
Keep each step’s own `native_settings` tool definitions.

## GCP Cloud Infrastructure

Illustrative GCP resource configuration for metaproc cloud execution:

| Resource | Example value |
| --- | --- |
| GCP project | `exampletool` |
| Container image | `us-central1-docker.pkg.dev/exampletool/metaproc/agent:latest` |
| Filestore | `<filestore-ip>:/metaproc_runs` (1 TB) |
| Service account | `<worker-sa>@exampletool` |

Auth chain: `.env` contains `GCP_CREDENTIALS_BASE64` (see Vertex AI MaaS above).
metaproc’s CLI loads `.env` at startup (`cli.py:_load_dotenv`), which feeds into
`gcp_credentials.py` to decode to a temp file and set `GOOGLE_APPLICATION_CREDENTIALS`.
No manual auth setup is needed for metaproc commands.
`gcloud` CLI uses a separate auth chain (personal login or
`gcloud auth activate-service-account`).

Environment variables for cloud runs:

| Variable | Purpose |
| --- | --- |
| `METAPROC_GCP_PROJECT` | GCP project ID |
| `METAPROC_GCP_CONTAINER_IMAGE` | Container image for worker VMs |
| `METAPROC_GCP_FILESTORE_SERVER` | Filestore NFS server IP |
| `METAPROC_GCP_FILESTORE_MOUNT_PATH` | Filestore mount path (default: `/mnt/filestore`) |
| `METAPROC_GCP_SERVICE_ACCOUNT` | Service account email for Batch jobs. **Required** for any run that binds Secret Manager secrets or uses a Secret Manager auth pool; without it, dispatch refuses the job. |
| `METAPROC_GCP_SECRET_GH_TOKEN` | Secret Manager resource name for `GH_TOKEN` (required when `GH_TOKEN` is set; plaintext fallback is refused) |
| `METAPROC_GCP_SECRET_CLAUDE_CREDS` | Secret Manager resource name for the Claude Code CLI Personal-Plan credential |
| `METAPROC_GCP_SECRET_CODEX_CREDS` | Secret Manager resource name for the Codex CLI ChatGPT-OAuth credential |
| `METAPROC_GCP_SECRET_OPENAI_API_KEY` | Secret Manager resource name for `OPENAI_API_KEY` (`codex-cli` Vehicle A and `pi-cli` `openai` provider) |
| `METAPROC_GCP_SECRET_DEEPSEEK_API_KEY` | Secret Manager resource name for `DEEPSEEK_API_KEY` (`pi-cli` `deepseek` provider) |
| `METAPROC_GCP_SECRET_MOONSHOT_API_KEY` | Secret Manager resource name for `MOONSHOT_API_KEY` (`pi-cli` `moonshot` provider) |

`METAPROC_GCP_FILESTORE_MOUNT_PATH` controls where Batch VMs mount the share.
For local runs, authored specs see `RUNS_DIR` instead.
A workstation-mounted Filestore is not a supported cloud-orchestration path.

### ADC (Application Default Credentials)

On Batch worker and orchestrator VMs, auth uses ADC: the VM’s attached service account
provides credentials via the GCE metadata server.
**Do not set `GCP_CREDENTIALS_BASE64` on cloud VMs.** The credential bootstrap detects
the Batch environment via `BATCH_TASK_INDEX`. It also recognizes a configured Filestore
path only when that path is an actual mount, covering persistent GCP hosts without
letting configuration alone override local credential precedence.
In either case, it skips base64 decoding and uses ADC.

For local and CI runs, ADC resolution order:

1. `GOOGLE_APPLICATION_CREDENTIALS` (SA key file path)
2. `GCP_CREDENTIALS_BASE64` (base64-encoded SA key, decoded at startup)
3. `gcloud auth application-default login` (interactive)

### `GH_TOKEN` via Secret Manager

For private repo access on Batch VMs, `GH_TOKEN` is injected only via Secret Manager:

```bash
# Set once in shell profile or .env
export METAPROC_GCP_SECRET_GH_TOKEN=projects/exampletool/secrets/gh-token/versions/latest
```

Dispatch places only the Secret Manager version resource in the Batch job spec.
The worker or orchestrator fetches the value through the Secret Manager API under its
attached service account before bootstrap.
Do not switch this to Batch `secret_variables`: Batch agent logs can expose the expanded
container environment.
Submitting a Batch job with `GH_TOKEN` set but `METAPROC_GCP_SECRET_GH_TOKEN` unset is
refused up front to prevent plaintext leakage.

The Batch service account needs `roles/secretmanager.secretAccessor` on the `gh-token`
secret (and the Cloud Build builder SA needs it too if you build the cloud image in the
same project):

```bash
PROJECT=exampletool
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
BATCH_SA=<worker-sa>@${PROJECT}.iam.gserviceaccount.com
CLOUDBUILD_SA=${PROJECT_NUMBER}@cloudbuild.gserviceaccount.com

for SA in "$BATCH_SA" "$CLOUDBUILD_SA"; do
  gcloud secrets add-iam-policy-binding gh-token \
    --project "$PROJECT" \
    --member "serviceAccount:${SA}" \
    --role roles/secretmanager.secretAccessor
done

# Verify
gcloud secrets get-iam-policy gh-token --project "$PROJECT"
```

Run once per project (or rerun after rotating service accounts).
If `gcloud secrets add-iam-policy-binding` fails with `PERMISSION_DENIED`, the caller
needs `roles/secretmanager.admin` on the secret or project.

See [cloud dispatch](cloud-dispatch.runbook.md) for the framework-level Batch procedure.
Downstream repositories own their datasets, live process specs, and infrastructure
preflight.

## Run Readiness Check

Before a long run, verify the full stack:

```bash
# Check credentials, live API connectivity, and run directory
metaproc auth-check \
  --live --variant <VARIANT> \
  --run-dir <PATH_TO_RUN_DIR>
```

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
