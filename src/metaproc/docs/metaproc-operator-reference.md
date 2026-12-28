---
title: Metaproc Operator Reference
description: The runtime command and recovery reference for operators (human or agent) launching, monitoring, and recovering metaproc workflows.
---
# Metaproc Operator Reference

> **READ THIS FIRST.** If you are an operator agent (human or AI) about to launch,
> monitor, or recover a metaproc workflow, the rules in this doc are not optional.
> They are derived from concrete failures where an operator skipped them and lost hours.
> The CLI surfaces this doc via `metaproc help operator`. If you have NOT read § Top
> mistakes to avoid + § Operating Rules below, stop and read them before touching a run.

Related docs: [concepts](metaproc-concepts.md) (first principles) ·
[developer guide](metaproc-developer-guide.md) (extending metaproc).
This reference and the other bundled docs are served at runtime via
`metaproc help <operator|concepts|developer>`.

## Top Mistakes to Avoid

Treat this as a pre-flight checklist.

| Mistake | Right thing to do |
| --- | --- |
| Replacing run-state checks with a private filesystem parser | Use `metaproc status`, `pulse`, `pool`, and `stats` for state and lifecycle. For agent debugging, also inspect the original logs directly as described below. |
| Treating a rollup or generic exit code as the whole diagnosis | Identify the affected attempt and inspect its native transcript and captured output. Report the observed cause, evidence location, and any missing evidence. |
| Treating a low operator cap as a memory-safety control | Set the intended upper bound and let adaptive memory and provider ceilings reduce concurrency from there. |
| Writing an external autopilot or state parser | Add the missing Metaproc command or express the flow as a process spec. |
| Retrying deterministic failures | Adapter classifiers must abort on authentication, installation, version, schema, and configuration failures. |
| Launching without live authentication checks | Run `metaproc auth-check --live --variant <profile>` for every intended profile. |
| Passing environment assignments directly to `caffeinate` | Use `caffeinate ... -- env VAR=value command`; the first argument after `--` must be an executable. |
| Reading macOS free-memory percentage as pressure | Use the runpool pressure events and `metaproc pool status`; reclaimable pages make the raw percentage misleading. |
| Using an aggressive stall timeout for long agent turns | Start with the documented default and change it only after inspecting progress and kill events. |

## Adapter Failure-Classification Contract

Metaproc classifies failures on two separate paths.
The engine’s generic classifier maps error text to retry classes such as rate limit,
timeout, server error, invalid output, and crash.
That classification drives ordinary retry policy for every adapter.

Agent timeouts are retryable for scalar steps and fan-out items alike, and they draw the
full `max_retries` budget (12 by default) with the same backoff as other transient
failures; only invalid output is capped, at three retries.
A step that always exceeds `timeout_s` therefore runs up to 13 times by default, costing
13 times its timeout plus about 21 minutes of backoff before it fails.
When a timeout is not transient, raise `timeout_s` or lower the budget:
`for_each.retry.max_retries` for a fan-out step, `process.defaults.retry.max_retries`
for scalar steps.

A `mode: code` step has no adapter beneath it to retry a model call, so a handler that
calls an API relies on its step’s declared budget.
A mapped code step that declares `for_each.retry` re-attempts an item whose handler
raised, or whose command failed, with a rate limit, a per-minute quota refusal, a 5xx, a
timeout, or a connection reset.
The engine reads that from the exception and the causes chained to it: an HTTP status
the exception carries (`status_code`, `code`, `status`, or `response.status_code`), a
standard timeout or connection error, an HTTP transport error type such as httpx’s, and
the error text. A daily or hard quota, an authentication or billing refusal, any other
handler exception, and a bare nonzero exit are not retried.
The declared `max_retries` is the item’s whole budget, with backoff from
`initial_backoff_s` to `max_backoff_s`; a `Retry-After` header is not read.
Without a declared `for_each.retry`, a code item runs once, and a scalar code step is
not retried.

When a launch holds a credential-pool slot, the slot teardown path can also ask an
auth-capable adapter to classify credential state and severity.
Claude and Codex provide that adapter classifier.
Gemini and Pi do not, so their failures remain on the generic engine path.
An `unknown` slot classification also defers to the generic result.
Output-validation errors bypass the slot classifier because the engine owns their retry
decision.

