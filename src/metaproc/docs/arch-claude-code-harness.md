---
title: "Architecture: Claude Code Harness"
description: How metaproc drives `claude` as a non-interactive subprocess, the env, settings, and permission interactions that govern it, and the design choices that prevent silent credential or permission failures.
author: metaproc team
status: Approved
---
# Architecture: Claude Code Harness

**Date:** 2026-04-30 (last updated 2026-12-30) **Status:** Approved

## Overview

metaproc dispatches agent work by spawning the Claude Code CLI (`claude`) as a
non-interactive subprocess for each unit of work.
The slot adapter (`src/metaproc/adapters/claude_cli.py`) materializes per-attempt
credentials, scopes the inner process’s environment so the wrong account cannot be used,
and assembles a command line that lets the agent write files, run shell tools, and
search the web without interactive prompts.

The CLI’s behavior here is not obvious: several of its defaults assume an interactive
operator at the keyboard, and several of its hardening features deliberately override
flags we would otherwise pass.
Edits to the slot adapter, the dispatch wrapper, or the credential pool need this
context.

## Goals and Non-Goals

### Goals

- Pin every credential to a per-attempt slot so cross-account leakage is structurally
  impossible.
- Make the inner `claude` process able to use Bash, Write, Edit, and Read tools without
  interactive prompts, in a way that survives the CLI’s own subprocess hardening
  features.
- Disable mid-run auto-updates and default session persistence so runs do not mix
  unverified versions or leak state between attempts.
- Surface failures loudly: a slot that cannot acquire its credential, or whose
  permission environment is broken, must terminate the attempt rather than silently
  falling back to ambient operator state.

### Non-Goals

- Replacing the `claude` CLI with the Anthropic SDK directly.
  The CLI is the authoritative tool-use runtime; bypassing it would force reimplementing
  its prompt format, tool set, and lifecycle.
- Supporting unattended pooled dispatches where the operator has not pre-pushed a
  credential to the pool.
  The pool is the single source of truth.
- Defending against a malicious operator.
  Hardening targets accidental misuse (environment leakage, prompt injection in fetched
  web content) and CLI bugs, not insider threats.

## Background: What the CLI Reads at Startup

The `claude` CLI’s behavior at startup is shaped by **four input surfaces** that
interact in subtle ways.
The harness coordinates all four for a non-interactive run to succeed.

### Surface 1: Credentials

The CLI looks up authentication in a precedence chain documented at
[code.claude.com/docs/en/iam.md](https://code.claude.com/docs/en/iam.md):

1. Cloud-provider mode (Vertex AI, Bedrock, Foundry).
2. `ANTHROPIC_AUTH_TOKEN` (custom OAuth bearer).
3. `ANTHROPIC_API_KEY` (Anthropic API key).
4. `apiKeyHelper` (settings-declared command that prints a key).
5. `CLAUDE_CODE_OAUTH_TOKEN` (static OAuth bearer for setup-tokens).
6. Anthropic profile and Workload Identity Federation credentials (`ANTHROPIC_PROFILE`,
   `ANTHROPIC_FEDERATION_RULE_ID`, and active profile files in `ANTHROPIC_CONFIG_DIR`).
7. Stored login credentials at `<CLAUDE_CONFIG_DIR>/.credentials.json`.

Higher entries win unconditionally.
The harness ensures that exactly one entry resolves to the *intended* account.

### Surface 2: `CLAUDE_CONFIG_DIR` and `ANTHROPIC_CONFIG_DIR`

When `CLAUDE_CONFIG_DIR` is set, references to `~/.claude/` in the user-global scope are
redirected under that directory.
Per
[code.claude.com/docs/en/claude-directory.md](https://code.claude.com/docs/en/claude-directory.md),
this scopes credentials, user-global `settings.json`, user-global `CLAUDE.md`, MCP
config, and auto-memory.
**It does not scope project-level `.claude/` directories**; those are always read
relative to cwd unless restricted by `--setting-sources`. The harness sets
`CLAUDE_CONFIG_DIR=<slot_dir>` and `ANTHROPIC_CONFIG_DIR=<slot_dir>/.anthropic` so both
the CLI’s credential lookup and Anthropic profile lookup are isolated to a per-attempt
directory.

Upstream CLI bugs in this area against
[anthropics/claude-code](https://github.com/anthropics/claude-code) include #47056
(still loads `~/.claude/CLAUDE.md` when scoped), #42217 (MCP config not loaded when
scoped), #30538 (VS Code extension ignores it), and #47661 (no isolation on Linux/WSL).
The harness compensates by materializing credentials directly into the slot directory
rather than depending on CLI lookup behavior, passing `--setting-sources user`, and
refusing to run when stray files in the slot would cross the credential precedence
chain.

### Surface 3: Settings Hierarchy

Per [code.claude.com/docs/en/settings.md](https://code.claude.com/docs/en/settings.md),
settings merge from managed (highest) to CLI args, project
`.claude/settings.local.json`, project `.claude/settings.json`, and user-global
`<CLAUDE_CONFIG_DIR>/settings.json` (lowest).
Array fields like `permissions.allow` and `permissions.deny` *merge* across scopes;
scalar fields are overridden by the highest-priority writer.

Because `CLAUDE_CONFIG_DIR` redirects only the user-global layer, the harness passes
`--setting-sources user` when `permission_mode` is `bypassPermissions` so project-level
`.claude/` settings do not interfere with slot isolation.

### Surface 4: Permission System and ENV_SCRUB Hardening

The CLI has a permission system documented at
[code.claude.com/docs/en/permissions.md](https://code.claude.com/docs/en/permissions.md):

- **`permissions.allow` and `permissions.deny`:** rule patterns (`Bash(git *)`, `Write`,
  `Edit(*)`) that gate tool calls.
  Deny wins on first match.
- **`--permission-mode <mode>`:** one of `default`, `acceptEdits`, `auto`,
  `bypassPermissions`, `dontAsk`, `plan`. `bypassPermissions` skips the permission layer
  except for protected paths.
  Per
  [code.claude.com/docs/en/permission-modes.md](https://code.claude.com/docs/en/permission-modes.md),
  `--dangerously-skip-permissions` is equivalent to
  `--permission-mode bypassPermissions`.
- **`--allowedTools <tools…>`:** space- or comma-separated allow patterns layered on top
  of settings. Bare `Bash` is equivalent to `Bash(*)`; `Bash(git *)` matches commands
  starting with `git ` (the space enforces a word boundary).
- **`--tools <tools…>`:** orthogonal; controls which built-in tools are *available* to
  the model, not which run without prompts.
- **`--add-dir <dir>`:** extends the agent’s filesystem read/write scope to another
  directory. Independent of `--allowedTools`, and required when the agent must touch
  files outside its slot or working directory.

#### ENV_SCRUB: The Hardening That Overrides `bypassPermissions`

`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` is documented at
[code.claude.com/docs/en/env-vars.md](https://code.claude.com/docs/en/env-vars.md) as:
strip Anthropic and cloud-provider credentials from child processes (Bash tool, hooks,
MCP stdio servers); on Linux, also place Bash subprocesses in an isolated PID namespace.
The parent retains credentials for the API call, reducing credential exfiltration risk
via prompt injection.

The GitHub Action `claude-code-action` auto-injects this when `allowed_non_write_users`
is configured; an outer interactive Claude session does not.
Our harness sets `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` conditionally for Vehicle A in
`ClaudeCodeCliAdapter.credential_scope_env`:

- **Local hosts (when `METAPROC_WORKER_ID` is unset):** set alongside
  `CLAUDE_CODE_OAUTH_TOKEN` so the static-bearer credential cannot leak into Bash
  subprocesses, hooks, or MCP children sharing the host.
- **GCP Batch workers (when `METAPROC_WORKER_ID` is set):** omitted.
  Claude Code 2.1.x’s env-scrub requires a non-root subprocess and, inside root Batch
  containers, forces `permission_mode=default` while restricting tools to
  harness-internal ones (causing every Bash/Read/Write/Edit call to fail as disallowed).
  The single-purpose Batch VM already provides VM-level isolation.

When `ENV_SCRUB=1` is set on local hosts, the inner CLI **forces `permission_mode` back
to `default`** and ignores both `--dangerously-skip-permissions` and
`--permission-mode bypassPermissions`, emitting:

> ⚠ Permission mode forced to default — CLAUDE_CODE_SUBPROCESS_ENV_SCRUB is set
> (allowed_non_write_users hardening).
> Declare allowedTools explicitly, or set CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=0 to opt out.

Tracked upstream at
[anthropics/claude-code#51258](https://github.com/anthropics/claude-code/issues/51258)
and [#46260](https://github.com/anthropics/claude-code/issues/46260), introduced around
v2.1.98–100.

The CLI’s warning names two workarounds:

1. **Declare `--allowedTools` explicitly:** works *with* the hardening (credentials stay
   scrubbed; permission gating is bypassed via explicit allow rules).
2. **Set `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=0`:** disables credential hardening; only
   acceptable when another isolation boundary exists.

For local Vehicle A runs under metaproc, option 1 is the right choice: credential
scrubbing remains active while explicit `--allowedTools` unblocks non-interactive tool
calls.

## Design: What the Harness Does

### Slot Lifecycle

For each unit of work, the pool coordinator acquires a slot directory under
`<RUNS_DIR>/<run_id>/.state/auth/<step>/<item>/a<attempt>/` (`SlotCoordinator`). The
slot serves as the inner CLI’s `CLAUDE_CONFIG_DIR`, and three adapter methods cooperate
to prepare it:

1. **`materialize_credential(slot_dir, blob, vehicle=…)`:** prepares the slot directory.
   For Vehicle A (`OAUTH_TOKEN`), no `.credentials.json` is written—the static-bearer
   token is injected via environment variables in step 2—and the method asserts that no
   `.credentials.json` or `settings.json` exists in the slot, defending against a stray
   `apiKeyHelper` override that would silently outrank `CLAUDE_CODE_OAUTH_TOKEN`. For
   Vehicle B (`LOGIN_CREDENTIALS`), it writes `<slot_dir>/.credentials.json` at mode
   `0600`.

2. **`credential_scope_env(slot_dir, blob, vehicle=…)`:** returns the environment
   overrides merged into the subprocess environment.
   Both vehicles set `CLAUDE_CONFIG_DIR=<slot_dir>` and
   `ANTHROPIC_CONFIG_DIR=<slot_dir>/.anthropic` so host profiles cannot outrank the
   slot. Vehicle A also sets `CLAUDE_CODE_OAUTH_TOKEN=<blob>`, `DISABLE_UPDATES=1`,
   and—when `METAPROC_WORKER_ID` is unset—`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`.

3. **`credential_scrub_env(vehicle=…)`:** returns the environment variables to unset
   before spawning so higher-precedence credentials in the operator’s ambient
   environment cannot outrank the pooled credential.
   Vehicle A keeps `CLAUDE_CODE_OAUTH_TOKEN` (it is the credential) and scrubs
   cloud-provider mode flags (`CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`,
   `CLAUDE_CODE_USE_FOUNDRY`), `CLAUDE_CODE_CREDS_JSON`, `ANTHROPIC_AUTH_TOKEN`,
   `CLAUDE_CODE_APIKEY_HELPER`, `CLAUDE_CODE_OAUTH_REFRESH_TOKEN`,
   `CLAUDE_CODE_OAUTH_SCOPES`, and the Anthropic profile and Workload Identity
   Federation variables (`ANTHROPIC_PROFILE`, `ANTHROPIC_FEDERATION_RULE_ID`,
   `ANTHROPIC_ORGANIZATION_ID`, `ANTHROPIC_IDENTITY_TOKEN[_FILE]`,
   `ANTHROPIC_SERVICE_ACCOUNT_ID`, `ANTHROPIC_WORKSPACE_ID`). Vehicle B scrubs
   `CLAUDE_CODE_OAUTH_TOKEN` as well.

   **`ANTHROPIC_API_KEY` is deliberately not scrubbed.** Enterprise API-key mode is an
   explicit operator choice; silently masking it would hide an intentional config.
   Instead, `pool_dispatch.py:compose_slot_env` refuses slot acquisition with
   `PoolAuthOverrideError` when any key from
   `pool_dispatch.py:auth_override_refusal_keys("claude-code-cli")`
   (`ANTHROPIC_API_KEY`) is live in the parent environment.
   This separates defense-in-depth policies: *scrub* removes variables the harness can
   safely override silently; *refuse* halts dispatch on variables where silent override
   would mask operator intent.

### Command-Line Construction

`build_command` (via `_build_claude_flags` in `src/metaproc/adapters/claude_cli.py`)
assembles the CLI invocation.
The key flags for non-interactive runs are:

- **`--permission-mode bypassPermissions`:** required in the adapter config.
  Still set for clarity of intent and for runs where `ENV_SCRUB` is not active (such as
  GCP Batch workers or Vehicle B).
- **`--dangerously-skip-permissions`:** added when `permission_mode` is
  `bypassPermissions`.
- **`--add-dir <project-cwd>`:** extends the agent’s file-access scope to the project
  root so it can write to `<run_dir>/<step>/<item>/...`, which sits outside the slot
  directory.
- **`--allowedTools`:** set to the trusted-dispatch tool set
  (`Bash Write Edit Read Glob Grep WebSearch WebFetch Task TodoWrite NotebookEdit`),
  which survives `ENV_SCRUB=1` and unblocks non-interactive local Vehicle A runs.
- **`--setting-sources user`:** added under `bypassPermissions` so the slot reads only
  its own user-global scope and ignores project-level `.claude/` settings.
- **`--no-session-persistence`:** added by default whenever `no_session_persistence` in
  the adapter config is not `false`, keeping attempts from leaking session state.
  Setting `no_session_persistence: false` lets Claude Code write native transcripts
  under `<slot_dir>/projects/`, which `SlotCoordinator.preserve_native_session_logs`
  then copies into `.logs/native/`.
- **`--strict-mcp-config`:** opt-in via adapter config; refuses unknown MCP server names
  rather than silently ignoring them.

### Why the Harness Allows a Wide Tool Set

The trusted-dispatch tool set
(`Bash Write Edit Read Glob Grep WebSearch WebFetch Task TodoWrite NotebookEdit`) is
broad enough to match bypassing tool gating while keeping credential scrubbing active:
the inner CLI’s Bash calls, hooks, and MCP children do not see the parent’s auth
environment. We accept the loss of fine-grained prompt-injection protection in exchange
for unattended-dispatch viability.

When a workflow needs tighter gating (for example, a research-only step that must not
write or run shell commands), configure a narrower `tools` allowlist in that step’s
adapter config rather than restricting the default.

## Pitfalls Encountered (and How the Design Avoids Them)

Each row records a failure mode observed in production or smoke runs and the design
element that prevents recurrence.

| Pitfall | Symptom | Avoided by |
| --- | --- | --- |
| Stray `apiKeyHelper`-bearing `settings.json` in slot dir silently overrides `CLAUDE_CODE_OAUTH_TOKEN` | Vehicle A run hits Anthropic on the wrong account even though the right token is in env | `materialize_credential` asserts no `.credentials.json` or `settings.json` in slot and raises if found |
| Host Anthropic profile or ambient `ANTHROPIC_AUTH_TOKEN`, `apiKeyHelper`, or cloud-provider flag outranks the pooled credential | Slot reports the right fingerprint while API calls use another account | `credential_scope_env` redirects `ANTHROPIC_CONFIG_DIR` to `<slot_dir>/.anthropic`; `credential_scrub_env` unsets silently overridable higher-precedence vars |
| Operator’s ambient `ANTHROPIC_API_KEY` outranks the pooled credential | As above, while the harness cannot tell whether enterprise API-key mode was intentional | `pool_dispatch.py:compose_slot_env` refuses acquisition using `auth_override_refusal_keys` |
| Inner Claude inherits parent CLI’s `CLAUDECODE=1` and treats itself as a nested tool | CLI skips startup logging or alters output format | `prepare_env` strips `CLAUDECODE` before spawn |
| Inner CLI auto-updates mid-dispatch, mixing versions across attempts | Attempts run different CLI versions with classifier drift | `DISABLE_UPDATES=1` set in `credential_scope_env` |
| Inner CLI persists session state from a prior attempt | Stale conversation context bleeds into the next attempt | `--no-session-persistence` set unless `no_session_persistence: false` is configured |
| Tool calls denied silently because CLI prompts in batch mode (`stdin = /dev/null`) | Agent reports success while writing nothing (`invalid_outputs` failure) | `--permission-mode bypassPermissions` is required in adapter config; raises `ValueError` if absent |
| Bash/Write tool calls denied despite `bypassPermissions` because of `ENV_SCRUB=1` override | Cascading failures with “Permission mode forced to default—CLAUDE_CODE_SUBPROCESS_ENV_SCRUB is set” in the log | `--allowedTools` with the trusted-dispatch tool set on local runs; `ENV_SCRUB` omitted on root Batch workers (`METAPROC_WORKER_ID` set) |
| Agent writes outputs outside the slot’s `CLAUDE_CONFIG_DIR` and file scope blocks it | Output validator reports file not found while the agent reports success | `--add-dir <project-cwd>` extends file scope to the project root |
| `{{run.variant}}` in output path renders literally because validator gets the wrong variables dict | `output validation failed: ... file not found` even though the file exists on disk | `_execute_agent_step` passes `step_vars` (with `VARIANT=effective_variant`) to `validate_item_outputs` |

## Failure-Mode Taxonomy

For incident triage, three classes of failure stem from this surface:

1. **Credential precedence failure:** Inner CLI uses the wrong account.
   Check for stray slot files (`ls <slot_dir>`), surviving env vars
   (`env | grep -E 'ANTHROPIC|CLAUDE_CODE_OAUTH'`), and `apiKeyHelper` in any settings
   file in scope.
2. **Permission-gate failure:** Tool calls are denied silently.
   Check for the
   `Permission mode forced to default — CLAUDE_CODE_SUBPROCESS_ENV_SCRUB is set` warning
   in the per-attempt JSONL log; if present, verify `--allowedTools` in the resolved
   command and invocation sidecar.
3. **File-scope failure:** Validator reports file not found while the artifact exists on
   disk. Check `{{run.artifact_namespace}}`, `{{run.variant}}`, `{{run.dir}}`, and
   `{{item}}` resolution between command construction and output validation.

## Version Compatibility Matrix (Claude Code CLI 2.1.x)

Compiled from upstream release notes
([anthropics/claude-code/releases](https://github.com/anthropics/claude-code/releases))
and validation against `src/metaproc/adapters/claude_cli.py`. Only releases with
relevant changes to non-interactive subprocess invocation are listed;
`PINNED_CLAUDE_CODE_CLI_VERSION` in `src/metaproc/adapters/claude_cli.py` is
**`2.1.358`**.

| Version | Date | `--permission-mode bypassPermissions` honored when `ENV_SCRUB=1`? | `--allowedTools` workaround functional? | Notes |
| --- | --- | --- | --- | --- |
| v2.1.89 | 2026-04-01 | Yes (`ENV_SCRUB` not yet introduced) | N/A | Baseline before `ENV_SCRUB` hardening. |
| **v2.1.98** | 2026-04-09 | **No (`ENV_SCRUB` forces `default`)** | **Yes (documented workaround)** | Introduces `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`, Linux PID-namespace isolation for Bash, and the permission-mode override warning. |
| v2.1.110 | 2026-04-15 | No change | Yes | `PermissionRequest` hooks respect `disableBypassPermissionsMode`. |
| v2.1.113 | 2026-04-17 | No change | Yes | Native-binary migration; Bash deny rules tightened. |
| v2.1.119 | 2026-04-23 | No change | Yes | `--print` honors per-agent `tools:` and `permissionMode`. |
| v2.1.126 | 2026-05-01 | No change | Yes | `--dangerously-skip-permissions` scope expanded (`.claude/`, `.git/`, `.vscode/`, shell configs); OTEL env vars no longer inherited. |
| **v2.1.358** | 2026-12 | No change (still overridden by `ENV_SCRUB`) | **Yes (current pinned version)** | Carries Claude Opus 5.6 and Sonnet 5.6 (2.1.354+), headless `claude -p` fixes (`--json-schema` content-filter status, `--no-session-persistence` temp cleanup, `mcp_tool` hook session expiry), and reliability fixes (2.1.355–2.1.358). |

Upstream issues tracking the `ENV_SCRUB` coupling and warning text:

- [anthropics/claude-code#51258](https://github.com/anthropics/claude-code/issues/51258):
  `ENV_SCRUB` and permission-mode coupling (filed against v2.1.98).
- [anthropics/claude-code#46260](https://github.com/anthropics/claude-code/issues/46260):
  confusing override warning text (filed against v2.1.100).

Passing `--allowedTools` with the trusted-dispatch tool set remains the upstream
workaround through the pinned `2.1.358` release.

## False-Positive Classifier Pitfall

Under heavy auth-pool contention (for example, several parallel Claude orchestrators
sharing a small OAuth pool), Claude Code subprocesses can hit 429 rate-limit exhaustion
mid-session and exit with code 1.

The `claude-startup-exit-1-silent` regex in `src/metaproc/dispatch/known_bugs.py` uses
forward-only negative lookaheads `(?!.*\d{3,})` and `(?!.*\berror\b)` anchored at the
`exit code 1` match position.
To prevent rate-limit or API errors from being misclassified as that silent-startup bug
(which carries `severity=ABORT` and halts retries),
`metaproc.dispatch.pool_dispatch.classify_failure_for_slot` **appends** the slot-local
`claude-code-debug.log` content *after* the engine error string
(`f"{error_str}\n{debug_text}"`). Because diagnostic tokens such as `429`,
`rate_limit_error`, and `error` appear after the `exit code 1` match, the forward-only
negative lookaheads exclude them and the failure routes to the rate-limit cooling path
instead of aborting.

Prepending `debug_text` before `error_str` reintroduces the bug: the lookaheads cannot
look backward, so `claude-startup-exit-1-silent` fires on 429 exits and produces
cascading `permanent failure [known-bug:claude-startup-exit-1-silent]` events that
resemble an `ENV_SCRUB` failure because the debug log also contains the `ENV_SCRUB`
warning. Keep the append order intact whenever editing `classify_failure_for_slot`.

**Diagnostic checklist** before assuming an `ENV_SCRUB` problem:

1. Check `events.jsonl` for the affected item: is `api_status == 429`?
2. Grep the per-attempt debug log for `rate_limit_error` or `monthly usage limit`.
3. Run `metaproc auth usage <run-dir>` to check whether the pool is saturated.
4. Verify the adapter command line in the `.jsonl.invocation.json` artifact includes
   `--allowedTools "Bash Write Edit Read Glob Grep WebSearch WebFetch Task TodoWrite NotebookEdit"`.
   If it does, the `ENV_SCRUB` workaround is active and the failure has another cause.

## References

- [code.claude.com/docs/en/env-vars.md](https://code.claude.com/docs/en/env-vars.md)
- [code.claude.com/docs/en/permissions.md](https://code.claude.com/docs/en/permissions.md)
- [code.claude.com/docs/en/permission-modes.md](https://code.claude.com/docs/en/permission-modes.md)
- [code.claude.com/docs/en/settings.md](https://code.claude.com/docs/en/settings.md)
- [code.claude.com/docs/en/cli-usage.md](https://code.claude.com/docs/en/cli-usage.md)
- [code.claude.com/docs/en/claude-directory.md](https://code.claude.com/docs/en/claude-directory.md)
- [code.claude.com/docs/en/iam.md](https://code.claude.com/docs/en/iam.md)
- [anthropics/claude-code#51258](https://github.com/anthropics/claude-code/issues/51258)
  (`ENV_SCRUB` and permission-mode coupling)
- [anthropics/claude-code#46260](https://github.com/anthropics/claude-code/issues/46260)
  (confusing override warning)
- [arch-authentication.md](arch-authentication.md) (Vehicle A and Vehicle B credential
  pool architecture)
- `src/metaproc/adapters/claude_cli.py` and `src/metaproc/dispatch/pool_dispatch.py`

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