Known-bug signatures are adapter evidence, not a third retry mechanism.
The Claude debug-log ordering and false-positive checks are documented in
[`arch-claude-code-harness.md`](arch-claude-code-harness.md#false-positive-classifier-pitfall).
The extension contract is in
[`metaproc-developer-guide.md`](metaproc-developer-guide.md#adapter-contract-classify_failure-is-mandatory).
For an individual failure, inspect the task error, retry event, and `auth_outcome` event
together; an opaque exit code alone does not identify which classifier decided the
result.

Use command help for exact flags:

```bash
uv run metaproc --help
uv run metaproc run-process --help
uv run metaproc trace --help
uv run metaproc pool --help
uv run metaproc auth --help
uv run metaproc gcp --help
```

For procedural how-tos, see the runbooks under
[`runbooks/`](https://github.com/jlevy/metaproc/blob/main/docs/runbooks):

| Runbook | Use when |
| --- | --- |
| [`environment-bootstrap.runbook.md`](https://github.com/jlevy/metaproc/blob/main/docs/runbooks/environment-bootstrap.runbook.md) | First-time setup on a new machine or fresh shell; tool installs; `auth-check` preflight. |
| [`credential-setup.runbook.md`](credential-setup.runbook.md) | Wiring per-adapter credentials (Claude OAuth pool, Codex ChatGPT-plan, Gemini modes, GCP infra + Secret Manager). |
| [`cloud-dispatch.runbook.md`](cloud-dispatch.runbook.md) | Running, monitoring, and recovering jobs on GCP Batch (`--backend gcp-worker`). |
| [`adapter-compatibility.runbook.md`](https://github.com/jlevy/metaproc/blob/main/docs/runbooks/adapter-compatibility.runbook.md) | Adapter-routing pitfalls (pi-cli API matrix, Gemini 3 `thought_signature`, ADC on Batch, `derive_variant` cascade). |
| [`adding-a-new-llm-provider.runbook.md`](https://github.com/jlevy/metaproc/blob/main/docs/runbooks/adding-a-new-llm-provider.runbook.md) | Onboarding a new model or provider into the dispatch matrix. |
| [`softschema-validation.runbook.md`](https://github.com/jlevy/metaproc/blob/main/docs/runbooks/softschema-validation.runbook.md) | Validating softschema-tagged artifacts. |
| [`browser-streaming-smoke.runbook.md`](https://github.com/jlevy/metaproc/blob/main/docs/runbooks/browser-streaming-smoke.runbook.md) | Browser streaming smoke procedure. |

For implementation contracts see [`metaproc-design.md`](metaproc-design.md), for pool
behavior [`arch-runpool.md`](arch-runpool.md), and for naming rules
[`conventions.md`](conventions.md).

## Operating Rules

1. Use metaproc commands for run state and lifecycle, and original logs for deeper
   debugging. Read-only filesystem inspection is appropriate for understanding agent
   behavior or diagnosing gaps in a Metaproc report.
   Use the [monitoring commands](#monitoring-commands) for routine checks instead of
   parsing `.state/` or `.logs/` with private shell or Python scripts.
   Keep orchestration and state mutation in the CLI. Track a missing recurring
   monitoring capability as an issue while using the available source evidence to
   investigate the current failure.
2. Treat `.state/` as harness-owned runtime state.
   Files in `.state/` are full-rewrite or frozen records used for resume, adoption, and
   status checks. Do not hand-edit them except through operator commands such as
   `metaproc override` or `metaproc gcp scale`.
3. Treat `.logs/` as operational logs.
   Files in `.logs/` are append-only source streams, captured stdout/stderr, workflow
   tool streams, or derived JSONL outputs.
   Logs help with trace extraction, debugging, cost, and health analysis, but completion
   state lives in `.state/`.
4. Keep append-only streams single-writer scoped.
   Runpool logs are scoped by step or worker because concurrent pools must not append to
   one shared file. Per-attempt agent logs are scoped by step and item.
5. Treat trace output as derived.
   `metaproc trace <run-dir> --extract` reads source logs and creates or overwrites
   `.logs/derived/trace.jsonl`; it changes the run tree even though the source logs
   remain unchanged. If an immutable receipt or digest binds that tree, extract on a
   separate local review copy and retain the original tree unchanged.
   Trace queries without `--extract` read the existing store and do not refresh it.
   Derived traces can be regenerated and should not be edited by hand.
6. Read `steps` and `tasks` as different scopes.
   `steps` means step-runner control-plane data.
   `tasks` means runtime task execution data, including status, attempts, results, and
   agent/session logs.
7. Set the operator cap from measured host capacity; let the runpool govern within it.
   `--max-concurrency` at launch and `pool override --cap N` mid-run set the *operator
   cap*, which is a hand-set ceiling, not the safety governor.
   For a local `run-process`, the launch cap is shared by executable leaves across
   fan-out pools, scalar steps, and composite scopes.
   A `gcp-worker` launch applies it independently inside each worker.
   The adaptive memory and provider ceilings are what actively govern under pressure.
   A per-minute provider quota refusal halves the provider ceiling by itself and holds
   recovery for `quota_backoff_hold_s`, so a quota episode does not call for
   `pool override --cap`; `pool events` shows each response as a `quota_backoff` line.
   Command-backed `mode: code` steps also use the shared launch cap and may execute
   concurrently at one DAG level; fan-out paths retain their step caps.
   The run-owned synchronous executor defaults to 32 workers and grows to an explicit
   higher launch cap, so its implementation capacity does not silently lower that cap.
   Code subprocesses share the process directory, so commands that mutate repository
   state, lockfiles, or other shared paths must use per-item paths or their own
   synchronization. For local agent-pool dispatches (claude, codex, gemini, pi-cli), use
   the execution profile’s measured process-tree RSS and available host headroom to set
   the cap. A tighter value silently caps
   `effective_target = min(memory_ceiling, provider_ceiling, operator_cap)` with no
   warning, even when the host could safely run more.
   See [`arch-runpool.md`](arch-runpool.md) § “Operator cap selection” for the profile
   evidence and current limitations.
8. Treat `mode: code` work as owned by the step.
   A command-backed step owns its complete process group.
   Metaproc terminates surviving descendants and flushes the command log before
   releasing run capacity, including after an exit-zero leader.
   Intentional daemonization is therefore unsupported.
   A long-running Python handler under `run-process` must check
   `StepContext.cancel_requested()` at safe checkpoints and return promptly; Metaproc
   waits for started handler work rather than abandoning a thread that may still write
   artifacts. On failure, inspect the task’s `process_*.log` for original command output
   or a handler traceback.
   The status and CLI summarize that evidence with a bounded, credential-redacted cause
   and a relative log path.
   A missing or unimportable handler in `run-process` fails its task while independent
   steps continue; normal dependency and `on_failure` policy still decide whether
   downstream steps can run.

## Runtime Terms

| Term | Operator meaning |
| --- | --- |
| Step | Authored DAG node in the process spec |
| Step runner | Harness control plane that executes a step, especially a fan-out pool |
| Item | Workflow data record or scalar supplied to a step, often from an items file |
| Task | Runtime execution record for one step applied to one item; scalar steps have one task for the step |
| Attempt | One launch or retry within a task |
| Scope root | A run directory or composite child-process directory with its own `.state/` and `.logs/` |

Use **item** for workflow data and **task** for the harness-owned execution record.
The `tasks/` path segment is about execution state, not the input data by itself.

### Mapped composite scopes

A composite step may declare `for_each` to run one child process per roster item.
The child evaluator runs in the parent process; it does not start a child Metaproc
command or acquire another orchestrator lease.
For item `AAPL` on step `research`, the child scope is `<run>/research/AAPL/` and the
parent task state is `<run>/.state/tasks/research/AAPL/`.

The child process declares every output required for its own valid completion.
The mapped parent separately declares the subset it publishes to downstream steps; the
first implementation does not automatically project child ports.
Metaproc validates both boundaries and revalidates every child-process output before
reusing a completed parent item.
This is stricter than earlier scalar-composite behavior: an inaccurate child output
declaration now fails and must be corrected or removed.
Duplicate resolved item keys fail before execution.

`for_each.max_concurrency` is an optional ceiling on active structural scope evaluators.
It is not a memory estimate or a replacement for executable-leaf and host admission.
Retries belong to child leaves; a whole-scope `for_each.retry` is rejected.
Mapped composites currently run on one host; selecting `gcp-worker` is rejected before
any active DAG step or cloud dispatch begins.
To place a mapped process on one GCP Batch VM, use one `gcp run` task whose command is
`run-process --backend local`; do not chain `gcp run` calls per step or item.

## Starting Runs

Run the full DAG with `run-process`. Most workflow-specific inputs are process
variables, passed with repeated `--var` arguments:

```bash
uv run metaproc run-process path/to/workflow.process.md \
  --var RUNS_DIR=/absolute/path/to/runs \
  --var RUN_ID=<run-id>
```

Useful dispatch selectors:

- `--from <step>` starts at a step and lets downstream dependencies run
- `--only <step>` runs only the named step
- `--only-scope-step <path>` enters a nested step through its parent process; repeat it
  for mapped items
- `--scope-through-target` with a nested selector runs the target and its prerequisite
  closure, stopping before dependent steps
- `--skip <step>` marks a step skipped for this invocation
- `--force` bypasses reuse checks throughout the run, including composite descendants
- `--dry-run` prints the plan without launching work

`--from` and `--only` narrow the walk; they do not re-run a step that is already
complete. Add `--force` to re-run it.

`--skip`, `--from`, and `--only` name root-process steps.
To retry one nested step, pair `--only <root-step>` with `--only-scope-step` and its
exact scope path, for example `--only depth --only-scope-step depth/ACME/fetch`. The
path includes each composite step and mapped item key.
The runner enters only that item, verifies that omitted ancestors completed, and reruns
the selected step and its descendants.
Other items, including pending items, remain untouched.
A selected composite reruns its child process; inspect that child and its downstream
steps before invoking one that makes external requests or agent calls.

Repeat `--only-scope-step` to select distinct item keys under the same root mapped
composite, with the same descendant suffix for every item.
For example, repeat `depth/ACME/fetch` and `depth/BETA/fetch` with `--only depth`. The
runner validates the entire allowlist before dispatch, runs only those children under
one root lease and one resource finalization, and uses `--max-concurrency` to bound
their executable leaves.
Each child retains its own canonical scope identity.
A selector that stops inside a child leaves the mapped parent item deferred.
A selector naming the mapped item itself, such as `depth/ACME`, runs its whole child and
validates the mapped output; if every required output passes, that item completes while
the root remains scoped.
A missing, duplicate, terminal, or differently shaped selection fails rather than
widening the run.

To prepare a bounded stage without starting its downstream fetch, add
`--scope-through-target` to the same selector.
At the target’s immediate containing scope, Metaproc runs the target and its transitive
prerequisites in dependency order; it omits unrelated siblings and downstream steps.
A selected composite runs its whole child process using normal completion reuse, so a
second invocation preserves a completed agent result.
For example,
`--only depth --only-scope-step depth/ACME/query-plan --scope-through-target` can
prepare a query plan and stop before `fetch`. This mode also accepts a repeated
mapped-item allowlist.
Prerequisites in earlier containing scopes must already be complete; a deeper leaf
selection does not implicitly initialize those outer scopes.
Verify the resolved target and its child plan before use, especially when they contain
paid steps.

The scoped invocation writes `selected_scope_step` to `process-status.yaml`; a batch
also writes the exact `selected_scope_steps` list and a nonempty batch marker in
`selected_scope_step`. It records `selected_scope_mode` as `downstream` or `through`;
that mode remains with the marker through partial resumes.
Native status shows `SCOPED`, and completion checks do not certify the full run.
A successful unrestricted full evaluation clears the marker after processing remaining
work; a failed or still-partial resume retains it.
The selector cannot be combined with `--from`, `--force`, `--skip`, `--cloud`, or
`--dry-run`. Its dry run is refused because a root-only preview cannot show the selected
child plan.

A local run serves the execution profiles its agent steps pin, scalar or mapped, from
one run-owned pool, as long as those profiles resolve an equal pool ceiling (after
`max_concurrency_hint`), `host_max_concurrency`, `estimated_process_rss_bytes`, and
`initial_memory_budget_fraction`. The bundled profiles for different agent CLIs do not
all match, so a run that maps one step over a Claude profile and another over a Gemini
or Codex profile needs those resources aligned in its own profiles.
A leaf whose profile differs in any of them fails before launch with an error naming
both values; align the resources or run those steps as separate runs.
`metaproc pool status <run-dir>` lists one lane per profile served.
See [arch-runpool.md](arch-runpool.md) § Several Execution Profiles in One Run.

For the common “I edited one step, rerun and reuse the rest” loop, you usually do
**not** pass any of these flags; rerun with the same `RUN_ID` and let the fingerprint
cascade decide. See [§Iterating on a Single Step](#iterating-on-a-single-step).

For exact semantics and current flag names, run:

```bash
uv run metaproc run-process --help
uv run metaproc plan --help
uv run metaproc deps --help
```

### Domain Dispatch Pattern

Metaproc should receive concrete run invocations, not domain-specific selection logic.
For daily or recurring domain workflows, keep roster selection, tiering, source-health
policy, and reporting in the client package playbook or CLI, then compile that intent to
ordinary metaproc commands.

For example, a downstream daily-batch playbook can own branch setup, roster generation,
preflight, source-health gates, launch commands, monitoring, salvage, and rollup.
The generated daily plan or report should link that playbook instead of restating the
full operating procedure.
Domain workflows should keep routine runtime defaults in process frontmatter, usually
`process.defaults.default_execution_profile` plus input defaults such as `runs_dir` and
`artifact_namespace`. Use `--variant <profile>` only when a run intentionally overrides
that process default.

The reusable metaproc command set is:

| Need | Command |
| --- | --- |
| Validate process headers | `uv run metaproc check-headers <process-dir>` |
| List execution profiles | `uv run metaproc variants <process>` |
| Auth/capacity preflight | `uv run metaproc auth-check --live --variant <profile>` |
| Launch the DAG | `uv run metaproc run-process <process> --var KEY=value ...` |
| Launch with profile override | `uv run metaproc run-process <process> --variant <profile> --var KEY=value ...` |
| Check progress | `uv run metaproc status <run-dir>` |
| One-line health pulse (orch/progress/auth) | `uv run metaproc pulse <run-dir>` |
| Check pool pressure | `uv run metaproc pool status <run-dir>` |
| Read pool events | `uv run metaproc pool events <run-dir>` |
| Tail summarized task logs | `uv run --frozen metaproc tail <attempt-log-dir> --once --summary` |
| Build/query trace health | `uv run metaproc trace --extract <run-dir>` then `uv run metaproc trace --health <run-dir>` |
| Stop a local run | `uv run metaproc kill <run-dir>` |

If a domain operator needs a recurring status field that is not available through these
commands, add it to the domain report or to metaproc.
Keep recurring state checks in those commands.
Direct source-log inspection is part of debugging and does not require waiting for a new
Metaproc feature.

### Direct Agent Debugging

Start with `metaproc status <run-dir>` to identify the affected step, item, and current
run state. A failure count, generic exit code, or extracted trace is not a complete
explanation of agent behavior.
Cross-check apparent trace failures against current status and attempt liveness.
An absent terminal result in a transcript does not establish that an attempt failed
while it is still running; an existing trace may also predate the latest progress.
Open the retained source evidence for the relevant attempt:

- Per-attempt captured agent streams are under
  `<scope>/.logs/tasks/<step_id>/<item_key>/`. Inspect the attempt-specific JSONL and
  any captured stderr or debug files present there; adapters differ in what they emit.
- A pooled Codex or Claude attempt can also retain the CLI’s externally owned session
  records under
  `<scope>/.logs/native/<step_id>[/<item_key>]/<session-stem>.<set-name>/`. These raw
  records are isolated because their schemas differ from captured streams.
  Generic status, stats, trace, usage, resource, and compaction commands skip them by
  default; inspect them directly or with tooling that explicitly supports the native
  format.
- Scalar captured process output is under `<scope>/.logs/tasks/<step_id>/`, and
  item-scoped captured output is under its `<item_key>/` directory.
  The runtime artifact table below describes the `process_<attempt_id>.log` naming
  pattern.
- Each nested composite has its own scope root.
  Correlate the task status, attempt metadata, timestamps, and provider session identity
  before choosing logs; do not mix a previous retry with the active or final attempt.

`metaproc tail <attempt-log-dir> --once` renders recognized JSONL streams in the
supplied directory. Pass the directory that directly contains the attempt’s JSONL files;
`tail` does not recurse through a run’s task directories.
It accepts multiple directories when several attempts need inspection.
Use a text viewer or ordinary read-only tools to inspect an actual source path:

```bash
less '<source-log-path>'
tail -n 100 -f '<active-source-log-path>'
gzip -cd '<source-log-path>.gz' | less
zstd -cd '<source-log-path>.zst' | less
```

These commands read the captured file directly, without an additional Metaproc parser or
trace projection. Capture itself can already have transformed the stream: logged local
launches combine stderr with stdout, and the Pi capture filter drops `message_update`
and `tool_execution_update` events before writing the task log.
Those events cannot be recovered from that file.
Inspect provider-native or debug logs when they are available, and report when the full
original stream was not retained.

`metaproc tail --summary` and `.logs/derived/trace.jsonl` are derived views; return to
the captured source when their interpretation is incomplete or suspect.
Preserve available source logs during an investigation, and avoid lossy compaction until
the needed native evidence has been retained.
Read the affected attempt through its final available record before retrying, changing
timeouts, or revising its prompt.
Distinguish a reported agent result, a tool error, and an interrupted stream; correlate
them with the recorded task cause, process exit, output validation, and pool kill or
retry events before choosing a remedy.

Treat native session records as private run data.
They can contain full prompts and responses, tool inputs and outputs, file contents read
by the agent, and provider metadata.
Do not attach them to public reports or include them in shared run bundles without
explicit authorization and a content review.
They follow the ordinary `.logs/` lifecycle: they are operational, potentially large,
gitignored, safe to delete, and not promoted into the durable declared-artifact tree.
After credential-slot teardown, the preserved set is Metaproc’s run-scoped copy;
deleting it makes that evidence unavailable.
Private filesystem modes limit initial access but do not replace an export or sharing
policy.

Report the observed cause, its affected step/item/attempt, the source path and relevant
timestamp or excerpt, and the retry or waiting state.
If the cause is unknown, say so and identify missing or unreadable evidence instead of
reporting an unexplained “step failed.”
If cloud or hydrated logs are not local, use the documented backend retrieval commands
and state their availability.
Do not copy credentials or private prompt payloads into shared reports.

Current status output does not render every failed-item cause, and not every adapter
captures every native log.
Treat those absences as limits of the report or capture, rather than evidence that the
agent had no error. Inspect what is available and record the diagnostic gap for
correction.

For local laptop runs, sleep can present as a per-item stall.
Check `metaproc status` first: if it shows the item retrying, let the retry run; if the
orchestrator exited, restart the same launch command with the same `RUN_ID` so completed
steps can be reused.
Create a new run ID only when a clean duplicate run is intentional.

### Two Concurrent Runs on One Host

Local agent launches contend for shared host slots.
Admission runs through a disk-backed semaphore under
`~/.metaproc/runpool/host-slots/<namespace>/`, where each slot is staged with a
`lease.json` naming the owning process and claimed by one atomic `os.rename` syscall.
Standalone pools acquire slots inside RunPool and propagate an admission timeout or
error. Under local `run-process`, the run-owned pool takes an agent leaf’s slot itself,
once it admits the leaf’s process and just before launch, so a slot is held only while
an agent runs; an agent leaf without a run-owned pool takes a scalar-path gate instead.
Both of these paths fail open after a 60-second wait: they log the failure, record
`host_admission_denied` with `decision: bypass` and `waited_s`, and launch without a
slot, including when the leaf belongs to a mapped step.
Count waits and ungoverned launches with
`metaproc pool events <run-dir> --type host_admission_denied --summary`.

It is not, however, a negotiated ceiling, and an operator planning two concurrent runs
should know why:

- **Each process brings its own limit and contends only for a prefix of the slots.** A
  gate with limit N scans slots `0` through `N-1`, so a run resolved to 4 never polls
  slot 4 and a second run resolved to 16 can occupy slots the first cannot see.
  Two runs agree on a slot ceiling only when both resolve to the same limit and acquire
  a lease for every launch.
  The profile, environment, command-line concurrency, batch size, and scalar-versus-pool
  path can all affect that result.
- **Adaptive concurrency is per process.** Each pool samples host pressure and moves its
  own ceiling; nothing exchanges targets.
  Reading the same host does not guarantee fair sharing, coordinated startup, or
  convergence between controllers.

`METAPROC_HOST_MAX_LOCAL_AGENTS` takes the minimum of its value and the profile’s
`host_max_concurrency`, or the path-specific default when the profile omits that key.
It can lower a host-admission limit but cannot raise one.
The default for a `run-process` agent leaf is the run-owned pool’s ceiling, which is
`--max-concurrency` lowered by the profile’s `max_concurrency_hint`, so a single run
admits as many agents as that pool can run at once; a leaf without a run-owned pool
defaults to 4. Two runs at `--max-concurrency 30` share slots `0` through `29`: together
they hold at most 30, and each leaf beyond that waits 60 seconds and launches without a
slot. A leaf takes its slot when its pool admits its process and releases it when the
process exits, so leaves queued behind adaptive capacity hold none.
To bound two runs without bypassed launches, give both the same
`resources.host_max_concurrency`, equal to the intended total, and keep the sum of their
`--max-concurrency` values at or below it.
`max_concurrency_hint` is separate: it caps the pool maximum derived from
`--max-concurrency` or batch size.
Set the host environment variable for *both* runs before launching the second.
Inspect the `limit` on active leases with `metaproc pool host-slots --json` to check the
limits actually used.
A `run-parallel` pool also records its host limit in its concurrency plan; the run-owned
pool under `run-process` does not own the outer scalar admission gate, so its plan alone
does not describe that gate.
The complete precedence table is in `metaproc help arch-runpool` under Host
Coordination.

Host admission is a local-backend mechanism.
Non-local backends skip it entirely, so two cloud-backed runs share nothing on the
operator host.

### Clearing Stuck Host Slots

A slot is reclaimed automatically once its owner and recorded child are proven dead.
After a reboot that holds for a slot whose owner ran in the host’s own PID namespace on
a machine with a machine id and a specific host name (not empty, `localhost` or
`(none)`). The full rule and its limits are in `metaproc help arch-runpool` under Host
Coordination. `metaproc pool host-slots` shows the slots that are never reclaimed
automatically:

- `unknown`: the owner cannot be proven dead.
  It ran on another host or machine, in another PID namespace (for example a container
  that has since restarted) or time namespace, or in an earlier boot that its record
  cannot prove: one in a container or a WSL2 distribution (any PID namespace but the
  host’s own, even when it comes back with the same namespace number), a generic host
  name such as `localhost`, a missing or changed machine id, or a platform without an
  exact boot-session id.
  A malformed PID is unknown too, and every slot is unknown to a reader whose `/proc`
  was mounted from another PID namespace.
- `unreadable`: the slot’s record cannot be read safely; `unreadable_detail` in the
  `--json` output says why.
  An empty slot directory, one that holds only an unfinished lease temp file, or a
  `lease.json` that is empty, not a JSON object, or without a token, is reclaimed
  automatically once it is 10 minutes old.
  Other cases (an I/O or permission error, a symlink, an unexpected entry) stay until
  removed.

To clear one, first make sure its owner and child are gone: check `owner_pid` and
`child_pid` on the host and in the container that recorded them.
Then stop every local launcher that uses the namespace, remove the slot directory, for
example `rm -r ~/.metaproc/runpool/host-slots/local-agents/slot-3`, and run
`metaproc pool host-slots` again.
Never remove a slot that is still `alive`.

Machines that share a slot directory must not share both a host name and a machine id.
Give machines cloned from one image their own `/etc/machine-id`
(`systemd-machine-id-setup`) or their own host names; otherwise each takes the other’s
live slots for leftovers of an earlier boot.
A container started in the host’s PID namespace (`--pid=host`) that reads its image’s
machine id counts as such a clone.

Hidden entries next to the slots (`.slot-N.stage-*`, `.slot-N.stale-*`,
`.slot-N.clean-*`, and `.slot-N.guard-*`) are pruned automatically after the retention
period, `max(300, acquire_timeout + 300)` seconds.
Three kinds stay:

- A `.guard-` file that cannot be read, or that is a JSON object in a format this
  version does not read, stops tombstone pruning for the namespace; the launcher logs a
  warning that names it.
  Delete it when no launcher is running.
- A valid `.guard-` file whose process cannot be proven dead (it ran on another host or
  in another PID namespace) keeps the tombstone it names, without a log line.
  Delete it once that process is gone.
- After an upgrade from a released version, a slot reclaimed from the old format leaves
  a `.slot-N.stale-<32 hex digits>` tombstone that is never pruned.
  Delete these when no launcher is running.

### Clearing Stuck Locks

Metaproc’s directory locks (listed under Directory Locks in
`metaproc help arch-file-io`) come from
[`xflock`](https://github.com/jlevy/xflock/tree/v0.1.1). A lock whose holder is proven
dead on this machine and PID namespace (or in an earlier boot on a verified local-only
filesystem in macOS or Linux’s initial PID namespace, when the token predates this boot
by at least 60 seconds) is reclaimed by the next process that waits for it.
One whose holder cannot be proven dead (on another host, on a preempted VM, in a
container or WSL2 distribution after a reboot or restart, on a network mount across a
reboot, or on a Linux SMB mount) is never reclaimed automatically: a waiter times out
with a message that names the holder’s PID, host, and token, which
`<lock>/owner-<token>.json` also records.
A timeout bounds one wait and never expires a lock.
The error’s `holder_state` says which case it is: `running` or `contended` means the
lock is busy, so retry later (on Linux SMB, `xflock` does not inspect the lock and
always reports `contended`); `unknown` means the holder could not be proven dead—it may
still be working elsewhere, such as a dispatch on another host that shares the lock
directory, so wait for it, or release the lock as below once you have confirmed that it
is gone; `dead` means it was proven dead but not reclaimed, which a retry usually fixes;
`invalid` is the last case below.

To release a stuck lock, take the holder’s token from the timeout message, or, without
one, read it once from `<lock>/owner-<token>.json` (on a Linux SMB mount, inspect the
lock on the server or after stopping waiting processes, never from a contending Linux
SMB client). Then make sure that the holder process that token names is gone on the host
the message names, and release the lock with that token—never with one read again at
release time. Run the release after leaving the lock’s directory (`cd / || exit 1`), and
pass the lock path and the token as shell arguments, never inside the Python code,
because whoever can write the lock’s directory chooses what `owner-<token>.json` holds
and can plant files beside it.
`env -u VIRTUAL_ENV -u CONDA_PREFIX` clears active-environment variables that `uv run`
would otherwise prefer over `--no-project`, `--no-config` keeps `uv` from reading a
`uv.toml` or `.python-version` from the working directory or its parents, `--no-build`
forbids building an sdist, `--python "$(command -v python3)"` pins the interpreter from
`PATH` rather than discovering a planted `.venv`, and `python -I` keeps Python from
importing modules from the working directory:

```bash
cd / || exit 1    # leave any shared lock directory before invoking uv or python
LOCK='<absolute lock path>'
TOKEN='<holder_token from the timeout message>'
# Without a timeout message, inspect host/pid and read the token once from "$LOCK"/owner-*.json before checking the holder:
# TOKEN=$(python3 -I -c 'import json, os, stat, sys; dfd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW); names = [n for n in os.listdir(dfd) if n.startswith("owner-") and n.endswith(".json")]; assert len(names) == 1, names; fd = os.open(names[0], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd); os.close(dfd); st = os.fstat(fd); assert stat.S_ISREG(st.st_mode) and st.st_size <= 4096; f = os.fdopen(fd, "rb"); raw = f.read(4097); f.close(); assert len(raw) <= 4096; d = json.loads(raw.decode("utf-8")); assert isinstance(d, dict); tok = d.get("token"); assert isinstance(tok, str) and f"owner-{tok}.json" == names[0]; print("host=%r pid=%r token=%r" % (d.get("host"), d.get("pid"), tok), file=sys.stderr); print(tok)' "$LOCK")
# Confirm that the holder this token names is gone, then:
env -u VIRTUAL_ENV -u CONDA_PREFIX uv run --no-config --no-project --no-build --python "$(command -v python3)" --with 'xflock==0.1.1' python -I -c \
  'import sys, xflock; print(xflock.release_xflock(sys.argv[1], token=sys.argv[2]))' \
  "$LOCK" "$TOKEN"
```

If `UV_EXCLUDE_NEWER` is exported in your shell while `xflock==0.1.1` is within its
14-day cool-off window, pass `--exclude-newer-package 'xflock=2026-12-27T21:32:00Z'` to
`uv run`. `True` means the lock is released.
`False` means the lock no longer holds that token, because it was released already or
changed hands since you took the token; nothing is changed, so look again.
If `ForeignEntriesLeftoverError` is raised, the lock has been released and the error
lists the foreign entries inside `<lock>` (such as `.DS_Store`) that must be removed
before the next acquisition.
Never `rm -r` a lock directory: a lock that changed hands after you looked belongs to a
live holder.

A lock that `xflock` reports as `invalid`—such as one holding foreign files without an
owner record, or `owner.json` / `lock_info.json` from an unreleased development build,
or a record written by a newer `xflock` format (in which case upgrade `xflock` instead
of deleting it)—has no releasable token and is never reclaimed.
For a confirmed leftover, stop every Metaproc process that uses the lock, then remove
`<lock>/` together with any `.<name>.locktmp/` beside it and any other development
leftovers listed under Directory Locks in `metaproc help arch-file-io`. See
[`xflock` Operator Recovery](https://github.com/jlevy/xflock/blob/v0.1.1/docs/xflock-reference.md#operator-recovery).

## Iterating on a Single Step

This is the routine “I edited one step, rerun the process and reuse everything else”
loop. The shape is always the same: rerun `run-process` with the **same `RUN_ID` and
`RUNS_DIR`** as the prior run.
The orchestrator decides what to reuse from fingerprints; you do not pass
`--from`/`--force` for the common case.

### Recipe

1. **Find the prior RUN_ID** if it is not already in your shell.
   Run dirs live under `RUNS_DIR/<RUN_ID>/`; the most recent is usually the target.
   `metaproc status` accepts either a run-dir path or a bare run-id.

2. **Preview what will rerun** before launching:

   ```bash
   uv run metaproc status <run-dir-or-run-id> --steps --stale-only
   ```

   Rows in `stale` or `invalidated` will rerun on the next launch; their descendants
   will rerun too even though they still show as `current` (see the cascade note below).

3. **Edit the step’s runbook** (or change inputs / adapter config covered by the step
   contract).

4. **Rerun with the same `RUN_ID`**. Upstream stays cached; the edited step and its
   descendants re-execute.

### When fingerprint reuse fires

Each completed step records a 16-character fingerprint covering the step’s contract (id,
declared inputs/outputs, adapter config) plus the bytes of any runbook file referenced
via `prompt_paths` or composite `uses`. On rerun against the same `RUN_ID`, the
orchestrator notices the fingerprint flip and:

1. Treats the edited step as not-completed even though its outputs still exist.
2. Renames downstream `status.yaml` files to `status.yaml.stale` so descendants
   re-execute too. The cascade is automatic; no `--from` or `--force` needed.
3. Leaves upstream steps cached as long as *their* runbooks are unchanged.

The cascade only fires when the recorded fingerprint disagrees with the current one.
Runs whose completion records carry no `recorded_step_hash` (legacy completions) are
kept as completed and are *not* re-executed.

Where the checkout sits is not part of a fingerprint.
A plan resolves a process’s `./` and `../` references to absolute paths, so a
composite’s `uses`, a step’s `prompt_paths`, and any resolved field that names a file
inside the checkout carry the checkout’s location.
The fingerprint counts each path inside the checkout relative to it (the nearest
directory above the process file that holds `.git`), and counts a path outside it, such
as a run directory, as it is.
So a resume can run from a fresh checkout of the same revision at another path and reuse
everything the run completed; an edit made in that checkout still re-runs the steps it
touches. Pass a value that names a file inside the checkout in the checkout the resume
runs from: a path into the old checkout is outside the new one, so a step whose resolved
fields carry it re-runs.
A process that is not inside a checkout has its paths counted as they are.

One class of runbook is deliberately outside the fingerprint: a file the run itself
produces, referenced through a dep that declares `produced_by`. A step may load a
runbook an earlier step generates, and that file does not exist yet when the plan is
built, so hashing its bytes would give the same step two different fingerprints — one at
planning and one at execution — and nothing could be compared against a recorded value.
Editing such a file by hand therefore does not re-run its consumer; changing the step
that *produces* it does, and the cascade carries that downstream.
Use `--from <step> --force` to re-run the consumer and its downstream after editing a
generated runbook in place.
`--from` alone only narrows the walk: a completed step it selects is still reused.

### Resuming a loop

Run `run-process` with the same run ID to resume a
[repeated step](metaproc-design.md#sequential-iterations).
Use `--only STEP` on that command to select the loop alone.
A standalone `run-step` cannot advance a loop.

The step’s `.state/tasks/<step>/repeat.yaml` records its original start time, successful
iteration count, last counted attempt ID and, at completion, the stop reason.
An absolute deadline is saved on first entry.
For a repeated composite, inspect the child steps under `<run>/<step>/` and resume the
parent run. Metaproc reuses successful work within the interrupted pass.
Before reusing a completed composite, Metaproc checks the child’s bound inputs and
compares its current plan with the one recorded for that pass.
An input bound with `on_change: new_run` still requires a new run if its value changes.
Editing a referenced child prompt reruns the loop and its downstream steps.
Select the entire composite when using `--only`. A decision’s optional `latest_start`
stops admission after the recorded time, including after an outage.
Supply an ISO timestamp with a UTC offset.
Numeric durations are invalid.
Files selected by `preserve_outputs` are copied into the configured run-relative
directories before the next pass.
If a run stops between counting a pass and starting the next one, resume verifies that
pass before it can advance.
If the result or its protected files are missing or changed, restore the validated files
and resume. The original cutoff still applies.
An interruption after a result was committed but before the checkpoint was saved counts
that result once on resume if its outputs still validate and the recorded stop signal
matches the current file.
An intermediate pass stays pending in the task view and its outputs remain unavailable
to dependents until the loop stops.
After a loop stops, status and resume both recheck the decision and the SHA-256 digests
of preserved outputs.
A changed decision or mismatched digest makes the result unavailable.
Restoring the original bytes restores eligibility for reuse.
If a normal resume replaces the loop result, previous consumers run again.
With `--only`, those consumers wait until the next run that selects them.
An explicit `--only <step> --force` still runs in isolation.
A failed iteration resumes at the same number while time remains.
Time spent paused counts against the duration.
After expiry a composite can still finish dependent code steps for an admitted pass.
If recovery requires a new root step or agent call, the loop fails.
A result from an earlier attempt could refer to files the failed attempt changed.
Inspect the attempt history before deciding how to recover.
A forced rerun or a changed loop definition starts a fresh loop.
If a composite’s collected inputs change, its child loops restart with the new inputs.
Use a version of Metaproc that supports `repeat` to inspect or resume a run containing
loops. Older runs and ordinary steps need no migration.

### When a collected input changes

A step that declares a `collect:` input is handed a fan-in document that the
orchestrator rebuilds from the collected mapped step’s per-item state just before the
step runs. Each time it hands a step these documents, it records one SHA-256 digest per
document in `.state/tasks/<step>/collected-inputs.yaml`: `outcomes_sha256`, of what the
document says happened (the upstream step, the totals, and each item’s key, state, and
success). On a later run against the same `RUN_ID`, before deciding whether the step is
complete, the orchestrator rebuilds the documents and compares `outcomes_sha256`. It
differs when an item changed state or appeared or disappeared, typically because a
resume finished items that had failed.
An item that fails again, even with a different error message, is not a change.
When the outcome digest differs, the orchestrator:

1. Treats the step as not completed, although its fingerprint is unchanged.
2. Renames the step’s and every downstream step’s `status.yaml` to `status.yaml.stale`,
   the same cascade a fingerprint change triggers, and prints
   `Step '<step>': collected input '<input>' from '<mapped step>' changed since the step last ran — invalidated: <steps>`.

The comparison is by content, never modification time.
Ordinary composites and mapped steps are re-entered on resume, and re-entering a
consumer rewrites its documents, so an unchanged resume reuses everything.
A fan-in document keeps each item’s full error, including the attempt log path it names
(`(traceback: <path>.log)` or `; log: <path>.log`), so a consumer reading a failure can
open its evidence. An item that fails again rewrites the document with its new attempt’s
log path and still does not re-run the consumer, because the digest covers outcomes, not
wording or paths.
A step with no `collected-inputs.yaml` is not invalidated by this rule.
A record that is present but does not read or validate, for example a corrupt one or one
written by a later Metaproc, counts as unreadable and therefore as changed, and the
resume prints the record it could not read beside its other decisions.
Backfilling failed items therefore needs no `--only <consumer> --force`: the resume
re-runs the consumer and its downstream.
A run started before the release that added this rule has no record at all, so
backfilling its failed items and resuming still reuses the consumer.
Run `--from <consumer> --force` once on such a run: it re-runs the consumer and its
downstream, and writes the record that later resumes compare.
`--only <consumer> --force` is not enough, because it records a fresh digest for the
consumer without re-running the downstream, so the next resume reuses downstream output
computed over the consumer’s old output.

When the consumer is a composite, this cascade also renames every per-task record inside
the consumer’s own child scopes (`<run>/<step>/`, or `<run>/<step>/<key>/` for each
mapped item), nested scopes included, whether or not the task reads the document: a
child step that fetches reference data and never opens the document re-runs too.
Downstream steps are re-entered rather than re-done, in both mapped shapes.
A downstream composite is invalidated at the parent level, as after a fingerprint
change, so each is re-entered and reuses its completed child steps.
A downstream mapped step that is not a composite (`mode: code`, whether handler or
command, `agent`, or `manual`) keeps its completed items’ records, because there the
per-item record is the work itself rather than a parent level over reusable children;
renaming it would re-fetch every finished item on every backfill.
Either way the step is re-entered and does work only for the items its new roster adds.
The trade is that an agent or manual item that keeps its key while the content behind it
changes is reused; `--from <step> --force` re-does those.
A mapped code item whose own bound fields or input files changed re-runs by the rule in
[the next section](#when-a-mapped-code-items-inputs-change).
A downstream step that itself collects a changed document is judged by its own digest
comparison when the walk reaches it.
An invalidated task stays invalidated until it runs again, including across an
interrupted run.

`metaproc status --steps` does not predict this invalidation, because the orchestrator
decides it at resume from per-item state.
The comparison runs only for steps the launch walks: a collector left out by `--only`,
`--from`, or `--skip`, or satisfied by a `metaproc override`, is not compared, and
`--force` re-runs the selected steps without comparing.
Four cases are outside the rule: a step that reads a mapped step’s outputs without
declaring `collect:`, a downstream composite whose completed child steps read changed
content through `with:` paths, a downstream mapped agent or manual step’s completed
items whose content changed under the same key, and the downstream of a composite whose
own child collector re-ran.
Use `--from <step> --force` for those.

### When a mapped code item’s inputs change

A step fingerprint covers the step’s contract, not the items it maps over, so an item
whose roster row or input file changes while its key stays the same would otherwise be
reused. A mapped `mode: code` step therefore records, in each completed item’s
`result.yaml`, an `item_inputs` block: `item_sha256`, a SHA-256 digest of the item’s
bound fields (`bind` plus `bind_fields`), and `inputs`, a SHA-256 digest of each
declared input file the item reads.
On a resume, a completed item is reused only while both still match.
An item whose fields or files differ re-runs, and the resume prints
`Step '<step>' item '<key>': <what changed> changed since it completed; re-running`; the
other items are reused.

The digests cover what an item reads itself.
They leave out the roster file the step maps over, so adding a row does not re-run the
other items; the step’s own declared outputs, which a handler that edits a file in place
both reads and writes; `collect:` documents, judged by the rule above; streams; and an
input that declares no path or whose path does not resolve for the item.
A missing input file is recorded as absent, so its appearance re-runs the item.
A directory input is recorded as a directory, not hashed, so a change inside it does not
re-run the item.
A bound field that names a path inside the checkout is recorded relative
to it, so a resume from a fresh checkout at another path still reuses unchanged items.
An item completed by a release before this rule has no `item_inputs` and keeps key-based
reuse until it runs again.
Agent and manual mapped steps do not record item digests.
`metaproc status --steps` does not predict these re-runs, because the orchestrator
decides them at resume from per-item state.

### When to reach for a flag

The fingerprint covers runbook bytes and the declared step contract.
It does **not** cover Python handler code.
Use a flag when the change is invisible to the fingerprint or you want to override its
decision:

| Situation | Flag |
| --- | --- |
| Pure runbook / prompt edit | none — rerun with same `RUN_ID` |
| Failed mapped items finished, feeding a `collect:` consumer | none — rerun with same `RUN_ID` |
| Edited a `mode: code` handler (fingerprint-blind) | `--from <step> --force` |
| Want to rerun only one step in isolation, ignore the cascade | `--only <step> --force` |
| Skip a step you know is fine, override caching | `--skip <step>` |
| Force a rerun the fingerprint thinks is unnecessary | `--force` |
| Re-do a downstream mapped step’s completed items after a collected input changed | `--from <step> --force` |
| Re-do a step that reads a changed variable at runtime or through `with:` | `--from <step> --force` |

Use `run-process --dry-run` or `metaproc deps <run>` to preview the cascade if you are
unsure what the next launch will execute.

A resume may change the launch config, except for an input the process binds
`on_change: new_run`: any `--var` value, including by adding or removing one or through
an edited input `default:`, the `--step-variant` set, `--variant`,
`--artifact-namespace`, the execution profiles the plan resolves, `--backend`, and the
Git commit it runs from.
Metaproc prints a `Resume changes <field>: <old> -> <new>` warning for each change,
where the field is `variables.<NAME>`, `step_variants.<STEP>`, `variant`,
`execution_profile`, `artifact_namespace`, `resolved_profiles`, `backend`, `git_sha`,
`default_models.<ADAPTER>` (the model an adapter’s root-process agent steps with no
`model:` resolve to, including known targets of moving aliases),
`profile_model_overrides.<PROFILE>` (the replacement model selected for a removed
profile), or `input_bindings.<NAME>` for a binding the resume adopts or releases.
It appends one `launch_config_change` event listing them to
`.logs/dispatch-config-changes.jsonl` and then rewrites those fields in
`run-config.yaml` to the values the resume ran with, so the file describes the latest
launch and the event log holds its history.
The event carries a `resolved_profiles` change in full; the warning names only the
profiles. What re-runs still follows fingerprints.
A run also records, once at creation, the adapter defaults its derived artifact
namespaces compare against (`namespace_default_models`), and a resume derives against
those, so a later release that changes an adapter default keeps the run’s namespace and
its completed steps; the resume warns what a new run would derive.
A run that recorded a built-in execution profile a later release removed is rebuilt from
that profile’s former definition, so `metaproc status` shows its plan and a resume warns
and continues; where the profile’s model is retired, the resume is refused with the
successor profile and the exact override to use.
If you select a replacement model and keep the recorded profile, `metaproc status` uses
that model to check completed steps.
A value substituted into a resolved field such as `env:` or an output path re-runs that
step and its downstream.
A step that binds the value through `with:`, or reads it at runtime, as a code handler
reads its `variables`, keeps its fingerprint and is reused with output computed over the
old value; `--from <step> --force` re-does it.

Four launch-config findings refuse the resume, each before anything is recorded:

- A corrupt `run-config.yaml`.
- A process name that differs from the recorded one, because every task record’s
  identity is `<process>/<RUN_ID>`. Resume under the recorded name, or start a new
  `RUN_ID`.
- A value other than the recorded one for an input the process binds
  `on_change: new_run`, because such an input holds one value for the life of the run:
  its task state, results, and summaries all describe the recorded value, which
  `.state/input-bindings.yaml` holds under the input’s logical name.
  The refusal names each changed input with its recorded and its new value.
  Resume with the recorded values, or start a new `RUN_ID` for the new ones.
  A renamed `param` alias is not a change.
  Removing the declaration is not a way out: a binding is released only at its recorded
  value, and the release, like the adoption of a binding on a run that predates it, is
  recorded as an `input_bindings.<NAME>` change.
  Read a process’s `inputs:` block to see which inputs it binds; a value that records
  how a run executed, such as the code revision it launched from, is recorded like any
  other change. `run-step` and `run-parallel` make the same check against the run they
  target before they touch task state, and a composite child scope holds its own
  bindings (`metaproc help design`, §9.8).
- A run directory that differs from the recorded one, because result records are
  anchored to the recorded directory.
  A moved run would re-run every step whose outputs sit under `{{run.dir}}`, since those
  paths are in its fingerprint, and write result records that the results projection
  cannot accept. Resume at the recorded directory, or start a new `RUN_ID`, which costs
  the same work without the inconsistency.
  The two canonical Filestore mount roots for `RUNS_DIR` normalize to one run directory,
  so resuming through either is neither refused nor recorded; any other path to the same
  files, a workstation mount included, is a different directory.

A resume that cannot append to `.logs/dispatch-config-changes.jsonl` also stops, with an
error naming that file, before any step runs; a `launch_config_change` event it cannot
append stops it before it rewrites `run-config.yaml`, because that event is the only
record of the values the resume replaces.
Nothing about the run changes when a resume stops this way: its config, its task state,
and its summaries (`operations-summary.md` and `resource-usage-summary.md`) stay as they
were.

### Worked example

```bash
# Initial run — every step executes.
uv run metaproc run-process workflows/research/research.process.md \
  --var RUNS_DIR=/absolute/path/to/runs \
  --var RUN_ID=demo

# Edit one referenced runbook.
$EDITOR workflows/research/analyze.runbook.md

# Optional: preview what will rerun.
uv run metaproc status /absolute/path/to/runs/demo --steps --stale-only

# Resume the same RUN_ID. Unchanged ancestors stay cached; the edited
# step and its descendants re-execute.
uv run metaproc run-process workflows/research/research.process.md \
  --var RUNS_DIR=/absolute/path/to/runs \
  --var RUN_ID=demo
```

## Adapters and Settings

Use `metaproc variants <process>` to list named execution profiles, their adapter,
capabilities, resource hints, and auth readiness.
`--variant <name>` remains the operator-compatible selector for an execution profile.
The `Notes` column is an operator hint for routine use; capability and auth columns are
the mechanical preflight signals.
If the process declares `process.defaults.default_execution_profile`, `run-process` uses
that profile when `--variant` is omitted.
Keep routine defaults in process frontmatter and use `--variant` for explicit operator
overrides or comparison runs.

```bash
uv run metaproc variants <process.process.md>
uv run metaproc run-process <process.process.md> \
  --var RUN_ID=<run-id>
uv run metaproc run-process <process.process.md> \
  --variant <execution-profile> \
  --adapter-config effort=high
```

`run-process --variant` selects `run.execution_profile`. `--artifact-namespace` selects
`run.artifact_namespace`; if omitted, it defaults to an authored
`ARTIFACT_NAMESPACE`/`VARIANT` process input when present, then to the selected
execution profile. `{{run.variant}}` is only a migration alias for
`{{run.artifact_namespace}}`.

`--step-variant STEP=PROFILE` overrides the profile of one top-level step of the
launched process that is not composite.
A composite step’s child process is planned with the run-level profile, or with the
composite step’s own authored `execution_profile:`, which then applies to its whole
subtree. Neither a composite step nor a step inside a child can be overridden from the
command line; launch validation refuses such an id and lists the steps that can be.
The run records its overrides in `run-config.yaml`. A resume without `--step-variant`
reuses them, a resume that passes a different set runs with it and records the change
the way it records a changed `--var`, and `metaproc status --steps` plans the recorded
overrides. A resume that passes any `--step-variant` replaces the whole recorded set, so
repeat every override you want to keep.
A run launched by v0.4.1, which applied overrides without recording them, has no
recorded set; a resume of one records the `--step-variant` set it passes from then on.

Preflight credentials before a live dispatch:

```bash
uv run metaproc variants <process.process.md>
uv run metaproc auth-check --live --variant <execution-profile>
```

### Compare execution profiles

Run each profile against the same inputs with its own run ID. If the process pins the
agent step to a profile, pass both `--variant` and `--step-variant` so the run label and
the actual model match.
For example, with `PROCESS_SPEC`, `MODEL_STEP`, and `RUNS_DIR` set, pass the same
process inputs to every invocation in this loop:

```bash
export GOOGLE_GENAI_USE_VERTEXAI=true GOOGLE_GENAI_USE_GCA=false
export GOOGLE_CLOUD_LOCATION=global GOOGLE_API_KEY= GEMINI_API_KEY=

pids=()
for profile in gemini-flash-36 gemini-flash-38 gemini-hydrogen gemini-neon gemini-argon gemini-carbon; do
  run_id=$(uv run python -c 'from metaproc.ids import new_timestamped_typed_id; print(new_timestamped_typed_id("run"))')
  uv run metaproc run-process "$PROCESS_SPEC" \
    --variant "$profile" --step-variant "$MODEL_STEP=$profile" \
    --var RUNS_DIR="$RUNS_DIR" --var RUN_ID="$run_id" &
  pids+=("$!")
done
failed=0
for pid in "${pids[@]}"; do
  wait "$pid" || failed=1
done
test "$failed" -eq 0
```

Each run writes its own outputs and records the selected profile in
`.state/run-config.yaml`. Review the output and billed model from each run before
comparing results. The Flash 3.6 profile pins `gemini-3.6-flash`. Google Vertex
restricted access for new and inactive projects on 2026-11-19. Existing active projects
retain access until 2027-01-28.
[Gemini 3.6 Flash availability](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-6-flash).

### Agent CLI Versions

Each adapter pins the CLI version it was tested against: Claude Code 2.1.325, Codex
0.166.0, Gemini CLI 0.66.0 and Pi 1.5.2 (the `PINNED_*_VERSION` constants in
`src/metaproc/adapters/`). At launch, `run-process` checks every adapter the launched
process’s own agent steps use against its pin and prints a drift banner when they
differ; drift does not stop the run.
A composite step’s child plan is built when the child runs, so an adapter used only
inside a child is checked then, not in the launch banner.
Gemini CLI older than 0.40.0 is refused, because the adapter passes `--skip-trust`,
which older releases reject.
A deployment image that installs a CLI must be rebuilt when its pin moves.
`METAPROC_SKIP_CLAUDE_VERSION_CHECK`, `METAPROC_SKIP_CODEX_VERSION_CHECK`,
`METAPROC_SKIP_GEMINI_VERSION_CHECK` and `METAPROC_SKIP_PI_VERSION_CHECK` bypass the
drift banner and, for Gemini, the minimum-version refusal as well; use them only where
the binary is never launched, such as CI or tests.

Metaproc keeps Gemini CLI on its static model resolution: the settings it writes for
every Gemini step set `experimental.dynamicModelConfiguration` to false, because the
dynamic path sends an explicit `gemini-3.1-pro-preview` as
`gemini-3.1-pro-preview-customtools` under API-key auth.
Under Vertex, API-key and gateway auth either path sends `gemini-3.5-flash` and
`gemini-3-flash` as `gemini-3.8-flash` and `gemini-3.1-flash-lite` as
`gemini-3.5-flash-lite`, so the catalog does not accept those IDs.
The same settings set thinking level `HIGH` for every chat model, including Gemini 4 and
3.6 Flash, which the CLI would otherwise run at the server default.
A step’s own `native_settings` override Metaproc’s, so a step or adapter config
transform must not turn the flag on or replace `modelConfigs.overrides`.

By default each Gemini launch reads those settings from a private Gemini home
(`native_settings_scope: user`) rather than the operator’s `~/.gemini`; authentication
then comes from the launch environment.
Gemini ranks a trusted working directory’s `.gemini/settings.json` above that home, so
the adapter refuses a launch whose working directory sets a setting Metaproc asserts to
another value; that directory must be operator-authored.
Gemini CLI 0.60.0 and later skip a system settings file that is not root-owned, so the
adapter never writes one and rejects `native_settings_scope: system`. A template for the
home, and what the home contains, are described under Isolated Native Settings in the
`credentials` topic.
The home is removed when the Metaproc process that created it exits normally, so run a
Gemini step alone with `metaproc run-step --wait`: a detached `run-step` exits at once
and takes the running agent’s home with it, while `run-process` and `run-parallel` stay
alive for the run. To keep global authentication, hooks and instructions instead, opt in
to `--adapter-config native_settings_scope=workspace` on a run whose Gemini steps each
set `working_directory` to their own run scope.
The adapter writes the merged native settings to that directory’s
`.gemini/settings.json`; the existing `--skip-trust` flag allows Gemini to load them.
It refuses a symlink, and an existing settings file that differs anywhere other than the
defaults Metaproc itself wrote there.
When only those defaults changed, as after an upgrade, it replaces them and logs a
warning naming the keys; it records the defaults it wrote in
`.gemini/.metaproc-settings.json` beside the file.
Workspace settings remain after the invocation so retries use the same bytes, and an
empty `.gemini/..metaproc-settings.lock.locktmp/` sidecar directory remains beside the
lock path for `xflock`.

Under the default scope each private home has its own Gemini project registry, so
launches do not share one.
Under `workspace` scope every launch shares the operator’s registry; to serialize local
agents while investigating its startup contention, set
`METAPROC_HOST_MAX_LOCAL_AGENTS=1` in the launcher environment.
This bounds agent admission across participating child pools and profiles; it does not
govern Gemini processes launched outside Metaproc or orchestrators without that
environment. It changes concurrency, not the model, prompt, timeout or retry policy.

To confirm which model actually served a profile:

```bash
uv run metaproc auth-check --live --variant <execution-profile> --assert-model <model>
```

The probe runs with the profile’s own adapter config, `native_settings` included, so a
profile that turns the flag on fails it.
A step’s own adapter config and a config transform apply only inside a run, where the
run’s terminal-result check still refuses a rewritten result.
For Gemini that assertion reads the terminal result event’s `stats.models` and counts
only the models whose entry billed tokens, because a request that failed is still listed
there, with zero. A request the CLI rewrote, or answered with a fallback after the
requested model failed, therefore fails the check, and so does a terminal event in which
no model billed. The pass and fail lines list each model that billed with its token
count. A run holds every Gemini step to the same rule and refuses a result in which the
requested model billed no tokens.
For the moving aliases `flash`, `flash-lite`, `pro` and `auto`, a run accepts the model
Gemini CLI 0.66.0 resolves the alias to (`flash`: `gemini-3.8-flash`; `flash-lite`:
`gemini-3.5-flash-lite`; `pro`: `gemini-3.1-pro-preview` or its `-customtools` variant;
`auto`: either Pro ID or `gemini-3.8-flash`); any other model is refused.

For the other adapters the assertion reads a model the CLI names for the call, not the
models that billed it:

- Claude Code: `system.init.model`, the model Claude Code resolved the request to.
  Its terminal `result.modelUsage` carries the models that billed, but the assertion
  does not read it yet.
- Pi: `message.model` on the first assistant `message_start` event.
- Codex: the model Codex requested, read from a legacy config preamble when one is
  printed, else from the `turn_context` of the thread’s session rollout, else the
  probe’s `-m`. Codex 0.166.0 reports no served model anywhere, so the check confirms
  the request, and the adapter’s refusal of unknown models is the first safeguard.

For Codex, `OPENAI_API_KEY` is an API-platform credential and uses API billing.
`codex exec` reads an API key only from `CODEX_API_KEY`, so when no stored Codex login
exists (no `auth.json` under a file-backed credential store) the adapter passes
`OPENAI_API_KEY` under that name; a stored ChatGPT login keeps precedence.
It does not consume the ChatGPT Pro Codex allowance.
To use the ChatGPT-plan Codex allowance, authenticate the CLI with `codex login`; for
remote workers, materialize that OAuth credential through the `codex-auth` Secret
Manager flow below.

For Codex OAuth credentials that need to be pre-authenticated for workers, use the
`codex-auth` surface:

```bash
uv run metaproc codex-auth show
uv run metaproc codex-auth push
```

`codex-auth push` requires `~/.codex/config.toml` to contain
`cli_auth_credentials_store = "file"` and `~/.codex/auth.json` to exist from a fresh
`codex login`. If a pooled OAuth Codex run is used, also check ambient-key conflicts:

```bash
uv run metaproc auth env <process.process.md>
```

An `OPENAI_API_KEY` in the shell or auto-loaded `.env` intentionally fails that pooled
OAuth check because it would override the scoped Codex credential.

## Local, Cloud, and Worker Execution

Local runs use the default local backend.
For compatible multi-VM fan-out, use `--backend gcp-worker --cloud` or the workflow’s
cloud-oriented wrapper options.
The bare `gcp-worker` backend is reserved for the inner Batch orchestrator leg.
A complete local-backend DAG may instead run as the one command in a `gcp run` Batch
task. That form keeps one host and is the current cloud placement for mapped composites;
the nested `run-process` remains the only DAG orchestrator.
Use command help for the current flag set:

```bash
uv run metaproc run-process --help
uv run metaproc gcp run --help
uv run metaproc gcp status --help
uv run metaproc gcp logs --help
uv run metaproc gcp scale --help
```

Operationally, a cloud run has the same run directory layout as a local run.
The orchestrator writes run-level state and per-step runner state.
Workers write worker-scoped state under `.state/workers/<worker-id>/` and worker-scoped
runpool events under `.logs/runpool/workers/<worker-id>/events.jsonl`.

## Credential Pools

Credential pools let fan-out steps lease labeled credentials instead of using one
ambient credential for every item.
Use the `auth` subcommands to inspect and maintain labels:

```bash
uv run metaproc auth status
uv run metaproc auth list --adapter claude-code-cli
uv run metaproc auth probe claude-code-cli <label>
uv run metaproc auth usage <run-dir>
uv run metaproc auth doctor --run-dir <run-dir>
```

Wire a run to a specific account pool with `run-process` auth flags:

```bash
uv run metaproc run-process <process.process.md> \
  --auth-account claude-code-cli \
  --auth-include-labels alt1 \
  --auth-include-labels alt2
```

Use `uv run metaproc run-process --help` for the full credential-pool flag set (the
underlying CLI flags are named `--auth-*`), including fallback and preflight behavior.

The configured pool applies to matching scalar and fan-out agent steps.
A step using a different adapter continues with that adapter’s ambient authentication
and emits a warning naming both adapters.
Treat that warning as evidence that the step is outside the pool, especially when
comparing pool usage with expected task counts.

With `--backend gcp-worker`, scalar agent steps execute on the orchestrator while
fan-out items execute on workers.
Both lease from the same configured label set, so a long scalar call can hold a label
that a worker is also waiting to acquire.
Size the label set for the combined orchestrator-and-worker demand and use `auth usage`
plus `pool events` to inspect contention.

## Monitoring Commands

| Question | Command |
| --- | --- |
| Is the run still alive? | `uv run metaproc status <run-dir-or-run-id>` |
| Is this run up to date with the current process? | `uv run metaproc status <run> --steps` |
| Which steps are stale or already invalidated? | `uv run metaproc status <run> --steps --stale-only` |
| Wait until the run finishes | `uv run metaproc wait <run-dir-or-run-id>` |
| What is happening in agent logs? | `uv run --frozen metaproc tail <attempt-log-dir> --once` (add `--summary` for a rollup) |
| What did the DAG do? | `uv run --frozen metaproc trace <run-dir> --tree` |
| Which spans have recorded errors? | `uv run --frozen metaproc trace <run-dir> --status error` |
| What is the evidence for one span? | `uv run --frozen metaproc trace <run-dir> --drill <span-id>` |
| How are trace failures grouped? | `uv run --frozen metaproc trace <run-dir> --health` |
| What did it cost? | `uv run --frozen metaproc trace <run-dir> --cost` |
| How did concurrency change? | `uv run metaproc pool concurrency-timeline <run-dir>` |
| What is the current pool state? | `uv run --frozen metaproc pool status <run-dir>` |
| What did the pool record? | `uv run metaproc pool events <run-dir>` |
| What did every run-owned and step pool record? | `uv run metaproc pool rollup <run-dir>` |
| What did the pressure sampler see? | `uv run metaproc pool health <run-dir>` |
| Who holds host admission slots right now? | `uv run metaproc pool host-slots` |
| What are throughput and resource totals? | `uv run metaproc stats <run-dir>` |
| Where did a finished run spend its time, per stage and per item? | `uv run --frozen metaproc operations summary <run-dir>` |
| How do several runs compare per item? | `uv run --frozen metaproc operations rollup <run-dir> <run-dir>...` |
| Which auth labels were used? | `uv run metaproc auth usage <run-dir>` |
| What is the cloud Batch state? | `uv run metaproc gcp status <run-id>` |
| What did cloud jobs log (console live view or Cloud Logging)? | `uv run --frozen metaproc gcp logs <run-id>` |
| Why did a cloud job fail before starting its console wrapper? | `uv run --frozen metaproc gcp logs <job> --cloud-logging --include-agent-logs` |
| What do the declared-output checks report? | `uv run --frozen metaproc validate <process.process.md> --step <step-id> --run-root <run-dir> --var KEY=value` |
| What does one artifact’s registered contract report? | `uv run --frozen metaproc softschema validate <artifact> --schema <contract-id>` |

For a live run, prefer `status`, `wait`, `tail`, `pool`, `auth usage`, `stats`, and
`gcp` commands over raw `tail`, `find`, Cloud Logging queries, or private parsers.
Direct inspection of a specific native log remains appropriate for
[agent debugging](#direct-agent-debugging).

Trace queries require an existing trace store.
To create or refresh one, run `uv run --frozen metaproc trace <run-dir> --extract`. This
writes into the run tree; use a review copy when an immutable receipt binds the
original, as described in [Operating Rules](#operating-rules).
The query describes the extracted snapshot, so compare it with live status before
declaring a running attempt failed.

### Checking Output Contracts

`metaproc validate` takes a process spec and a required `--step`; a run directory alone
is not a valid invocation.
Supply the spec’s required `--var KEY=value` inputs.
For a mapped step, also supply `--items item-a,item-b` and, when the item binding is not
declared by `for_each.bind`, `--each <binding>`. The command checks the selected items’
declared non-raw outputs, frontmatter formats, and registered contracts.
For a scalar step it checks declared output-path existence only.
It does not certify the whole run or establish that every validation layer ran.
Use `metaproc softschema validate <artifact> --schema <contract-id>` to inspect an
individual artifact’s registered contract result.

Read each validation layer separately from the overall verdict.
With the supported Softschema 0.9 releases, `structural` and `semantic` each report
`ok`, `execution`, `errors`, and `skipped_reason`, and `structural.engine` names the
structural evaluator type.
`execution: completed` means the evaluator returned a verdict; `not_run` means it never
started evaluating the payload, and `errored` means it started without returning a
verdict. A layer’s `ok` is an acceptance verdict only when execution completed.
A schema’s `status: enforced` declares policy and does not prove either evaluator ran.
Metaproc forwards the installed SoftSchema library’s layer records unchanged.
Retained reports without execution fields have unknown execution.
Preserve that absence of evidence or revalidate the artifact, and identify any new
result as a review-time check rather than evidence of what ran originally.

#### Built-in contract checks

Metaproc’s built-in contracts validate payloads with their bound Python models.
The models check types and declared invariants, including cross-field rules; each
model’s own extra-field and coercion policies apply.
The bindings retain `status: enforced` and do not bind an independent JSON Schema.

The model verdict is the `semantic` layer: `execution: completed`, `ok`, and `errors`
record acceptance or rejection, with no `skipped_reason`. The structural layer reports
`execution: not_run`, `skipped_reason: inferred_via_model`, and `ok: true` because it
did not run; its `engine: json_schema` label identifies the available engine, not an
invocation. The report includes the `document-enforcement-via-model-only` advisory in
`warnings`.

A valid result establishes acceptance by the Python model; it does not establish
independent structural validation or equivalent validation in another language.
A rejected model result remains invalid despite the unrun structural layer’s `ok: true`.
Do not change maturity metadata to imply a stronger guarantee.
Adding compiled schemas requires reviewing the accepted payloads and the models’
policies as a contract change.

### Steps section in `metaproc status`

`status` renders a per-step Steps table whenever it can rebuild the resolved plan from
`<run>/.state/run-config.yaml`. The table shows each step’s `StepState` plus its
`recorded → current` fingerprint:

- `current` — completed, fingerprint matches the current process definition.
- `stale` — completed, but the step’s runbook or contract changed since the last
  completion. Re-running against this RUN_ID will re-execute the step plus its
  downstream.
- `invalidated` — a prior `status.yaml` was renamed `.stale` by `--force`, the
  fingerprint cascade, or a changed collected input.
  The step will rerun.
  A `status.yaml.stale` counts only while no `status.yaml` exists beside it, so after
  the re-run completes the step reads `current` or `stale` by its new completion, and
  the leftover `.stale` file is only the record of the earlier invalidation.
- `missing` — never started, or started and failed without a recorded completion.
- `in_flight` — actively running.

Above the table, a one-line summary tells you whether anything needs attention:

- `Process: current` — every step is `current` or `missing`.
- `Process: stale (N steps need rerun)` — at least one step is `stale` or `invalidated`.
  `N` counts those two states (running steps are excluded — the orchestrator is already
  on them).

The top `Status:` label reports execution, while `Process:` reports definition
freshness. A terminal code-step failure therefore renders `Status: FAILED` with its
durable task error and does not render the potentially misleading `Process: current`
summary. Full JSON output exposes these facts as `process_execution_state` and
`process_error`; the projected `--steps` JSON surface remains
`{run_dir, process_state, steps}`.

Useful flags:

- `--steps` shows only the Steps table (skips the variant table, timing, system metrics,
  overrides, and auth pool sections).
  In JSON mode this also projects the payload down to `{run_dir, process_state, steps}`
  so scripts don’t have to pick through variant/timing/system noise.
- `--stale-only` filters the Steps table to rows that are already `stale`,
  `invalidated`, or `in_flight`. The same filter applies to JSON output.
  Note that this lists steps whose recorded state currently disagrees with the process
  definition; it does *not* project the cascade — descendants of a stale step will rerun
  on the next launch but only become `invalidated` once their `status.yaml` is renamed
  `.stale`. To preview the cascade, run `metaproc deps <run>` or invoke
  `run-process --dry-run`.

When `run-config.yaml` is missing, the spec has moved, or the plan no longer builds
under the captured params, the Steps section is omitted silently — the rest of
`metaproc status` still works because execution state comes directly from
`process-status.yaml`. `status --check` and `wait` treat a terminal process failure as
failed even when the process had no fan-out items.

### Reading Pool Health

Pressure has four levels: `normal`, `elevated`, `high`, and `critical`. The adaptive
controller takes the worse of memory headroom and swap growth.
Disk level is recorded for diagnosis and does not change concurrency.

Two memory signals do different jobs, and conflating them is the usual reading error:

- **Available memory is the budget.** It answers how much more work fits.
- **Swap growth rate is the degradation signal.** `swap_delta_gb_per_min` is a first
  difference between consecutive samples, classified against ratios of total RAM per
  minute into `swap_level`. Absolute swap use is logged for visibility but is
  deliberately not a trigger, because it stays high long after the pressure that caused
  it has passed.

`elevated` while items are still pending is the governor applying back-pressure.
It is correct behavior and not a fault to chase: the `elevated` branch holds the current
cap and changes nothing.
Reductions fire only at `high` and `critical`, and a ramp back up requires three
consecutive `normal` checks.
Nothing on this path fails or kills an item; memory pressure moves the cap, never the
work.

Two behaviors worth recognizing in the log.
Telemetry failure is treated as maximal pressure, so the pool drops to `min_concurrency`
rather than guessing.
And a per-launch descendant limit does kill, recorded with a `descendants_limit` reason,
which is a different mechanism from pressure and should not be read as one.

On macOS the swap term lags the condition it is meant to warn about, because the memory
compressor absorbs pressure before swap moves and compressor page count is not currently
read. So on macOS treat available memory as the working signal, meaning metaproc’s own
`available_pct`, which counts free, inactive, and purgeable pages, and not the raw
free-memory percentage the OS reports.
`kern.memorystatus_level` is sampled but deliberately never used as a budget, because it
counts other processes’ live working sets.
The accounting and its open gaps are in
[memory-accounting-reference.md](https://github.com/jlevy/metaproc/blob/main/docs/memory-accounting-reference.md).

### The Subprocess Count Is a Display Estimate

The `Procs: N agent subprocesses` line in `metaproc status` is produced by matching a
fixed name pattern against the `comm` column of a host-wide `ps`. Three consequences
follow, and all three are easy to misread as signal:

- It **undercounts trees.** Only a process whose own `comm` matches is counted, so an
  agent’s own children are invisible.
- It **overcounts across runs.** The `ps` call is host-wide and not filtered by run, so
  other runs on the same host, and the operator’s own interactive agent session, land in
  the count.
- It **reports zero on failure.** A timeout or an `OSError` yields zero, so “no
  subprocesses” and “measurement failed” are indistinguishable.

The RSS figure beside it sums resident memory across matched processes, which
double-counts pages shared across a fan-out.

None of this is what the governor reads.
The governor counts the launches it admitted itself, published as `active_count` in pool
status and pressure events, and measures per-launch tree size separately over the owned
process group. For a number to act on, use `metaproc pool status`, `pool health`, and
`pool events`. Suppress the display block with `--no-system`.

### A Green Run Is Not a Reviewed Run

`status --check completed` passes on a run that did no work.
With no per-item state directories on disk the variant list is empty, totals are zero,
and pending is zero, so the check reports that all items completed and exits `0`. A
terminal process failure is caught; emptiness is not.

Read counts, not the label:

- `metaproc status <run>` renders the per-variant table with Done, Fail, Pend, and Total
  columns. In `--format json` these are `variants[].counts` and `totals`.
- `--steps --format json` projects the payload down to
  `{run_dir, process_state, steps}`, dropping both `variants` and `totals`. It is the
  wrong surface for counting work.
- The `N/M items` figure in the Steps table appears only for fan-out steps, and its
  completed side folds in cached items, so a fully reused rerun and a fresh one look
  alike there. The per-item `status.yaml` records under `.state/tasks/<step>/<item>/`
  separate the two.

Cross-check volume against `metaproc stats <run-dir>` and
`metaproc pool rollup <run-dir>` before calling a run done.

### Reading the Operations Summary

Run finalization writes `operations-summary.md` at the run root, beside
`resource-usage-summary.md`, for completed, failed, cancelled, and timed-out runs alike.
A run can end without one: killed by a signal, interrupted between the resource and
operations finalizers, or with a fold that raised.
Once such a run is inactive, the next `metaproc status` on it writes the missing summary
with `trigger: status`, recovering its resource artifacts first if they are stale.
It writes one only when the file is absent.
Its frontmatter is `metaproc.operations:AgentOperationsSummary/v1`; the body renders the
same values. Point it at a run root: a top-level run, a batch root, or a child run of a
batch, in place or copied elsewhere.
A child run’s plans record their paths from the batch root and its own root plan names
that prefix, which is how the summary tells its scopes from a copied `.state` tree.
Tokens, meters and list cost come only from a run’s own `resource-usage-summary.md`,
which a child run does not have; the batch root’s summary holds them.

| Section | What it measures |
| --- | --- |
| Run | Elapsed as last recorded completion minus first start in the root `process-status.yaml`, the terminal state, item count, variant, and revisions from the run config |
| Setup and stages | Elapsed per top-level step and its share of run elapsed; setup is every top-level step that is not a mapped fan-out |
| Per item | For each item key of the mapped top-level steps: running time in each stage’s item scope, barrier wait from its completion in one stage to its start in the next stage it started, chain running time (the sum of stage running times), and chain span. Stages without an edge between them can overlap, and an item whose stages overlap has no barrier wait |
| Steps | Duration distribution per step type across every scope, with agent and code totals from each scope’s `run-plan.yaml`; a scope whose plan exists but cannot be read still counts and is listed |
| Parallelism | Peak and time-weighted mean running pooled tasks from the RunPool streams that started a pool or a process, and the share of health samples (or pressure checks, for a pool without a health stream) at the current cap and at the pool ceiling. Agent step admission streams are counted, not listed |
| Retries | Every `TaskAttemptRecord` found by schema token in every scope, by disposition and failure class, and by step within its process; retries are attempts beyond each task’s first, and a lost attempt without a class counts as `unclassified` |
| Agents | Transcript count, provider time and served models from each transcript’s terminal result, requested models, token totals and meter coverage from the resource summary, and tool-result lines at the 16 MiB cap |
| Resources | List cost, CPU, and peak RSS from the resource summary; swap peak, swap growth, and minimum free disk from RunPool health samples; run size on disk. A list cost that leaves out invocations of unpriced models reads `at least` and names those models |

A figure the evidence cannot establish is null, and its reason is in the section’s
`unavailable` map and in the body’s Unavailable Figures table.
Read it as unmeasured, never as zero.

For a run that finished before this summary existed, or to rebuild it:

```bash
uv run --frozen metaproc operations summary <run-dir>                 # print, write nothing
uv run --frozen metaproc operations summary <run-dir> --format yaml   # or json
uv run --frozen metaproc operations summary <run-dir> --write         # also write the file
uv run --frozen metaproc operations rollup <run-dir> <run-dir> \
  --target-min-minutes 10 --target-max-minutes 15
```

`summary` never runs resource recovery and writes no `.jsonl`, so it is safe on a run
whose resource projections must not change.
`rollup` prints one row per run: items, elapsed, setup, chain running p50, p90 and max
with the count under, within, and over the target, elapsed and list cost per item
(`at least` when the run used an unpriced model), peak and mean concurrency against the
ceiling, peak RSS, swap peak, and retries beside attempts that did not succeed.
It reads each run’s written summary and builds one in memory when the file is absent or
from another extractor version; pass `--recompute` to build every row from evidence.
A later `metaproc status` that re-finalizes resources does not rewrite the operations
summary; rebuild it with `--write` when the resource figures must match.

## Log Compression

Keep compression separate from live preflight and correctness validation.
The normal pattern is to let `run-process` surface its terminal status first, then run
compression as a cleanup track in another terminal or after the run is no longer
expected to resume. This prevents disk maintenance from hiding workflow failures or
delaying the operator’s first answer on whether the run itself worked.

Use these primitives for routine cleanup and retroactive disk reclamation:

```bash
uv run metaproc compact-logs <run-dir> --adapters pi,codex --min-size 131072
uv run metaproc gzip-text <run-dir>/.logs/tasks --include .jsonl,.log --min-size 131072
```

The compaction pass targets noisy adapter streams.
The gzip pass above intentionally points at `.logs/tasks`, where per-attempt files are
closed once the attempt exits.
Broader ad hoc sweeps can include runpool and tool logs, but only run them when you are
done resuming that run.

For old completed workflow text blobs, use an explicit artifact sweep rather than
changing the automatic log policy:

```bash
uv run metaproc gzip-text <old-run-dir>/artifacts \
  --include .html,.md \
  --min-size 262144
```

Metaproc readers treat `.jsonl.gz`, `.jsonl.zst`, `.log.gz`, and other compressed text
files as their logical uncompressed types, so compressed logs remain inspectable through
the normal status, tail, trace, and stats surfaces.
`gzip-text` writes gzip unless `--codec zstd` is passed; metabrowser currently renders
gzip artifacts transparently, not Zstandard ones.

## Stopping Runs

Use Metaproc stop surfaces instead of raw process kills.
Manual `kill <PID>` and `pkill -f ...` can leave stale orchestrator leases, active
credential leases, or child worker processes that the next resume has to untangle.

For local runs:

```bash
uv run metaproc kill <run-dir>
```

`metaproc kill` handles both local stop windows:

- if a fan-out pool has initialized, it writes the pool kill sentinel, signals the
  process group of each running worker subprocess, and sends `SIGTERM` to the pool
  process
- if the run is still in an early code or bundle stage before the first pool exists, it
  targets the same-host orchestrator lease owner and clears the lease after termination

Either way it signals only a process it can verify: the record (`runpool-status.yaml` or
the orchestrator lease) must name this host, machine, boot and PID and time namespaces,
and the process that now holds the PID must have started when the record says (a lease
written by v0.7.0 records no start and is signaled by PID). A PID that now names a newer
process, or that no process has any more, is reported as `already_exited` with nothing
signaled (a lease is then cleared, if it has a token).
A pool on another host or boot is refused with nothing signaled.
A process whose start cannot be verified is reported as `unverified_owner` with nothing
signaled; this includes every process named by a `runpool-status.yaml` from an earlier
release, which recorded no starts.
A process running as a different user from the owner of the record that names it is
reported as `foreign_owner` with nothing signaled.
A record that names a PID out of range for a process ID, or that cannot be parsed, is
refused with nothing signaled.
The command exits 1 when it left a process unsignaled for either reason, or when the
operating system refused a signal (`permission_denied`). On Linux it pins each verified
process with a pidfd and signals it through that pidfd, and on Linux 6.9 and later its
process group too. Older kernels signal the group by number after checking that the
pinned process is still alive, so a new group could take the number only if that process
was its group’s last member and exited in between.

Who may write a run directory decides what `metaproc kill` acts on.
Only the run’s owner, the user its orchestrator runs as, should be able to write the run
directory and its `.state/`. Whoever can rename entries in a directory on the path to
the run also decides which run the path names: in a directory that others can write and
that lacks the sticky bit, such as a shared runs directory, any of them can rename
another run into the name you give, so each directory on the path should be writable
only by its owner, or sticky.
On the way to the run directory, `metaproc kill` follows only symbolic links that root
or the user running it owns; it refuses a link that anyone else owns, since whoever owns
the link chooses which run it names, so name the run directory itself.
Inside the run, it refuses a `.state/`, status file or lease that is a symbolic link,
and, without `--force`, a status file or lease owned by a user other than the run
directory’s owner.
It clears a lease only through the `.state/` it opened, and refuses to
acquire `xflock` inside a `.state/` owned by another user (`lease_cleared: false` with
`lease_error`) so running as root on another user’s run never creates lock directories
in their tree.
Run as root on another user’s run, it then signals only processes that run
as that user.

Useful options:

- `--drain` stops new pool launches and lets active workers finish
- `--force` escalates to `SIGKILL`, and also signals an `unverified_owner` or
  `foreign_owner` and acts on records that another user wrote; check the processes and
  the records first. It never signals a PID that a newer process holds when the record
  has a start to compare, or a pool whose status names another host or boot.
  A status from an earlier release has neither, so check its PIDs before using
  `--force`. When the pool process is gone but its status, written on this host and
  boot, lists running workers, `--force` also stops those whose recorded start matches.
  With the pool gone nothing else vouches for the status, so a worker whose start was
  not recorded or cannot be read is left alone as `unverified_owner`
- `--variant <name>` limits a pool stop to matching worker labels
- `--format json` returns a machine-readable result.
  When the lease owner stopped but its lease could not be cleared, for example because
  the lease lock was not free, the result says `lease_cleared: false` and gives the
  reason, with the run’s own lock path, in `lease_error`

For cloud runs:

```bash
uv run metaproc gcp cancel <run-id>
```

After a stop, verify through Metaproc:

```bash
uv run metaproc status <run-dir> --format json
uv run metaproc pool status <run-dir>
```

`status` should report `is_active: false`. `pool status` may legitimately say no pool
status file exists if the run stopped before fan-out started.

### Spend Cap and Breaker Stops

A run launched with `--max-spend-usd X` stops itself.
A priced mapped step refuses to start when the spend already measured plus its worst
case exceeds the cap, and mapped composite and code steps stop starting items once the
measured spend reaches it; a step with `for_each.breaker` stops once too many of its
items fail. Running items finish either way, and the items not dispatched stay pending.

`metaproc status` shows such a run as `BUDGET-STOPPED` or `BREAKER-STOPPED`, not
`FAILED`, with a `Stopped:` line per step; `process-status.yaml` keeps `state: failed`
and adds a `stopped` record with the numbers.
The cap covers the run’s whole life and a resume keeps the recorded cap, so a
budget-stopped run resumed without a higher `--max-spend-usd` refuses again and names
the cap it needs. Fix whatever tripped a breaker before resuming.
The mechanism is described in
[metaproc-design.md](metaproc-design.md#spend-cap-and-dispatch-breaker).

## Runtime Layout

Operator-facing summary of where to look for a running or completed run.
For the full per-artifact reference (schema, lifecycle, writer, readers), see
[artifact-catalog.md](artifact-catalog.md).

Each scope root has two reserved runtime branches and any number of workflow artifact
branches:

```text
<scope-root>/
  .state/          harness state used for resume, adoption, and status
  .logs/           operational logs, source streams, captured output, derived JSONL
  <artifacts...>   workflow outputs declared by the process spec
```

New runs write `metaproc_layout: metaproc-run-layout/2` in `.state/run-config.yaml`.
Readers use that marker to choose the V2 layout and use exact legacy fallback paths only
for unmarked old runs.

### State Files

| Artifact | Current path | Meaning |
| --- | --- | --- |
| Run config | `<run>/.state/run-config.yaml` | Run identity, run directory, launch config, and layout marker; a resume that changes the launch config (variables, step variants, variant, execution profile, artifact namespace, resolved profiles, backend, `git_sha`, spend cap) rewrites it after recording the change, and every other field keeps its creation value; a resume from another run directory is refused instead |
| Run plan | `<scope>/.state/run-plan.yaml` | What this scope declared: step identity, shape, canonical mapped item keys, output ports, fingerprints |
| Input bindings | `<scope>/.state/input-bindings.yaml` | The inputs this scope binds `on_change: new_run`, by logical name, with the value each holds for the life of the scope; a launch that resolves another value is refused, and a binding the process adopts or releases is recorded as a launch-config change |
| Orchestrator lease | `<run>/.state/orchestrator-lease.yaml` | Owner and heartbeat for cross-host safety |
| Process status | `<run>/.state/process-status.yaml` | Aggregated DAG state for status display |
| Overrides | `<run>/.state/overrides.yaml` | Operator dependency overrides |
| Spend ledger | `<run>/.state/spend-ledger.yaml` | Present when the run has a spend cap: the cap and the list cost measured against it, carried across resumes |
| Step runner state | `<run>/.state/steps/<step_id>/` | Runpool status, scale state, dispatch manifest, claimed items |
| Worker runner state | `<run>/.state/workers/<worker-id>/` | Worker-scoped runpool status for cloud or worker fan-out |
| Task state | `<run>/.state/tasks/<step_id>/<item_key>/` | Current attempt, status, result, and manual acknowledgments |
| Scalar task state | `<run>/.state/tasks/<step_id>/` | State for non-fan-out steps with exactly one task |

### Log Files

| Artifact | Current path | Meaning |
| --- | --- | --- |
| Process events | `<run>/.logs/process-events.jsonl` | Run-level DAG lifecycle events |
| Dispatch config changes | `<run>/.logs/dispatch-config-changes.jsonl` | Append-only record of live dispatch config edits and of the launch-config changes each resume made |
| Step runpool events | `<run>/.logs/runpool/steps/<step_id>/events.jsonl` | Per-step fan-out runner events |
| Worker runpool events | `<run>/.logs/runpool/workers/<worker-id>/events.jsonl` | Worker-scoped runner events |
| Agent session logs | `<run>/.logs/tasks/<step_id>/<item_key>/*.jsonl` | Per-attempt adapter stream JSONL |
| Native CLI session records | `<run>/.logs/native/<step_id>[/<item_key>]/<session-stem>.<set-name>/` | Complete Codex rollout or Claude transcript set preserved from a pooled credential slot; absent when the CLI emitted no native record or preservation failed |
| Captured process output | `<run>/.logs/tasks/<step_id>/process_<attempt_id>.log` | Scalar code/subprocess stdout and stderr |
| Captured item output | `<run>/.logs/tasks/<step_id>/<item_key>/process_<attempt_id>.log` | Item-scoped code/subprocess stdout and stderr |
| Workflow tool logs | `<run>/.logs/tools/<tool-name>/invocations.jsonl` | Workflow-owned tool invocation streams |
| Workflow tool resource events | `<run>/.logs/tools/<tool-name>/resource-events.jsonl` | Typed `ResourceEvent` lines a tool writes; the resource rollup counts their usage and cost |
| Trace output | `<run>/.logs/derived/trace.jsonl` | Derived `TraceEvent/0.1` output from `metaproc trace --extract` |

Runpool event streams include `auth_lease_acquired` and `auth_outcome` when a pooled
credential is used.
An `auth_skipped` event with `pool_enabled: false` records an adapter
mismatch that used ambient authentication instead, so pool use can be audited without
scraping console output.

`tools/<tool-name>/` marks workflow ownership even though the file is operationally a
log. `derived/` marks extractor output; trace extractors should not treat it as source
input.

### Reading Accepted and Unaccepted Outputs

The browser’s run view splits a task’s recorded outputs into **accepted** and
**unaccepted**. Accepted means the artifact is safe to consume: the task succeeded, the
result belongs to the task’s latest attempt, the step fingerprint still matches
`run-plan.yaml`, the port is declared, and the file or directory is present locally.

An unaccepted output carries a reason, and the reason is the diagnosis:

| Reason | What to do |
| --- | --- |
| `task-not-successful`, `result-not-validated` | The step did not finish cleanly. Read the task’s status and logs. |
| `attempt-mismatch` | The artifact belongs to an earlier attempt. A later attempt superseded it; the current attempt’s result is what counts. |
| `step-mismatch` | The artifact is real but stale: the step definition changed after it was written. Rerun the step (§Iterating on a Single Step) or accept it as historical. |
| `legacy-unbound-result`, `legacy-unbound-step` | Written before attempt or fingerprint binding existed. Old run, not a fault. |
| `undeclared` | The step wrote a port its spec does not declare. Fix the spec’s `outputs`. |
| `external` | The recorded path lies outside the run tree, so it cannot be rebased onto this host. |
| `missing` | The recorded path is gone. The artifact tree was moved, cleaned, or partially copied. |
| `kind-mismatch` | A port declared `kind: file` is a directory on disk, or the reverse. |

A **coverage gap** is different from an unaccepted output: the gap means a task or child
scope the plan declared has no durable state at all, so nothing ran or the state was
lost. On a run still in progress, not-yet-started work appears here too.

None of this is an execution authority — it describes an existing run tree and never
decides what runs next.
For the full rule set see [metaproc-design.md](metaproc-design.md) §10.6 Consumable
Outputs.

## Trace Workflow

`metaproc trace --extract <run-dir>` reads source logs and writes
`.logs/derived/trace.jsonl`. The trace views read that derived file:

```bash
uv run metaproc trace --extract <run-dir>
uv run metaproc trace <run-dir> --table
uv run metaproc trace <run-dir> --tree
uv run metaproc trace <run-dir> --health
uv run metaproc trace <run-dir> --cost
```

Extraction from a parent run includes framework logs from nested composite scope roots.
Every span carries `scope.path`; `.` identifies the parent and paths such as
`research/AAPL` identify child scopes.
Nested span IDs and cross-source joins are scoped, so repeated child step and item names
do not collide. If a Gemini attempt finishes successfully after a failed tool call, the
tool remains an `error` span with `error.recovered: true` for diagnosis but does not
change the successful session or attempt status.

`pool rollup` follows the same composite-scope discovery rule.
It includes a scope’s run-owned root pool at `.` or its relative scope path, plus any
step-owned pools below that scope.

Re-run extraction after a run completes, after recovering old logs, or after changing an
extractor. Do not edit trace JSONL by hand; fix the source log or extractor and
regenerate it.

## Old Runs

Old run directories are not rewritten.
For unmarked runs, readers fall back to exact legacy paths such as
`.logs/steps/<step>/runpool-events.jsonl`, `.logs/worker-<id>/runpool-events.jsonl`,
`.state/worker-<id>/runpool-status.yaml`, `.logs/trace.jsonl`, and
`.logs/arena-tools.jsonl`. New runs should not write those paths.

If a current command cannot read an old run, fix the shared path helper or command
reader rather than adding a one-off parser.

## Design Sync

When runtime paths change, update these documents in the same PR:

- this operator reference
- [artifact-catalog.md](artifact-catalog.md)
- [conventions.md](conventions.md)
- [metaproc-design.md](metaproc-design.md)
- [arch-runpool.md](arch-runpool.md)
- [../README.md](https://github.com/jlevy/metaproc/blob/main/README.md)
- active specs that name source log paths
- workflow runbooks or process specs that pin tool-specific environment variables

The operator reference owns command sequences and current paths.
Design docs should explain the underlying contracts and link here for operator flows.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
