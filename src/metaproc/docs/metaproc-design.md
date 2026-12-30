---
title: Metaproc Design
description: "How Metaproc is built, in detail: the spec format, the resolved plan, runtime artifacts, resumability, the adapter contract, the plugin protocol, and the robustness subsystems. The second document to read, after the concepts doc."
author: metaproc team
status: Approved
---
# Metaproc Design

**Date:** 2026-03-23 (last updated 2026-12-30) **Status:** Approved

Also readable as `metaproc help design`.

Implementation reference for Metaproc, covering how the conceptual model defined in
[metaproc-concepts.md](metaproc-concepts.md) is realized in code: spec format, runtime
artifacts, CLI commands, adapter wire formats, plugin protocol, and robustness
subsystems. Companion architecture documents cover one subsystem each and ship alongside
this one: [arch-runpool.md](arch-runpool.md),
[arch-cloud-execution.md](arch-cloud-execution.md),
[arch-authentication.md](arch-authentication.md),
[arch-claude-code-harness.md](arch-claude-code-harness.md),
[arch-execution-model.md](arch-execution-model.md),
[arch-file-io-utilities.md](arch-file-io-utilities.md), and
[arch-testing.md](arch-testing.md).

Additional reference docs: [conventions.md](conventions.md) (naming rules),
[credential-setup.runbook.md](credential-setup.runbook.md) (auth), and
[artifact-catalog.md](artifact-catalog.md) (every runtime artifact).

Examples in this document use the fictitious `example_plugin` namespace to show where
consumer-owned processes, schemas, handlers, and artifacts belong.
Metaproc does not ship that package or its domain behavior.

## Reading Guide

Start from the task you are working on:

| You are… | Read |
| --- | --- |
| **authoring a process spec** | [Authored Process Model](#authored-process-model): the envelope, step modes, inputs and outputs, `for_each`, template resolution, and the [Step Fields Reference](#step-fields-reference) |
| **running or debugging a run** | [Runtime Model](#runtime-model) (what each artifact means), then [Resumability and Publication Semantics](#resumability-and-publication-semantics) (why a step did or did not re-run, and in [Consumable Outputs](#consumable-outputs) why an output was or was not accepted). [metaproc-operator-reference.md](metaproc-operator-reference.md) is the task-oriented version |
| **implementing an adapter** | [Adapter Contract](#adapter-contract), then [Robustness Subsystems](#robustness-subsystems) for failure classification, and [Usage and Cost Tracking](#usage-and-cost-tracking) for usage and cost attribution |
| **contributing to the framework** | [Implementation Inventory](#implementation-inventory) for the map, then [Resolved Plan Model](#resolved-plan-model) and [Process Orchestration (`run-process`)](#process-orchestration-run-process) for the execution path |
| **reviewing a design decision** | [Why the Plan Is Data](#why-the-plan-is-data), [Resumability and Publication Semantics](#resumability-and-publication-semantics), and [Candidate Source, Not Authoritative Completion State](#candidate-source-not-authoritative-completion-state) |

Subsystems with their own companion document (the run pool, cloud execution,
authentication, the Claude Code harness, file IO, the execution model, and testing) are
summarized here and specified in full there; where the two differ, the companion
document wins.

## Scope and Imported Concepts

Terminology and principles live in [metaproc-concepts.md](metaproc-concepts.md); read it
first for the definitions assumed below.

Imported invariants:

- **Files are the step boundary.** The harness/agent contract is defined by file
  artifacts at declared paths.
- **The harness owns orchestration and state.** Step selection, dispatch, status
  transitions, retry, resume, and publication are all framework code, never agent
  reasoning.
- **Agents own only in-step reasoning.** Whatever the agent does internally is its own
  business; the contract is the file artifacts at the boundary.
- **Completion is determined by validation and harness-owned state**, not by file
  presence alone.
- **Process definitions are first-class artifacts.** They can be read, validated, and
  improved by other processes (meta-circularity).
- **Step modes are `manual | agent | code | composite`.** The framework treats all four
  uniformly for state, validation, retry, and observation.
- **Items file is the framework term** for a list-typed dep that drives a fan-out step.
  Analysis-domain code uses *roster* as a synonym; the framework does not.
- **The orchestrator is deterministic Python code.** A coding agent as the top-level
  orchestrator would introduce non-determinism, context-window limits, and
  conversational drift into the control plane.
  The reliability rationale is in the concepts doc; the implementation consequence
  (`run-process` is framework code) is what matters here.

An operator (human or outer coding agent) invokes `metaproc run-process` to start the
loop. The outer coding agent is a convenient interface for translating intent into CLI
commands, but it is not part of the control plane.
The same `run-process` command works identically whether typed by a human, invoked by
Claude Code, or launched by a cron job.

### Execution Chain by Topology

The same process spec supports local and full-cloud topologies.
Full-cloud execution moves both the orchestrator and run pool into Batch; the operator
host is not part of the runtime path.
See [arch-cloud-execution.md](arch-cloud-execution.md) for the full topology table.

See [Process Orchestration (`run-process`)](#process-orchestration-run-process) for
orchestrator details and
[Cloud Execution Infrastructure](#cloud-execution-infrastructure) for cloud execution.

## Implementation Inventory

The framework spans three abstraction profiles defined in
[metaproc-concepts.md](metaproc-concepts.md): **core model**, **execution profile**, and
**application profile**. The conceptual definitions live there.
The inventory below lists the authored files, package subsystems, plugin layer, and
emitted runtime artifacts that realize each profile.
For the per-artifact reference (filename, format, schema, lifecycle, writer, readers),
see [artifact-catalog.md](artifact-catalog.md); for format-selection rules, see
[conventions.md §File Format Policy](conventions.md#file-format-policy).

### File and Subsystem Inventory

```text
Authored layer
--------------
<node>.process.md
runbook.md
progress.md / other items files (fan-out source)
templates/

Execution layer (metaproc CLI commands)
---------------------------------------
build_plan()
run-process (DAG orchestrator; primary user command)
run-step (single step execution)
run-parallel (fan-out pool execution; plumbing)
plan
deps
validate
check-headers
check-handlers
status / wait / pulse (run progress, completion blocking, and health pulse)
kill (pool or local orchestrator termination)
compact-logs / gzip-text
auth-check
auth setup / push / probe / status / list / enable / disable / check / rotate / prune / usage / doctor / quota / preflight / env  (labeled credential pool; see arch-authentication.md)
claude-auth push / show / rotate  (single-secret Claude credential in Secret Manager)
codex-auth push / show / rotate   (single-secret Codex credential in Secret Manager)
stats / write-usage / resource-report
operations summary / rollup
override / variants / env / softschema / structure-report / resources
liveness-watch / resume-daemon / run-manifest
pool status / events / host-slots / health / concurrency-timeline / rollup / override
gcp run / status / scale / logs / cancel / runs / resources / filestore / cleanup
tail / trace / compare / compare-matrix / compare-trace
tools list / rollup
searches list
probe-tool-use
help / skill

Top-level subpackages (src/metaproc/)
-------------------------------------
adapters/            harness CLI adapters (claude, codex, gemini, pi) and version checks
cloud/gcp/           GCP Batch orchestration, worker dispatch, and single-task placement
commands/            Typer CLI commands
config/              typed env registry (MetaprocEnv), model catalog, provider registry
data/                packaged execution profiles, Pi models catalog, pricing.md, JSON schemas
dispatch/            credential pool, slot coordinator, preflight guards, retry-later, payloads
docs/                shipped documentation served by `metaproc help`
engine/              core planning, validation, retry, resume, repeat, resource, and status logic
execution_model/     pure execution state model, reducer, projection, and trace verification
io/                  atomic file/state IO, frontmatter, leases, overrides, compression, digests
                     (cross-process directory locks via external `xflock` dependency)
logutil/             adapter log parsing, compaction, usage, resource events, tool failures/spans
metabrowser_plugin/  packaged Metabrowser plugin, Python sidekick, and vendored elkjs runtime
models/              Pydantic models for authored specs, plans, runtime state, viz, and resources
osutils/             cross-platform memory pressure, psutil sampling, resource context, ignore rules
plugins/             MetaprocPlugin protocol, in-memory registry, and entry-point discovery
runpool/             adaptive asyncio process pool, governors, host admission, process events
runtime/             code-handler resolution and runtime diagnostics
skill/               Agent Skill baseline, spec, composition, and installation
stats/               runpool and event-log statistical analysis and path-tally engine
trace/               unified multi-adapter trace extractors, linker, store, views, and quality checks
utils/               logging configuration and mtime caches
viz/                 pure Plan -> VizModel projection, layout, decorators, SVG/HTML renderers
(top-level modules: runtime_projection.py, structure_report.py, resource_docs.py, viz_loader.py)

Engine subsystems (engine/)
---------------------------
build_plan            resolve ProcessSpec -> Plan, merge defaults and execution profiles
code_handler          co-located Python handler loader with checkout-bounded sys.path
collected_inputs      fan-in outcome projection digests for resume invalidation
command_diagnostics   structured failure messages and aggregation-boundary cause summaries
condition             output condition predicate evaluation
dep_state             declared-dependency runtime inference, step and item-input fingerprinting
discovery             resume-safe fan-out item filtering
fan_in                typed FanInOutcomes manifest builder over expected rosters
graph                 DAG validation, cycle detection, topological sort, failure propagation, item chains
input_bindings        per-scope on_change: new_run binding comparison and persistence
input_validation      declared step input existence checks
item_runner           per-item fan-out and item-aligned chain scheduling with retry and dispatch gates
lane_expand           LaneMatrix expansion into ExecutionLanes
launch_validation     run-config identity, resume diffing, and launch refusal checks
operations_summary    AgentOperationsSummary folding, rendering (operations_render), and rollup (operations_rollup)
parse_dispatch        typed file parsing for declared deps/inputs
pathing               task state/log directory resolution and item-key validation
placeholders          unified {{...}} template variable resolution and validation
preflight             disk-space, batch-budget, GCP auth, and cloud dispatch preflight checks
process_scope         dep-ref parsing and process-relative path resolution
repeat                sequential loop state, deadline, fresh-output, and archive management
resource_*            finalization, hierarchy, reconciliation, rollup, sampling, snapshot, summary
retry                 error classification, failure classification, backoff, policy resolution
run_id                run identifier generation and validation
run_status            run status scanning, progress counts, timing, and check conditions
runtime               direct single-step runtime execution helpers
schema_conform        contract-directed scalar quoting for agent-written YAML
spend_cap             cumulative SpendLedger and pre-dispatch / in-run spend gates
validation            declared output validation, SoftSchema checks, and write-boundary checks
write_boundary        agent output-overlap and write-boundary enforcement
yaml_repair           unquoted-colon YAML frontmatter auto-repair

Cloud subsystems (cloud/gcp/)
-----------------------------
batch_backend           GCPBatchConfig and shared Batch API utilities
billing                 GCP Billing / cost helpers
container_bootstrap     bundled/sparse repository bootstrap and environment setup
dispatch_artifacts      staging and uploading dispatch payloads to GCS
gcp_credentials         service account credential management
gcp_run_console         file-console append stream and child process-group management
gcp_run_dispatch        submit a single command or local DAG via `gcp run`
gcp_run_entrypoint      container entrypoint for `gcp run` tasks
gcp_run_live            atomic ConsoleLiveSnapshot status updates in GCS
gcp_run_logs            bounded live console and Cloud Logging reader for `gcp logs`
orchestrator_dispatch   submit orchestrator as a GCP Batch job
orchestrator_entrypoint orchestrator container entrypoint
resolve_token           GCP access token via google.auth
secret_hydration        container-side Secret Manager hydration bindings
worker_dispatch         multi-VM item partitioning and dispatch
worker_entrypoint       unified container entrypoint for workers

Plugin layer
------------
plugin protocol and registry (13 registration hooks)
entry-point discovery (standard and workspace fallback)
domain SoftSchema contracts, envelopes, terminal statuses, process rules, viz decorators,
adapter/env transforms, resource-event and tool-profile sources, compare defaults,
bootstrap env, shell classifiers, and trace quality directives

Emitted runtime layer
---------------------
Operator-facing commands and current file paths are summarized in
`metaproc-operator-reference.md`; the framework contract those commands read is defined
below.
A run directory has three top-level branches:

{run_dir}/.state/            durable engine bookkeeping (needed for resume)
{run_dir}/.logs/             operational logs (not completion source of truth)
{run_dir}/<artifact-tree>/   user-templated artifact tree (no engine files mixed in)

Runtime terms in this layer:
  item: workflow data record or scalar supplied to a step
  task: harness-owned execution record for one step applied to one item
  attempt: one launch or retry within a task
  step runner: harness control plane that executes a step, especially a fan-out pool

Run-level state files (under {run_dir}/.state/):
  process-status.yaml
  run-config.yaml
  run-plan.yaml
  input-bindings.yaml
  orchestrator-lease.yaml
  overrides.yaml             (operator escape hatches via `metaproc override`)
  spend-ledger.yaml          (cumulative measured spend when --max-spend-usd is active)
  runpool-status.yaml        (run-owned RunPool status)
  scale-state.yaml           (run-owned adaptive controller state)
  scale-override.yaml        (operator concurrency overrides)
  pool-kill-requested.yaml   (kill sentinel)
  schemas/*.schema.yaml      (compiled SoftSchema files for generated reports)

Per-step state (fan-out pool bookkeeping):
  {run_dir}/.state/steps/{step_id}/runpool-status.yaml
  {run_dir}/.state/steps/{step_id}/scale-state.yaml
  {run_dir}/.state/steps/{step_id}/scale-override.yaml
  {run_dir}/.state/steps/{step_id}/dispatch-manifest.yaml            (cloud fan-out)
  {run_dir}/.state/steps/{step_id}/worker_payloads/step-<sha256>.json (cloud fan-out)
  {run_dir}/.state/steps/{step_id}/worker-<id>/claimed-items.yaml

Per-worker state (cloud fan-out):
  {run_dir}/.state/workers/<worker_id>/runpool-status.yaml

Per-task state (one runtime task per fan-out item, keyed by for_each.key):
  {run_dir}/.state/tasks/{step_id}/<item_key>/status.yaml
  {run_dir}/.state/tasks/{step_id}/<item_key>/attempt.yaml            (legacy latest-launch snapshot)
  {run_dir}/.state/tasks/{step_id}/<item_key>/attempts/<attempt_id>/attempt.yaml
  {run_dir}/.state/tasks/{step_id}/<item_key>/attempts/<attempt_id>/accepted-anomalies.yaml
  {run_dir}/.state/tasks/{step_id}/<item_key>/result.yaml
  {run_dir}/.state/tasks/{step_id}/<item_key>/manual-ack.yaml         (manual steps only)
  {run_dir}/.state/tasks/{step_id}/status.yaml                        (non-fan-out steps)
  {run_dir}/.state/tasks/{step_id}/repeat.yaml                        (repeated scalar steps)
  {run_dir}/.state/tasks/{step_id}/collected-inputs.yaml              (steps with collect: inputs)

Locks (under {run_dir}/.state/, self-contained persistent `xflock` containers):
  *.lock/ directories managed by `xflock` (idle containers keep only `.xflock-f02`; no sibling staging dirs)

Logs use producer and writer scope rather than mirroring every `.state/` branch:
  {run_dir}/.logs/process-events.jsonl
  {run_dir}/.logs/dispatch-config-changes.jsonl
  {run_dir}/.logs/resource-events.jsonl
  {run_dir}/.logs/runpool/events.jsonl
  {run_dir}/.logs/runpool/health.jsonl
  {run_dir}/.logs/runpool/steps/{step_id}/events.jsonl
  {run_dir}/.logs/runpool/steps/{step_id}/health.jsonl
  {run_dir}/.logs/runpool/workers/{worker_id}/events.jsonl
  {run_dir}/.logs/runpool/workers/{worker_id}/health.jsonl
  {run_dir}/.logs/tasks/{step_id}/<item_key>/*.jsonl
  {run_dir}/.logs/tasks/{step_id}/process_<attempt_id>.log
  {run_dir}/.logs/tasks/{step_id}/<item_key>/process_<attempt_id>.log
  {run_dir}/.logs/native/{step_id}/[<item_key>/]<session-stem>.<set-name>/**/*
  {run_dir}/.logs/tools/<tool-name>/invocations.jsonl
  {run_dir}/.logs/tools/<tool-name>/resource-events.jsonl
  {run_dir}/.logs/derived/trace.jsonl

Application profile (via plugins)
---------------------------------
domain-specific forms, frontmatter schemas, versioning, and quality rules
```

### Communication Model

Process nodes communicate through two patterns:

**Bottom-up** communication starts with observed problems:
1. A child node sees friction, ambiguity, or repeated failure
2. The child logs it in `process-issues.md`
3. The child decides whether it is local or needs escalation
4. If cross-boundary, the parent node reviews it and decides what to change

**Top-down** communication starts with governance or structural review:
1. The parent reviews child issues, runs, and blueprints
2. The parent identifies a child-level or cross-process change
3. The parent updates a child node’s process spec, runbooks, or templates
4. The child workflow runs under the new conventions

**When to escalate:** An issue moves upward when it affects multiple child processes,
ownership is unclear, local fixes would break system conventions, it suggests a missing
parent-level subprocess, or it keeps reappearing after local fixes.

**When to keep local:** The issue is clearly owned by one child workflow, the fix does
not affect other nodes, and the ambiguity is internal to that node.

## Authored Process Model

### Envelope Convention

Every frontmatter document uses a self-identifying top-level envelope and includes a
`schema` field inside that envelope carrying a contract token
(`<module>:<ClassName>/<version>`).

Framework-registered SoftSchema frontmatter envelopes (in `plugins/registry.py`):

- `process:` (`metaproc:ProcessSpec/0.1`)
- `progress:` (`metaproc:ProgressSpec/0.1`)
- `plan:` (`metaproc:Plan/0.4` through `metaproc:Plan/0.6`)
- `qa:` (`metaproc:QaReport/0.1` and `metaproc:QaReport/0.2`)
- `qa_summary:` (`metaproc:QaSummary/0.1`)
- `usage:` (`metaproc:UsageReport/0.2`)
- `resource_usage:` (`metaproc.resources:ResourceUsageSummary/v1`)
- `agent_operations:` (`metaproc.operations:AgentOperationsSummary/v1`)
- `structure_report:` (`metaproc:StructureReport/v1`)

The registry also registers three pure-YAML contracts for runtime and report records:
`run_plan:` (`metaproc:RunPlanSnapshot/0.1`), `input_bindings:`
(`metaproc:InputBindings/0.1`), and standalone `ResourcesDocument`
(`metaproc:ResourcesDocument/0.1`). Domain packages register additional envelope keys
(for example `prediction:`, `retro:`, `record:`).

Other runtime `.state/` files (`status.yaml`, `attempt.yaml`, `result.yaml`,
`manual-ack.yaml`, `process-status.yaml`, `run-config.yaml`, and similar harness-owned
state) are machine-internal records and do not use the frontmatter envelope convention.

### Core Process Shape

Every `*.process.md` file uses the same recursive authored shape.
There is no special public “root composite” schema.
A top-level lifecycle file and a leaf process file differ only in which `deps` they
declare and which step modes they use.

```yaml
---
process:
  name: example-workflow
  description: Analysis lifecycle — predict, retro, learn

  defaults:
    default_adapter: claude-code-cli
    adapters:
      claude-code-cli:
        type: claude-code-cli
        config:
          model: sonnet
          tools: [Read, Write, Edit, Bash, Grep, Glob]
          timeout_s: 900

  deps:
    predict_process:
      path: "process/predict/predict.process.md"
      as: path
    retro_process:
      path: "process/retro/retro.process.md"
      as: path
    learn_process:
      path: "process/learn/learn.process.md"
      as: path

  steps:
    - id: predict
      mode: composite
      uses: deps.predict_process
      with:
        event_date: "{{event_date}}"
        run_mode: "{{run_mode}}"
        form_version: "{{form_version}}"

    - id: retro
      mode: composite
      uses: deps.retro_process
      needs: [predict]
      with:
        date: "{{event_date}}"

    - id: learn
      mode: composite
      uses: deps.learn_process
      needs: [retro]
      with:
        scope: "{{scope}}"
        form_version: "{{form_version}}"
        new_version: "{{new_version}}"
---
```

Composite recursion is ordinary dispatch, not a separate execution system.
The child starts with the parent variable namespace and `with` overlays the bindings
that form the authored child interface; new processes should treat `with` as the public
boundary rather than relying on inherited variables.
Operator-supplied scalars are omitted in the example above for brevity.

### Step Modes

#### `mode: composite`

Delegates to another process declared under `deps:`. The dep’s path must end in
`.process.md`; the `uses:` reference is the only statement that the dep is a child
process.

Required fields:

- `uses` (`deps.<name>`)

Optional fields:

- `with`
- `needs`
- `for_each`
- `execution_profile`

A child process is planned with its parent scope’s execution profile: the launch
`--variant` at the root, inherited downward.
A composite step that declares `execution_profile:` runs its whole subtree on that
profile instead, and its scope answers `{{run.execution_profile}}` with it, as a run
launched with that `--variant` would.
An agent step’s own `execution_profile:` still wins for that step, anywhere in the
subtree. Every profile in the tree shares the root run’s RunPool.

With `for_each`, Metaproc maps one in-process child scope per item under
`<run>/<step>/<item-key>/`. The mapped parent task remains in
`<run>/.state/tasks/<step>/<item-key>/`; it completes only after the child process and
the mapped step’s declared outputs validate.
The child declares all outputs required for its own completion, and the parent
explicitly declares the subset published downstream.
Resume revalidates both boundaries before reusing a completed mapped item.
A child process’s `on_change: new_run` inputs are bound per child scope, after `with:`
resolution (see [`input-bindings.yaml`](#input-bindingsyaml)).

Mapped scopes share the root `RunExecutionContext`; they do not launch `run-process`,
acquire child orchestrator leases, or hold an executable-leaf permit while waiting
between child stages.
`for_each.max_concurrency` limits active structural scope evaluators, not executable
leaves. Child leaf retry policies remain available, while a whole-scope `for_each.retry`
is rejected. Mapped composites run on a single host and reject the `gcp-worker` backend.
To place a mapped composite on GCP, submit one Batch task with `gcp run` whose command
is `run-process --backend local`. The nested `run-process` remains the only DAG
orchestrator and retains the root execution context on that VM.

#### `mode: agent`

Runs an agent against declared inputs, outputs, prompt files, and adapter config.
Long procedure text lives in authored prompt files; the inline surface is reserved for
short bindings and per-invocation guidance.

#### `mode: code`

Runs a deterministic handler or command.
This is the target mode for the reliability ratchet—steps that start as `mode: agent`
harden to `mode: code` once the logic is well-understood and deterministic.

Required execution reference (exactly one):

- **`handler`:** A file path relative to the process spec’s directory with a `:function`
  suffix (for example, `scaffold_day.py:scaffold_day`). The engine loads the `.py` file
  via `importlib.util.spec_from_file_location` and calls the named function.
  While the file loads, `sys.path` starts with the handler’s directory, the process
  directory, and each enclosing directory that holds `pyproject.toml` or `.git`, nearest
  first, up to the checkout root (the nearest directory holding `.git`). A checkout
  nested inside another, such as a linked worktree, imports only its own code.
  This keeps handlers co-located with runbooks and process specs so they travel together
  when process directories are moved or shared across codebases.
- **`command`:** A shell command string, executed as a subprocess.

Handler signature:
`def handler(context: StepContext, step_config: ProcessStep) -> None`. `StepContext` is
a `dict[str, str]` subclass containing resolved input variables (the same resolution as
`mode: agent`). Long-running handlers should call `context.cancel_requested()` at safe
checkpoints and return when it becomes true.
The handler writes outputs directly; the engine records `.state/` completion markers.
If the handler raises, the step fails with the same state recording as a failed agent
step.

`context.attempt` is the task’s attempt number, counted across launches, and
`context.item_key` is the fan-out item’s key (`None` for a scalar step).
A handler that calls a model API reports each call with
`context.record_usage(provider=, product=, model=, input_tokens=, output_tokens=, ...)`,
which takes optional `cache_read_tokens`, `list_cost_usd`, `actual_cost_usd`,
`api_requests`, `retries`, `cache_hit`, and `request_id`. Each call appends one
`UsageEvent` with source kind `code_handler` to the run’s `.logs/resource-events.jsonl`
under the step and item, so the run’s resource summary counts its tokens and cost;
without `list_cost_usd`, the list cost is estimated from the bundled pricing table, and
an unpriced model stays unmeasured.
`input_tokens` excludes `cache_read_tokens`, so a provider that reports cached tokens
inside its prompt count needs them subtracted.
Outside a run, `record_usage` does nothing.
A mapped code step with a declared `for_each.retry` re-attempts an item whose handler
failed with a rate limit, a per-minute quota, a 5xx, a timeout, or a connection reset.
Every mapped code step records each completed item’s input digests in `result.yaml` as
`item_inputs`, so a resume re-runs an item whose bound fields or input files changed
under the same key. The operator reference documents both rules.

`mode: code` supports `for_each`. Each item is one invocation with its own resolved
context, so per-item state, logs, and artifacts address the item rather than the step,
and one item failing does not cancel its siblings: every item is awaited and the step
succeeds only if all of them did.
Item discovery is the same execution-time items-file read the agent path uses; nothing
else is shared, because adapters, variants, and auth pools have no meaning for a
handler.

Handlers run off the event loop.
A handler is a synchronous callable, and calling it inline would pin the loop for its
whole duration, which serializes every sibling item of a fan-out no matter how the
dispatcher gathers them.
Handlers therefore need not be thread-safe against themselves, but a fan-out runs
several concurrently, so a handler sharing mutable process state across items must guard
it. Command-backed code steps use the same run-owned executor and concurrency gates.
Their subprocesses share the process directory, so an authored command that mutates
shared repository state, lockfiles, or undeclared files must provide its own
synchronization or write only to per-item paths.

Dry-run mode prints the handler path (or command) and resolved inputs instead of
executing.

#### `mode: manual`

Represents a human-performed step with explicit inputs, outputs, and completion
acknowledgment. The runtime does not silently skip manual steps.
A manual step is complete only after an operator acknowledgment artifact is written
under `.state/` with timestamp and operator identity.

Used for:

- approval gates
- release activation
- exception handling
- process change review

### Inputs and Outputs

The authored model is file-first.
Every durable dependency and artifact reference is declared, typed, and named explicitly
before execution; the engine never infers file roles from filename patterns.
Process-level dependencies live under `deps:`. Process-level operator bindings live
under `inputs:` with `param:` aliases.
Step-local consumers still declare `inputs:` and `outputs:` because those are the
binding points inside the DAG.

Core declaration fields:

| Field | Purpose |
| --- | --- |
| `path` | Filesystem location. Supports `{{run.dir}}`, `{{run.parent_dir}}`, and process-relative source-tree paths. |
| `as` | Closed value type: `string`, `path`, `list<T>`, or `map<K,V>`. |
| `parse` | Optional parse config when the file content is materialized into a value. |
| `produced_by` | Explicit producer ref when the file is written by a step in the same graph. |
| `contract` | Contract ID the artifact must validate against, as `namespace:Name/vN`. Checked at the step boundary whatever the format: a `frontmatter-md` output validates its frontmatter, any other its document root. Also accepts `schema` as an input alias. |
| `on_invalid` | What it costs when this output fails its contract, keyed by invariant, contract ID, or failure kind, most-specific-first: `fail`, `retry`, or `fail_run`. Governs the output that declares it and no other. |

**A contract ID is not a schema path.** The two are easy to conflate because both are
called schemas in casual use, and keeping them apart is what makes the boundary check
work:

- A **contract ID** is an identity, such as `example:Record/v1`. It resolves through the
  plugin registry to a Pydantic model, and that model is what validates the document.
  This is what an output declares and what a document’s `softschema.contract` names.
- A **schema document** is a generated JSON Schema file.
  It is compiled *from* the model with `softschema compile`, committed for portability
  and inspection, and kept honest by a drift check.
  A document may point at one through `softschema.schema`, and nothing about validation
  depends on that pointer: an artifact validates identically whether the path is right,
  wrong, or absent, because the contract ID is what does the resolving.

So the Pydantic model is the authority, the contract ID is how it is named, and the
schema document is a derived artifact.
Writing a new contract means writing a model and registering it, not authoring a schema
file by hand.

Closed value types:

| Value type | Meaning |
| --- | --- |
| `string` | Scalar string value |
| `path` | Opaque path passed to a step or child process |
| `list<T>` | Ordered sequence parsed from a file or materialized by a handler |
| `map<K,V>` | Structured mapping parsed from a file or emitted by a handler |

Sources of values:

- operator-supplied bindings
- process-relative authored files in the source tree
- files produced earlier in the same run
- child process specs referenced by composite steps

A process-level input under `inputs:` also takes these fields:

| Field | Purpose |
| --- | --- |
| `param` | Operator-facing name, set with `--var NAME=value`. Resolution writes the value under both this name and the input’s logical name. |
| `required` | Whether launch validation refuses a run that leaves a `param`-backed input unset. Defaults to `true`. |
| `default` | Literal value for an optional, `param`-backed input the operator leaves unset. |
| `on_change` | What a later launch that resolves a different value does. `record`, the default, records the change and continues. `new_run` binds the input to one value for the life of the scope that resolves it and refuses a launch that resolves another (see [`input-bindings.yaml`](#input-bindingsyaml)); it needs a `param`-backed input. |

`run-config.yaml` records the launch config: every resolved input, under both its
logical name and its `param` alias; the `--step-variant` overrides; the variant,
execution profile, and artifact namespace; the execution profiles the plan’s steps
resolve to, each with its adapter and configuration (`resolved_profiles`); the backend;
and the `git_sha` of the checkout the launch ran from.
A resume may change any of them, other than an input the process binds
`on_change: new_run` (below), including by adding or removing an input or through an
edited `default:`. The resume logs each change at INFO and warns the operator once per
change as `Resume changes <field>: <old> -> <new>`, where the field is
`variables.<NAME>`, `step_variants.<STEP>`, `variant`, `execution_profile`,
`artifact_namespace`, `resolved_profiles`, `backend`, `git_sha`, or, for a binding the
resume adopts or releases, `input_bindings.<NAME>`, and `<unset>` stands for an absent
side. The warning names only the profiles of a `resolved_profiles` change.
It appends one `launch_config_change` event listing the changes to
`.logs/dispatch-config-changes.jsonl` as `changes: [{field, diff}]`, each diff the flat
`{old, new}` pair that the `max_concurrency` change of a `dispatch_config_change` event
uses (that event’s `auth` diff is keyed by subfield instead); a `resolved_profiles` diff
carries both profile lists in full, as JSON. A log the resume cannot append to refuses
the resume with an error naming it, and nothing about the run changes: not its config,
its task state, or its summaries.
It then rewrites those fields in `run-config.yaml` to the values the resume ran with, so
every reader of the config, `metaproc status` and the operations summary included, sees
the run as it now executes, and the next resume compares against them.
Every other field keeps its creation value, among them the process name, the process
spec path, the run ID and run directory, the creation time, the `auth:` and
`concurrency:` blocks, and the resource snapshot the terminal finalizer reads.
A resume that changes nothing writes no event and rewrites nothing.

Validation refuses a resume on four findings, each before anything is recorded or
written:

- A process name that differs from the recorded one.
  Every task record’s identity is `<process>/<RUN_ID>`, and a renamed process cannot own
  the existing task state.
- A run directory that differs from the recorded one.
  Result records are anchored to it: the results projection rebases a recorded result
  path only from the recorded directory ([Consumable Outputs](#consumable-outputs), gate
  8). Resuming a moved run would re-run every step whose outputs sit under
  `{{run.dir}}`, since those paths are in its fingerprint, and write result records the
  projection cannot accept.
  A new `RUN_ID` costs the same work without the inconsistency.
  The two cloud Filestore mount roots for `RUNS_DIR` normalize to one run directory, so
  resuming through either is neither refused nor recorded.
- A value other than the recorded one for an input the process binds
  `on_change: new_run`. Such an input holds one value for the life of the scope that
  binds it, because the scope’s task state, results, and summaries all describe that
  value. `run-process` records the root scope’s bound inputs in `input-bindings.yaml`
  when it creates the run (see [`input-bindings.yaml`](#input-bindingsyaml)), under each
  input’s logical name, and every later entry compares against that record before it
  writes anything. A launch that resolves another value is refused, whether or not the
  process still declares the input `new_run`; a binding is released only at its recorded
  value. The comparison is by logical name after alias resolution, so a renamed `param`
  alias changes nothing.
  Leave the default, `record`, for a value that records how a run executed, such as the
  code revision that launched it.
  The same check holds at every other entry into a scope: `run-step` and `run-parallel`
  compare against the record of the scope their run directory resolves to before they
  touch task state, and a composite child scope binds its own `new_run` inputs, after
  `with:` resolution, and is held to them each time the orchestrator prepares it.
- A corrupt `run-config.yaml`: one that does not read as a YAML mapping, or whose
  `variables` is not a mapping of strings to strings.
  A corrupt `input-bindings.yaml` refuses the same way.

The first three refusals name the recorded and the current value and the two ways out:
resume under the recorded name, at the recorded directory, or with the recorded bound
values, or start a new `RUN_ID`.

Recording a change does not decide what re-runs; step fingerprints do (see
[Reuse Key Inputs](#reuse-key-inputs)). A value substituted into a resolved field, such
as `env:` or an output path, changes the fingerprint, and that step re-runs with its
downstream on the next resume.
A value bound through a step’s `with:` stays a template in the resolved plan, and a
value a code handler reads at runtime from its `variables` never enters the plan, so
changing either leaves the fingerprint unchanged.
Such a step is reused with output computed over the old value until
`--from <step> --force` re-does it.

Scopes are explicit:

- framework-owned names live under `run.*` and `step.*`
- domain-authored identifiers stay bare lowercase
- item-scope bindings enter through `for_each.bind` and `bind_fields`

The harness rejects raw path duplication when a named ref or dep exists.
The point of the model is to eliminate prompt-only contracts and implicit repo reads.

### `prompt_paths`

`prompt_paths` is the ordered list of authored prompt files for an agent step.
Each file is loaded and inlined into the composed prompt.

Typical entries:

- primary runbook
- template file
- supporting context doc
- style guide or domain reference

Runtime prompt composition uses a structured envelope:

```xml
<prompt-file path="process/predict/predict-item.runbook.md">
...
</prompt-file>
```

The harness inlines every declared file, not only the first entry.

### `for_each`

Fan-out is a single structured field.
The items-file source must be declared explicitly and must produce a list-typed value
(`list<map_item>`).

```yaml
deps:
  items:
    path: "{{run.dir}}/predict/items.md"
    as: list<map<string, string>>
    parse: {format: frontmatter-md, extract: items}

steps:
  - id: predict-item
    inputs:
      items: deps.items
    for_each:
      over: deps.items
      bind: item
      bind_fields: [item, category, event_date, cutoff_date]
      batch_size: 10
      retry:
        max_retries: 2
        initial_backoff_s: 10
        backoff_multiplier: 2.0
        max_backoff_s: 120
```

The framework owns fan-out mechanics generically; domains only provide typed items-file
documents and item fields.

### `prompt_prefix`

Steps may include an optional `prompt_prefix` field: a template string that the harness
resolves and prepends to the agent prompt alongside `prompt_paths`. It is for short
invocation-specific bindings, not long procedure text.

```yaml
prompt_prefix: |
  Follow the runbook: {{step.prompt_path}}
  item={{item}} event_date={{event_date}} cutoff_date={{cutoff_date}}
```

The harness composes the agent invocation from:

1. resolved `prompt_prefix` template (if present)
2. loaded `prompt_paths` files
3. resolved parameter bindings from `with:` and `for_each`

Large inline blocks are a smell.
The lint rule is advisory, but anything much longer than 20 lines belongs in a prompt
file.

### `with`

`with` is explicit parameter binding.

Primary use: bind named child-process inputs for `mode: composite`. It is the authored
child interface, and new processes should not depend on undeclared parent values.
The runtime starts a child with the parent variable namespace and overlays `with` on
top. Leaf steps may also use `with` to rename or document bindings, but the primary
contract is at child-process boundaries.

### Process Defaults

The core process shape stays small.
Versioned domain files, templates, and manifests are declared as dependencies, not in a
schema escape hatch.
Process defaults are for execution policy only: adapters, retry defaults, reuse policy,
and similar harness-owned settings.

### Inheritance and Override Rules

Steps inherit from the process `defaults` block.
Per-step fields override defaults.

Rules:

- scalar fields on a step override the corresponding default
- list fields (such as `tools`) **replace**, they do not merge; to add a tool to the
  default set, the step must redeclare the full list
- with an execution profile selected, adapter config starts from that profile; explicit
  step adapter config overrides it, followed by the step’s `timeout_s` and CLI config
  overrides (legacy `defaults.adapters` maps do not merge into an execution profile)
- without an execution profile, `adapter` on a step **merges** with the selected
  process-default adapter config
- `with` does not “inherit everything”; it is the explicit binding surface for that step

Claude, Gemini, and Codex accept `adapter.config.working_directory` as the subprocess
working directory. Runtime placeholders such as `{{run.dir}}` resolve at launch.
Selecting a working directory does not restrict filesystem access.

### Template Variable Resolution

Template variables use one resolver path for plan building, runtime dispatch, and code
handlers. There is no second ad hoc resolver for special cases.

Reserved namespaces:

- `run.*`
- `step.*`

Closed framework-built-in set:

| Variable | Meaning |
| --- | --- |
| `{{run.id}}` | Framework-managed run identifier |
| `{{run.dir}}` | Absolute output root for the current run |
| `{{run.parent_dir}}` | Parent directory containing runs |
| `{{run.execution_profile}}` | Active execution profile selected for the scope |
| `{{run.artifact_namespace}}` | Active artifact namespace for output grouping |
| `{{run.variant}}` | Alias for `{{run.artifact_namespace}}` (active adapter/model variant) |
| `{{step.prompt_path}}` | Current prompt file being inlined |
| `{{step.prompt_paths}}` | Ordered prompt file set for the current step |
| `{{step.outputs_list}}` | Comma-joined resolved output paths for the current step |
| `{{step.iteration}}` | 1-based decimal iteration number for `repeat` steps |

Everything else is domain-authored and stays bare lowercase.
Unknown dotted prefixes are errors.
Unknown members under `run.*` or `step.*` are also errors.

If a value originates from the environment, the harness imports it into explicit runtime
context before template resolution.
The authored surface does not rely on implicit env fallback behavior.
Unresolved placeholders are hard errors except for item-scope fields deferred until
fan-out dispatch and `{{step.iteration}}` on `repeat` steps.

### Step Fields Reference

| Field | Applies to | Purpose |
| --- | --- | --- |
| `id` | all | unique step identifier within the process |
| `mode` | all | `agent`, `code`, `manual`, or `composite` |
| `needs` | all | step IDs that must complete before this step |
| `description` | all | human-readable step summary |
| `with` | all | explicit bindings, especially at child-process boundaries |
| `uses` | composite | `deps.<name>` reference to a child process |
| `prompt_paths` | agent | ordered prompt and runbook files |
| `prompt_prefix` | agent | optional inline prompt template |
| `handler` | code | file-relative Python callable (`file.py:function`) |
| `command` | code | shell command string (subprocess) |
| `for_each` | agent, code, composite | items-file-driven fan-out declaration |
| `repeat` | scalar agent, code, composite | [Sequential Iterations](#sequential-iterations) bounded by count, duration, or deadline |
| `inputs` | all | declared input artifact contracts |
| `outputs` | all | declared output artifact contracts |
| `output_root` | agent, code, manual | per-step output root override |
| `sources` | all | optional IDs of `ProcessSpec.sources` ingested directly by this step (lineage and visualization metadata; excluded from step fingerprint) |
| `combines` | all | optional concise description of how this step merges, joins, or reconciles upstream inputs and data sources (excluded from step fingerprint) |
| `adapter` | agent, code | override default adapter config |
| `variant` | all | explicit variant override; decouples the artifact-namespace directory (`{{run.variant}}` in output paths) from the adapter/model that `--variant` selects for execution |
| `execution_profile` | agent, composite | per-step (or composite-subtree) execution profile override |
| `artifact_namespace` | all | per-step artifact namespace override for `{{run.artifact_namespace}}` and `{{run.variant}}` |
| `tools` | agent | per-step tool allowlist (replaces profile or default list) |
| `optional_tools` | agent | optional tools enabled when supported by the selected adapter |
| `timeout_s` | agent, code | per-step execution timeout in seconds |
| `env` | agent, code | environment variables injected into the subprocess |
| `max_budget_usd` | agent | per-step spending cap (passed to CLI as `--max-budget-usd`) |
| `token_budget` | agent | per-step token budget (`.process.md` config field, no CLI flag equivalent) |
| `spend` | mapped agent, code, composite | declared per-item list cost (`per_item_usd`, `source`, optional `max_attempts`) used by `--max-spend-usd` pre-dispatch checks |
| `reuse_policy` | all | `validated_outputs`, `exact_inputs`, or `never` |
| `on_failure` | all | upstream failure propagation: `block` (default) skips the step when a dependency fails; `continue` runs the step regardless |

### Sequential Iterations

Use `repeat` when one invocation refines the files left by its predecessor.
Each iteration runs the same scalar step in the same workspace.
Ordinary downstream steps wait for the loop to finish and see the final output paths.

```yaml
steps:
  - id: refine
    mode: agent
    repeat:
      max_iterations: 5
      max_duration_s: 1800
      until: decision
    prompt_prefix: |
      Pass {{step.iteration}}. Review any existing draft and improve it.
      Write the new draft and a boolean done field to {{run.dir}}/draft.json.
    outputs:
      decision: {path: "{{run.dir}}/draft.json", kind: file, format: json}
  - id: publish
    mode: code
    needs: [refine]
    handler: "handlers.py:publish"
    inputs:
      draft: {ref: refine.decision}
```

Supply a positive integer `max_iterations` or `max_duration_s`, an absolute `deadline`,
or a combination of these bounds.
The first bound reached ends the loop.
To use the same step for one pass or several, set `repeat.condition` to an equality such
as `mode == refine`. The plan checks the named variable and rejects a missing one.
When the condition is false, the step runs once without a deadline or duration limit.
The full step, including any child steps and output checks, still runs on that pass.

The optional `until` names a required, unconditional JSON file output.
Write a JSON object such as `{"done": false, "draft": "…"}` on each pass.
Only a boolean `true` ends the loop early.
Each pass must write a fresh regular decision file (and any failed decision or retry
after a crash/exit-code failure must be rewritten on the retry).
A missing, malformed, or stale decision fails output validation (`repeat.until`)—for an
agent step with a retry budget, it enters the ordinary output-retry loop with failure
feedback instead of aborting immediately unless `on_invalid` opts out.
Metaproc also rejects a file left unchanged by the pass, so a failed attempt’s decision
cannot end a later pass.
It detects a rewrite by comparing file identity, size, timestamps, and content SHA-256
before and after the attempt.
Keep one writer for that path.
Reaching a bound still permits downstream work with the last valid result, even when
`done` is false. A consumer that needs convergence should check the decision itself.

Use `{{step.iteration}}` in the prompt or step environment and
`context["step.iteration"]` in a Python handler.
The value is a decimal string starting at one.
Keep the declared output paths stable.

### Repeating a Group of Steps

A composite can run a child process once per pass.
Use ordinary dependencies inside the child, for example a writer followed by a review
step that reads its draft and writes a decision.
Declare the subset of outputs that the parent uses on the composite.

```yaml
deps:
  revision: {path: ./revision.process.md, as: path}
steps:
  - id: refine
    mode: composite
    uses: deps.revision
    repeat:
      max_iterations: 5
      until: decision
      preserve_outputs: {draft: previous}
    outputs:
      draft: {path: "{{run.dir}}/refine/draft.json", kind: file, format: json}
      decision: {path: "{{run.dir}}/refine/decision.json", kind: file, format: json}
```

The child sees `{{run.dir}}` as the parent’s `refine/` directory.
Pass shared paths through `with` when the child also needs the parent’s workspace.
For each preserved output and stop signal, one child step must declare a required,
unconditional file output at the same path.
Metaproc checks for a fresh write on every attempt of that step.
A review cannot replace a validated draft, and the archive uses the writer’s attempt ID.

A repeated composite supports scalar code and agent steps in the child.
Each pass uses the same child workspace, logs and attempt history.
A new pass changes the child fingerprints.
If review fails, resuming that pass can reuse the validated draft and retry just the
review. Dependents of the composite wait for the final pass.
To reuse a completed pass, Metaproc resolves the child again with that pass’s iteration
number and checks its input bindings and recorded step fingerprints, including prompt
contents. This check leaves the child’s saved plan and attempts untouched.
Select the whole loop with `--only refine`.

An absolute `deadline` accepts an ISO timestamp with an offset, a template resolving to
one, or a JSON file path and a top-level field, for example
`deadline: {path: "{{run.dir}}/window.json", extract: end}`. Metaproc saves the resolved
deadline at loop entry.
If time expires without a valid result, dependent steps remain blocked.
An interrupted composite can finish dependent code steps after expiry, provided it needs
no new root step or agent launch.

When the next pass needs a minimum time window, the decision writer may include an
offset-aware ISO timestamp, for example
`{"done": false, "latest_start": "2026-01-01T15:00:00Z"}`. Metaproc checks this cutoff
again on resume.
After it passes, the last valid result becomes final even if the overall
deadline is later. A decision cannot extend the loop’s bounds.

`preserve_outputs` maps required file outputs to distinct run-relative directories
outside `.state` and `.logs` (templates are validated without deferred variables and
resolved and re-checked at plan time against run variables).
Before another pass, Metaproc copies each regular file to its directory under the
successful attempt ID with the file extension (preserving compound extensions such as
`.json.gz` on compressed outputs) and verifies its SHA-256 before atomic publish.
The working file stays available.
Each pass must write a fresh regular file (and any output that fails validation, or any
retry after a crash/exit-code failure, must be rewritten).
Metaproc checks the recorded SHA-256 on recovery and refuses a conflicting archive.
If the last counted pass still owns the workspace, a missing or invalid result blocks
the next pass until the validated files are restored.
Only selected files are copied.

`max_duration_s` starts when the step first enters the loop.
It controls admission of the next iteration.
An admitted iteration can finish, including its ordinary retries, and can exceed the
duration. Allow time for finalization when sizing an external job.
When the run sets `--max-spend-usd`, Metaproc also checks the cumulative spend ledger
before admitting each new iteration and stops with a `budget-stopped` dispatch record
once the cap is reached; raising `--max-spend-usd` lets a resume continue from the
checkpointed iteration.
Retries retain their iteration number.
A terminal failure blocks dependent steps under the usual failure policy.
See [resuming a loop](metaproc-operator-reference.md#resuming-a-loop).

## Resolved Plan Model

The resolved plan is a first-class runtime artifact: a computed data model, not a
markdown checkbox document.

### Why the Plan Is Data

Resolution logic lives in one place, not scattered across commands:

- `build_plan()` computes one resolved `Plan`
- `plan` prints or persists it
- `run-process` walks the resolved plan as a DAG (the primary execution path)
- `run-step` executes one resolved step from it (plumbing)
- `run-parallel` executes one resolved fan-out step from it (plumbing)

The user-facing execution model is two commands:

- **`run-process`:** Execute a full process DAG (all steps in dependency order).
- **`run-step`:** Execute a single step (for debugging or manual orchestration).

`run-parallel` is internal plumbing used by `run-process` for fan-out steps and by
worker VM entrypoints.
Cloud worker-VM fan-out runs via `run-process --backend gcp-worker --cloud`; the bare
`gcp-worker` form is reserved for the inner Batch orchestrator leg, including direct
`run-parallel` plumbing (see [arch-cloud-execution.md](arch-cloud-execution.md)).

### Example Resolved Plan

The resolved plan uses the `plan:` envelope convention with schema token
`metaproc:Plan/0.6`. Top-level fields include `schema`, `generated_at`, `process`,
`params`, `execution_profile`, `artifact_namespace`, `deps`, `resource_budgets`
(reporting-only budget declarations), `steps`, `lane_matrix` (optional multi-lane
comparison matrix), and `execution_lanes` (expanded lane entries).

```yaml
plan:
  schema: metaproc:Plan/0.6
  generated_at: '2026-04-17T17:54:42'
  process: example_plugin/process/mine/mine.process.md
  execution_profile: pi-glm52
  artifact_namespace: pi-glm52
  params:
    RUN_ID: doc-sync-demo
    DATASET: sample-5
    RUNS_DIR: runs/local/example-workflow
    dataset: sample-5
  deps:
    roster:
      path: runs/local/example-workflow/doc-sync-demo/mine/progress.md
      produced_by: setup-roster.roster
      consumers: [create-mine-overview, create-mine-summary, generate-record, review-batch]
  resource_budgets: []
  execution_lanes: []
  steps:
    - id: setup-roster
      mode: code
      handler: setup_roster.py:setup_roster
      outputs:
        roster:
          path: runs/local/example-workflow/doc-sync-demo/mine/progress.md
          kind: file
          format: frontmatter-md
          optional: false
    - id: generate-record
      mode: agent
      fan_out:
        over: deps.roster
        bind: event_id
        source: runs/local/example-workflow/doc-sync-demo/mine/progress.md
        bind_fields: [event_id, item, period, event_date, category]
        batch_size: 20
        items: []
        filtered_count: 0
      needs: [setup-roster]
```

### Command Semantics

Implemented CLI surface:

**Primary user commands:**

- **`run-process`:** Execute a process spec DAG: all steps in dependency order, with
  parallel execution of independent steps.
  Supports `--backend` (`local`, `gcp-worker`), `--cloud` (run orchestrator on GCP),
  `--only`, `--from`, `--skip`, `--force`,
  `--continue-on-error`/`--no-continue-on-error`, `--dry-run`, auth-pool flags, and
  `--max-spend-usd`. Outside GCP Batch, `gcp-worker` requires `--cloud`. See
  [Process Orchestration (`run-process`)](#process-orchestration-run-process).
- **`plan`:** Resolve and display execution plan; `--format {yaml,svg,html}` emits a
  resolved plan YAML or renders the process as a static visualization.
  See the public
  [Metabrowser architecture](https://github.com/jlevy/metabrowser/blob/main/docs/architecture.md)
  for the browser visualization plane.
- **`deps`:** Show declared deps with inferred runtime state for the planned run.
- **`validate`:** Validate declared outputs.
- **`check-headers`:** Walk the process tree and validate frontmatter.
- **`structure-report`:** Generate a read-only SoftSchema structure report
  (`metaproc:StructureReport/v1`) of declared process handoffs and optional run
  artifacts.
- **`status`:** Run-level progress report: per-variant item counts, timing, and system
  metrics; `--check` mode for agent orchestration (exit code indicates completion
  state); `--format json` for structured output.
- **`wait`:** Block until a run reaches terminal state (all items completed or failed),
  designed for multi-phase agent orchestration.
- **`pulse`:** Emit a single stable `PULSE:` health-check line over a run directory’s
  orchestrator lease, pool status, and event logs for supervising long runs.
- **`kill`:** Terminate a running pool and its child processes via sentinel protocol, or
  terminate the local orchestrator lease owner before the first pool exists; supports
  `--drain` (stop new launches), `--force` (SIGKILL), `--signal`, and `--variant`.
- **`tail`:** Tail and format JSONL event logs (auto-detects adapter format).
- **`compare`:** Compare two item directories side-by-side.
- **`compare-matrix`:** Cross-variant comparison matrix for a run.
- **`compare-trace`:** Cross-run-dir comparison matrix over `.logs/derived/trace.jsonl`
  grouped by adapter, step, and tool family.
- **`stats`:** Usage and cost analysis.
- **`write-usage`:** Aggregate log files and produce a `usage.md` cost report.
- **`resource-report`:** Build or refresh a hierarchical `resources.json` run report.
- **`operations summary|rollup`:** Read or write a run’s `operations-summary.md`
  (`AgentOperationsSummary/v1`) and roll up metrics across multiple finished runs.
- **`override`:** Run-scoped operator escape hatch for dependency gates; writes
  `overrides.yaml` under `.state/`.
- **`variants`:** List execution profiles (adapter and model combinations) available to
  a process.
- **`trace`:** Unified workflow event-trace CLI; extracts, links, and writes
  `trace.jsonl` under `.logs/derived/`, and provides filter, table, tree, drill, rollup,
  health, cost, and quality views.
- **`tools list|rollup`:** Query and aggregate tool-call spans from the unified trace.
- **`searches list`:** Query web-search-family tool calls from the unified trace.
- **`help`:** Serve bundled documentation topics (`metaproc help <topic>`), rendering
  Markdown in a pager on interactive TTYs and raw Markdown on pipes.
- **`skill`:** List, compose, or install generated Agent Skill artifacts
  (`metaproc skill <name> --install`).

**Plumbing commands:**

- **`run-step`:** Execute a single non-fan-out step.
- **`run-parallel`:** Execute a fan-out step across items (used internally by
  `run-process` and worker VM entrypoints).

**Utility commands:**

- **`auth-check`:** Verify adapter credentials.
- **`auth setup|push|probe|status|list|enable|disable|check|rotate|prune|usage|doctor|quota|preflight|env`:**
  Manage the labeled credential pool across local and GCP Secret Manager backends (see
  [arch-authentication.md](arch-authentication.md)).
- **`claude-auth push|show|rotate`:** Manage the single-secret Claude Code CLI
  personal-plan OAuth credential in Secret Manager for Batch workers (see
  [arch-cloud-execution.md](arch-cloud-execution.md)).
- **`codex-auth push|show|rotate`:** Manage the single-secret Codex CLI ChatGPT-OAuth
  credential in Secret Manager for Batch workers.
- **`compact-logs`:** Compact JSONL event logs (single file or recursive directory).
- **`check-handlers`:** Resolve every `mode: code` handler in a process tree (verifies
  file paths and callable references).
- **`probe-tool-use`:** Round-trip a sentinel file-read tool call through an adapter and
  model to verify end-to-end tool execution.
- **`env`:** Inspect the `MetaprocEnv` registry: lists every registered environment
  variable with kind, current value, and description.
- **`softschema`:** Inspect, repair, validate, and compile SoftSchema artifacts.
- **`resources`:** Print the calling process’s resource context (CPU, RAM, cgroups, and
  environment).
- **`liveness-watch`:** Stall backstop supervisor for long-running dispatches.
- **`resume-daemon`:** Non-LLM checkpoint-driven re-dispatch loop for retry-later items.
- **`run-manifest`:** Validate and normalize run manifest YAML.
- **`gzip-text`:** Idempotently compress text-format files (gzip or zstd) to reclaim
  disk space.

**GCP subcommands (`metaproc gcp ...`):**

- **`gcp status <target>`:** Show Batch job status (auto-detects local run dir or run
  ID).
- **`gcp scale <target> --step <step>`:** Update desired topology for an active cloud
  fan-out step.
- **`gcp logs <target>`:** Read a file-console job’s bounded live view or Cloud Logging
  (auto-detects local run dir, run ID, or exact job resource); `--include-agent-logs`
  selects Cloud Logging for bootstrap diagnosis.
- **`gcp cancel <target>`:** Cancel running or queued Batch jobs (auto-detects local run
  dir or run ID).
- **`gcp runs`:** List all active Metaproc runs across the project.
- **`gcp run`:** Run one command or local-backend DAG in a single Batch task.
- **`gcp resources`:** Show Metaproc-related GCP assets via Cloud Asset Inventory.
- **`gcp filestore`:** Inspect Filestore instance status and utilization.
- **`gcp cleanup`:** Delete old terminal-state Batch jobs.

**Pool subcommands (`metaproc pool ...`):**

- **`pool status`:** Show RunPool live status (concurrency, pressure, active processes).
- **`pool events`:** Show RunPool event log (starts, exits, kills, pressure checks,
  admission denials).
- **`pool host-slots`:** Inspect cross-run host admission slots for a namespace.
- **`pool health`:** Show or summarize periodic RunPool health samples (`health.jsonl`).
- **`pool concurrency-timeline`:** Render time-bucketed concurrency and governor
  ceilings across a run.
- **`pool rollup`:** Walk a run directory and aggregate metrics across every run-owned
  and step pool.
- **`pool override`:** Write or clear `scale-override.yaml` concurrency caps for active
  pools.

The `qa` surface is intentionally not a standalone framework command: QA remains
process-owned and is typically expressed as ordinary steps inside the DAG.

## Runtime Model

The authored model stays small.
The emitted runtime model is explicit.

The four artifact groups (run-level state, per-step state, per-task state, logs)
populate the `.state/` and `.logs/` branches at every scope root.
For the per-file reference (filename, format, schema, lifecycle, writer, and readers),
see [artifact-catalog.md](artifact-catalog.md).
The subsections below cover the engine’s contract on [`status.yaml`](#statusyaml),
[`attempt.yaml`](#attemptyaml), [`result.yaml`](#resultyaml),
[`.logs/*.jsonl`](#logsjsonl), [`process-events.jsonl`](#process-eventsjsonl),
[`run-plan.yaml`](#run-planyaml), and [`input-bindings.yaml`](#input-bindingsyaml).

### Example Runtime Layout

```text
runs/local/example-workflow/doc-sync-demo/
  .state/
    run-config.yaml
    run-plan.yaml
    input-bindings.yaml
    process-status.yaml
    orchestrator-lease.yaml
    spend-ledger.yaml
    steps/
      generate-record/
        runpool-status.yaml
        scale-state.yaml
    tasks/
      setup-roster/
        status.yaml
        result.yaml
      refine-summary/
        status.yaml
        repeat.yaml
        result.yaml
      generate-record/
        AAPL-2025Q2/
          status.yaml
          attempt.yaml
          attempts/
            att_20260417T175442Z_01abc/
              attempt.yaml
              accepted-anomalies.yaml
          result.yaml
        MSFT-2025Q2/
          status.yaml
          attempt.yaml
          attempts/
            att_20260417T175442Z_02def/
              attempt.yaml
          result.yaml
  .logs/
    process-events.jsonl
    resource-events.jsonl
    runpool/steps/generate-record/events.jsonl
    runpool/steps/generate-record/health.jsonl
    tasks/setup-roster/process_att_20260417T175440Z_00xyz.log
    tasks/generate-record/AAPL-2025Q2/generate-record_AAPL_2026-04-17T17-54-42.jsonl
    derived/trace.jsonl
  mine/pi-glm52/
    AAPL-2025Q2/
      record.md
```

The harness contract is the `.state/` and `.logs/` branches at the run-dir root.
The artifact tree (here, `mine/pi-glm52/<item>/`) is whatever the spec’s output
templates produce; the engine writes no bookkeeping into it.
Per-task state is keyed by the explicit `for_each.key` template, not inferred from the
output path, so two non-fan-out steps that share an output parent dir keep separate
state. Here, task is a runtime term: one execution record for a step applied to an item.
It is not a synonym for the item itself.

### `status.yaml`

`status.yaml` is the harness-owned task state record (`StatusRecord`).

> **Implementation note:** Runtime artifacts (`status.yaml`, `attempt.yaml`,
> `result.yaml`) use plain YAML, not envelope-wrapped frontmatter.
> They are machine-internal records, not authored documents—the envelope convention
> ([Envelope Convention](#envelope-convention)) applies only to the authored surface.

```yaml
run_id: 2026-03-24-daily
step_id: predict-item
item:
  item: AAPL
  category: technology
state: completed
attempt: 2
attempt_id: att_20260324T083522Z_01abc
generation: 1
fence_epoch: 0
started_at: "2026-03-24T08:35:22Z"
completed_at: "2026-03-24T08:48:11Z"
last_heartbeat_at: "2026-03-24T08:47:58Z"
error: null
failure_class: null
output_failures: []
```

`StatusRecord` fields: `run_id`, `step_id`, `item`, `state`, `attempt`, `attempt_id`,
`generation`, `fence_epoch`, `started_at`, `completed_at`, `last_heartbeat_at`, `error`,
`failure_class` (operational failure category when failed), and `output_failures`
(structured `OutputFailure` list when a declared output fails validation).

Allowed states (`StepStatus`):

- `pending`
- `running`
- `completed`
- `failed`
- `cached`
- `deferred` (awaiting re-dispatch after a retry-later checkpoint)

Only the harness writes this file, and it writes it atomically.

### `attempt.yaml`

Metaproc records attempt state at two paths under each task’s `.state/` directory:

1. **Durable per-attempt history (`attempts/<attempt_id>/attempt.yaml`):** An
   append-only `TaskAttemptRecord` (`metaproc:TaskAttemptRecord/0.1`) created atomically
   before launch and updated exactly once on completion with its immutable terminal
   facts: `disposition` (`succeeded`, `retryable`, `permanent`, `cancelled`, or `lost`),
   `ended_at`, and (on failure) `failure_class`, `error`, and `output_failures`. Also
   carries `attempt_id`, `run_id`, `step_id`, `item_key`, `item`, `scope_path`,
   `generation`, `fence_epoch`, `attempt_number`, and `started_at`. Retained across all
   retries for scheduling, replay, and operations summaries.
2. **Accepted-anomaly sidecar (`attempts/<attempt_id>/accepted-anomalies.yaml`):** A
   `TaskAttemptAnomaliesRecord` (`metaproc:TaskAttemptAnomalies/0.1`) written atomically
   before finalizing a `succeeded` attempt when the harness accepted a validated attempt
   with an irregularity (for example, an agent exiting nonzero after writing valid
   declared outputs). Absent for clean and unsuccessful attempts.
3. **Latest-launch snapshot (`attempt.yaml`):** A legacy `AttemptRecord` placed directly
   under the task directory and replaced on each launch, recording resolved `params`,
   `inputs`, `outputs`, `runtime` adapter settings, and `step_hash` for compatibility
   readers and operator inspection.

```yaml
run_id: 2026-03-24-daily
step_id: predict-item
item:
  item: AAPL
  category: technology
params:
  DATE: "2026-03-24"
  REFERENCE_DATE: "2026-03-21"
  RUN_ID: 2026-03-24-daily
  item: AAPL
inputs:
  items: example_plugin/runs/2026-03-24-daily/predict/items.md
outputs:
  prediction: example_plugin/runs/2026-03-24-daily/predict/claude-cli/AAPL/prediction.md
runtime:
  adapter_type: claude-code-cli
  model: opus
  timeout_s: 1200
step_hash: a1b2c3d4e5f60718
```

### `result.yaml`

`result.yaml` (`ResultRecord`) records the final validated outcome of a task:

```yaml
run_id: 2026-03-24-daily
step_id: predict-item
attempt_id: att_20260324T083522Z_01abc
state: completed
validated: true
outputs:
  prediction: example_plugin/runs/2026-03-24-daily/predict/claude-cli/AAPL/prediction.md
published_at: "2026-03-24T08:48:11Z"
step_hash: a1b2c3d4e5f60718
```

Additional fields recorded when applicable:

- **`attempt_id`:** Links the published result to its exact `TaskAttemptRecord`.
- **`step_hash`:** Step fingerprint at completion time, checked against `run-plan.yaml`
  on resume and output projection.
- **`item_inputs`:** `ItemInputDigests` (`item_sha256` of bound roster fields and
  per-input content SHA-256 digests) recorded on mapped code items so resumes re-run
  items whose inputs changed under the same key.
- **`repeat_done`, `repeat_latest_start`, `repeat_producers`, `repeat_digests`:** Loop
  decision and preserved-output metadata for `repeat` steps.

Two companion state files work alongside `result.yaml`:

- **`repeat.yaml`** (`.state/tasks/<step>/repeat.yaml`, `RepeatRecord`,
  `metaproc:Repeat/0.1`): tracks a repeated scalar step’s `step_hash`, `started_at`,
  `completed` pass count, `last_attempt_id`, resolved `deadline`, and `stop_reason`
  (`until`, `max_iterations`, `max_duration_s`, `deadline`, or `latest_start`).
- **`spend-ledger.yaml`** (`.state/spend-ledger.yaml`, `SpendLedgerRecord`,
  `metaproc:SpendLedger/0.1`): persists cumulative measured list spend across launches
  for runs governed by `--max-spend-usd`.

### `.logs/*.jsonl`

The low-level streaming record lives under the run-scoped `.logs/` directory.
Framework-owned JSONL logs include adapter and session logs, `process-events.jsonl`,
`resource-events.jsonl`, and runpool `events.jsonl` and `health.jsonl` streams under
`.logs/runpool/`. Workflow-owned tool streams live under `.logs/tools/<tool-name>/`.
Derived outputs such as trace JSONL live under `.logs/derived/`. Externally owned CLI
transcripts preserved from credential slots live under `.logs/native/<step>[/<item>]/`.
Generic captured-stream discovery, usage and resource rollups, trace extraction, and
compaction skip `.logs/native/` unless a reader explicitly supports the native format.
For the command map and current paths, see
[metaproc-operator-reference.md](metaproc-operator-reference.md).

These streams support:

- live monitoring
- debugging
- adapter inspection
- usage and cost extraction

#### Supporting Tool: `metaproc tail`

The framework ships a first-class `metaproc tail` command for formatted viewing of
`.logs/*.jsonl` files across adapters.

Key capabilities:

- **Auto-detection:** Sniffs the first JSON line per file to select the right parser
  (Claude Code, Codex CLI, Gemini CLI, Pi CLI, RunPool, or Process logs), so
  mixed-adapter `.logs/` directories work transparently.
- **Delta coalescing:** Gemini CLI emits many small `delta:true` streaming fragments;
  the parser accumulates these into single readable text events.
- **Noise filtering:** Non-JSON lines in Gemini output (stderr interleaved into JSONL)
  are suppressed unless they contain error signals.
- **Agent-friendly:** Colors and the status line auto-disable when output is piped
  (non-TTY or `NO_COLOR`). The `--once` flag reads all content and exits without
  requiring Ctrl-C, making it usable from other coding agents.
- **Summary table:** `--summary` prints per-file adapter, status, duration, and cost on
  exit.

The parsing library (`metaproc.logutil.parsing`) is import-friendly with no CLI
dependencies, so other tools can reuse the parsers and event model.

#### Monitoring Surface Summary

The framework provides six complementary monitoring layers:

| Layer | Command | Data source | Purpose |
| --- | --- | --- | --- |
| Log-level | `tail` | `.logs/**/*.jsonl` | Real-time streaming events, per-file status, cost |
| Item-level | `status` | `.state/tasks/.../status.yaml` and `process-status.yaml` | Run progress counts, timing, completion checks |
| Process-level | `pool status` | `runpool-status.yaml` | Live process health (RSS, descendants, kills) |
| DAG-level | `tail` | `process-events.jsonl` | Process orchestrator events (step lifecycle, levels) |
| Cloud-level | `gcp status <run-id>` | GCP Batch API | Orchestrator and worker states by exact run key, with a legacy-label fallback |
| Visual | `metab` (external Metabrowser CLI) | source logs, runpool events, process events, derived trace | Browser-based DAG, timeline, resource, and log exploration |

`tail` answers “what is this agent doing right now?”
`status` answers “how is the run going overall?”
`pool status` answers “how are the processes performing?”
`tail <process-events.jsonl>` answers “what is the DAG orchestrator doing?”
`gcp status <run-id>` answers “what are the cloud jobs doing?”
`metab` answers “what does the full run look like over time?”

For agent orchestration, `status --check` and `wait` replace ad-hoc shell monitoring.
See
[Run Status and Agent Orchestration Primitives](#run-status-and-agent-orchestration-primitives)
for details, and [arch-runpool.md](arch-runpool.md) for run pool design.

#### Supporting Tool: Metabrowser (`metab`)

The external `metab` CLI (`metabrowser==0.19.0`) launches a local web server for
browsing run artifacts, logs, and results.
Metaproc ships a bundled Metabrowser plugin (`metaproc.metabrowser_plugin`, registered
in the `metabrowser.plugins` entry-point group) targeting Metabrowser SDK 0.9. The
plugin vendors `elkjs` (`elk.bundled.js`) directly inside the Metaproc wheel so the
process DAG renderer works without a CDN dependency.
For Metabrowser’s core architecture and plugin contracts, see
[Metabrowser architecture](https://github.com/jlevy/metabrowser/blob/main/docs/architecture.md).

The plugin manifest (`src/metaproc/metabrowser_plugin/plugin/manifest.toml`) claims five
Metaproc-owned file kinds at higher priority than Metabrowser’s generic fallbacks:

| File kind | Views |
| --- | --- |
| `process-spec` | Visual DAG (with synchronized wall-clock Execution Timeline overlay when attached to a run directory), Data Flow lineage tables, rendered Document, Source, and Steps |
| `resource-report` (`resources.json`) | Resources table (meters, budgets, outcome), Treemap, and Raw JSON |
| `structure-report` | Summary, Artifacts, Graph, and Source |
| `runpool-log` | Charts, Stats, Log, and Raw JSON |
| `process-log` (`process-events.jsonl`) | Log and Raw JSON |

The Python sidekick exposes Metaproc data hooks under `/api/plugin/metaproc/<route>`:
`info`, `viz-model`, `charts`, `stats`, `resources`, and `structure-report`.

When `/api/plugin/metaproc/viz-model` receives a run directory, Metaproc attaches a
rebuildable `TaskOutputProjection` (`metaproc:TaskOutputProjection/0.1`) to `VizModel`
(`metaproc:VizModel/0.5`). The browser consumes that projection rather than owning it:
the projection is defined by [`run-plan.yaml`](#run-planyaml) and
[Consumable Outputs](#consumable-outputs), is callable without a browser, and writes no
artifact index, lineage ledger, or scheduler state.
What the route adds is presentation—the task table, accepted and unaccepted outputs,
coverage gaps, and warnings—over a narrow, versioned DTO rather than a serialization of
mutable runtime records.

`logutil/parsing.py` provides six adapter-specific parsers (`ClaudeLogParser`,
`CodexLogParser`, `GeminiLogParser`, `PiLogParser`, `RunPoolLogParser`, and
`ProcessLogParser`) with auto-detection via `detect_adapter()`, and the plugin registers
the `runpool` and `process` adapters with Metabrowser’s public adapter registry.

The **Charts view** loads Chart.js through Metabrowser’s host on-demand chart bundle to
render time-series operational dashboards:

- **RunPool events** (`.logs/runpool/**/events.jsonl`): memory pressure area chart,
  running process count over time, concurrency cap line, and kill or adjust annotations.
- **Agent logs** (Claude, Codex, Gemini, and Pi `.jsonl`): event activity over time as
  stacked bars (tool calls, text, thinking, errors).

Each chart tab includes a collapsible taxonomy-path tally tree summarizing event counts,
and charts auto-refresh while the underlying file is being written.

### `process-events.jsonl`

`process-events.jsonl` is a DAG-level runtime artifact written by `ProcessEventLogger`
during `run-process` execution.
It complements the adapter and session logs described in [`.logs/*.jsonl`](#logsjsonl)
by recording process-wide lifecycle events rather than per-agent streaming events.

Written to `{run_dir}/.logs/process-events.jsonl`. Code step stdout and stderr are
captured under task execution logs:
`{run_dir}/.logs/tasks/{step_id}/process_<attempt_id>.log` for scalar steps and
`{run_dir}/.logs/tasks/{step_id}/<item_key>/process_<attempt_id>.log` for item-scoped
work.

Event types (13 total):

| Event | Fields | When |
| --- | --- | --- |
| `process_start` | `process`, `run_id`, `backend`, `step_count` | DAG execution begins |
| `process_complete` | `process`, `run_id`, `completed`, `failed`, `skipped`, `elapsed_s`, `errors` | DAG execution ends; `errors` maps every failed step to its cause |
| `level_start` | `level`, `steps` | topological level begins |
| `level_complete` | `level`, `elapsed_s` | topological level ends |
| `step_start` | `step_id`, `mode` | step execution begins |
| `step_complete` | `step_id`, `elapsed_s` | step succeeds |
| `step_fail` | `step_id`, `elapsed_s`, `error` | step fails |
| `step_skip` | `step_id`, `reason` | step skipped (user skip or already completed) |
| `step_blocked` | `step_id` | step blocked due to upstream failure |
| `worker_dispatch` | `step_id`, `num_workers`, `items_count` | fan-out dispatched to workers |
| `item_start` | `step_id`, `item_key`, `worker_id` | fan-out item begins |
| `item_complete` | `step_id`, `item_key`, `elapsed_s`, `worker_id` | fan-out item succeeds |
| `item_fail` | `step_id`, `item_key`, `elapsed_s`, `error`, `failure_class`, `worker_id` | fan-out item fails |

Every event includes an auto-injected `ts` timestamp and optional hierarchy attribution
fields (`subgraph_key`, `process_node_id`, plus `step_node_id` on step and item events)
so downstream resource joiners can pin events directly onto process visualization nodes.
The format is compatible with RunPool events for unified browser display.
`process_complete` records step-execution totals.
Process-level output validation follows that execution; the final `process-status.yaml`
also records a failure at that boundary even when every step completed.

### `run-plan.yaml`

The files above record what *happened*. `run-plan.yaml` records what the run was
supposed to contain, so a later reader can tell the difference between a task that
succeeded, a task that is missing, and a task that was never declared.

One record is written per scope, at `<scope>/.state/run-plan.yaml`, carrying the schema
token `metaproc:RunPlanSnapshot/0.1`. Per step it holds step identity, execution shape
(`scalar` or `mapped`), the exact mapped item keys, the output declarations, and the
step fingerprint.

**Why a separate record rather than the resolved plan:** Two obvious alternatives were
rejected. Persisting the full resolved `Plan` would put opaque adapter configuration,
environment, parameters, prompt text, and fan-out item payloads into every run
tree—unbounded, and sensitive enough that a run directory could not be shared or
inspected freely. Reconstructing from the authored process is not possible either: a
mapped step’s roster may be discovered at runtime from an artifact an earlier step
produced, so it does not exist in the spec, and the spec may have been edited since the
run started. The snapshot is the narrow middle: enough to describe the declared runtime
surface, with execution configuration deliberately excluded.

**Exactness:** Both models forbid unknown fields.
A recorded snapshot must declare unique step IDs and an exact item-key set for every
step; keys must be unique and must be safe path components.
A scalar step cannot declare item keys.
`item_keys: null` is reserved for the compatibility fallback below and is rejected in a
recorded snapshot.

**Lifecycle:** The root record is published when `run-process` starts, after the run
directory and lease are established.
Each composite child scope publishes its own record when that scope is prepared.
When runtime discovery resolves a mapped step’s roster from an upstream-produced source,
that step’s key set is refreshed in place—atomically, under the orchestrator’s lease,
before dispatch—because discovery is the first exact authority for those keys.
The refresh replaces that step’s recorded set wholesale, so a resume drops keys that no
longer resolve.

**Scope authority:** A nested record does not authorize itself.
Traversal walks parent-first, and each child scope is accepted only if its nearest
already-accepted parent declares a matching composite step, the scalar-or-mapped shape
agrees, and (for a mapped composite) the item key is safe and appears in the parent’s
recorded key set. Every read is contained: a `.state` path that resolves outside the run
tree is rejected rather than followed.
Without this chain a run tree could describe arbitrary structure and have it believed.

**Compatibility:** Runs created before this record existed have no snapshot.
Those fall back to a projection of the loaded plan bundle, which cannot supply exact
mapped keys—that is what `item_keys: null` marks.
The fallback is read-only and never written back.

### `input-bindings.yaml`

`run-plan.yaml` records what a scope declared; `input-bindings.yaml` records what it
promised. One record is written per scope that binds at least one input
`on_change: new_run`, at `<scope>/.state/input-bindings.yaml`, carrying the schema token
`metaproc:InputBindings/0.1`. It holds the scope’s record identity and scope path, as
the run plan does, and one entry per bound input, keyed by the input’s logical name: the
policy that bound it and the value the scope resolved when it was first entered.
A scope whose process binds nothing has no record.

**Lifecycle:** `run-process` writes the root record when it creates the run, beside
`run-config.yaml`. The orchestrator writes a composite child scope’s record the first
time it prepares that scope, after `with:` resolution and before it publishes the
scope’s plan; a mapped composite’s item scopes each have their own.
Every later entry into a scope compares the values it resolves with the record before it
writes anything: a `run-process` resume before and again under the orchestrator lease, a
composite child scope before its plan is republished, `run-step` and `run-parallel`
before they touch task state.
Each recorded and each declared input falls into one of three outcomes:

- **Changed:** A recorded binding the launch resolves differently.
  The launch is refused, naming the input, both values, the record, and the two ways
  out, whether or not the process still declares the input `new_run`; editing the spec
  cannot erase the promise.
- **Released:** A recorded binding resolved at its recorded value by a process that no
  longer declares the input `new_run`. Recorded as a `launch_config_change` of
  `input_bindings.<NAME>` and dropped from the record.
- **Adopted:** An input the process declares `new_run` that the record does not hold,
  because the run predates the declaration or the record.
  Bound at the value the launch resolves and recorded the same way; the run acquires no
  guarantee about earlier launches.

Only `run-process` and composite scope entry establish, release, and adopt bindings;
`run-step` and `run-parallel` honor a record and change nothing in it.
A child scope’s adoption and release events go to that scope’s own
`.logs/dispatch-config-changes.jsonl`. A refused `run-process` resume records and
rewrites nothing. A child scope refused mid-run fails its composite step with the
refusal, which the level walk records as any other step failure, and the scope itself is
untouched; an ordinary scalar composite is re-entered on every resume that reaches it,
so the check runs on every resume, not only on a forced one.
A record that cannot be read refuses, as a corrupt `run-config.yaml` does.

**What a binding is not:** It is the value the launch resolved, compared as a string:
for an `as: path` input set by `param`, the path, never the file’s contents, which reuse
follows through step fingerprints (see [Reuse Key Inputs](#reuse-key-inputs)). It does
not decide what re-runs.
A value bound through a step’s `with:` or read by a handler at runtime is outside the
fingerprint whether or not it is bound; a `new_run` binding only keeps such a value from
changing under one `RUN_ID`.

## Resumability and Publication Semantics

These sections implement the resume principle in
[metaproc-concepts.md](metaproc-concepts.md): a rerun against the same `RUN_ID` is a
normal operating mode that is simple, resumable, transparent, idempotent, and flexible.
Reuse follows content, and the harness records and warns about operational change rather
than aborting on it; it refuses only what an input bound `on_change: new_run` reserves
([`input-bindings.yaml`](#input-bindingsyaml)), and what continuing would corrupt.

### Harness-Owned Publication

Completion is published by the harness, not inferred from partial output presence.

The rule is:

1. the agent writes its declared outputs
2. the harness validates them
3. the harness atomically writes `result.yaml`
4. the harness atomically transitions `status.yaml` to `completed`

### Reuse Policy

`reuse_policy` (on `ProcessDefaults` and `ProcessStep`) declares how completed tasks are
reused on resume. Authored values are `validated_outputs` (the default), `exact_inputs`,
and `never`.

In fan-out discovery (`discover_items_from_source`), `validated_outputs` is the active
default: previously `completed` or `cached` items have their declared outputs
revalidated on disk, and any item with missing or invalid outputs is demoted back to
actionable. An internal `trust_state` mode (used by item-aligned chain discovery and
callers that pass `reuse_policy=None`) trusts `.state/` status without re-validating
outputs on disk. Step-level content invalidation is driven by `fingerprint_step`,
`CollectedInputsRecord`, and per-item `ItemInputDigests` as described below.

### Reuse Key Inputs

`fingerprint_step` computes a 16-hex-character SHA-256 prefix over the resolved step
contract and referenced authored files:

- **Step contract:** `ResolvedStep` serialization (step ID, mode, adapter config,
  declared inputs and outputs, environment variables, parameters, and resolved prompt or
  child paths normalized relative to `checkout_root` so identical revisions planned from
  different checkouts share one fingerprint).
- **Referenced runbook bytes:** Every file in `prompt_paths` and composite `uses_path`
  that contains no unresolved template placeholders.
- **Excluded fields:** Runtime execution state (`fan_out.items`,
  `fan_out.filtered_count`, `fan_out.breaker`), `produced_refs` (runbooks produced
  earlier in the same run), `checkout_root`, dispatch pricing (`spend`), and lineage
  metadata (`sources`, `combines`), so adding or editing visualization metadata or
  retuning spend caps never invalidates completed work.

The fingerprint is a first-class invalidation signal on resume.
The orchestrator stores the step’s current fingerprint at completion time (mirrored at
`.state/process-status.yaml` under `steps.<step_id>.recorded_step_hash`, with a fallback
to per-task `result.yaml`) and consults it inside `_is_step_completed` on the next run.
A mismatch demotes the completed verdict back to “needs rerun” and cascades downstream
via `_invalidate_downstream`, so editing a step’s `prompt_paths` runbook (or composite
`uses_path`) and rerunning the same `RUN_ID` re-executes only the changed step and its
descendants. Runs whose completion records carry no `recorded_step_hash` are treated as
legacy completions and are not re-executed on resume.

One class of referenced file is deliberately outside the hash: a runbook the run itself
produces, reached through a dep that declares `produced_by`. `build_plan` records those
on `ResolvedStep.produced_refs` and `fingerprint_step` skips their bytes.
The reason is that such a file does not exist when the plan is built and does exist by
the time the step runs, so hashing it would give one step two different fingerprints—and
both [`run-plan.yaml`](#run-planyaml) and [Consumable Outputs](#consumable-outputs)
depend on the plan-time and execution-time values being comparable.
Nothing is lost: the producing step’s own fingerprint covers that content and cascades
downstream through the dep graph.
The visible consequence is that hand-editing a generated runbook does not re-run its
consumer; `--from <step> --force` forces that, since `--from` alone only narrows the
walk and reuses a completed step it selects.

A step’s collected fan-in documents are a second invalidation signal, kept out of the
fingerprint because they are execution state: the plan publishes fingerprints at launch,
and a collected document changes as mapped items finish.
Each time `_execute_step` hands a step its `collect:` documents, it records one digest
per document in `.state/tasks/<step>/collected-inputs.yaml` (`CollectedInputsRecord`):
`outcomes_sha256`, of the outcome projection, which is the upstream step, the totals,
and each item’s key, state, and `succeeded`. On a later run against the same `RUN_ID`,
the level walk rebuilds the documents before the completion check
(`_maybe_cascade_for_collected_inputs`, through `changed_collected_inputs` in
`engine/collected_inputs.py`) and compares the digests.
A difference means the step last ran over outcomes that no longer hold, typically
because a resume finished items that had failed, so the step and its descendants are
invalidated through `_invalidate_downstream`, the same path the fingerprint cascade
takes. Error wording and attempt log paths are not part of the projection: the document
carries each item’s full error, but an item whose retry fails again, whatever the
message or log, does not re-run the consumer and everything downstream on every resume.
The digests are recorded at delivery rather than at completion because a composite
consumer has no per-task completion record of its own, and its child steps can consume a
document while a sibling later fails the composite.
Content digests, not modification times, are compared.
A step without the record is a legacy completion and is not invalidated by this rule.
A record that is present but does not validate counts as unreadable, and degrades the
other way, toward changed: absent means a run that predates the record, while unreadable
means the step ran over outcomes this process cannot compare, and re-running one
consumer is cheaper than reusing output computed over outcomes that no longer hold.

`_invalidate_downstream` renames `status.yaml` to `status.yaml.stale` for each affected
parent-level task. A composite invalidated that way is re-entered and reuses its
completed child steps, so a downstream mapped composite re-does no work for an item
whose inputs did not change.
`--force` differs only inside the selected steps: it applies in child scopes too, so a
selected composite re-runs its child steps, while a downstream composite outside the
selection is renamed at the parent level and reuses its completed child steps when a
later run reaches it.
The collected-input cascade alone passes `invalidate_root_children=True`, which also
renames every task in the consumer’s own child scopes, nested scopes included, whether
or not that task reads the document: a composite’s children read it through `with:`
paths, and the cascade does not distinguish the children that bind it from those that do
not. That cascade also passes `keep_downstream_mapped_items=True`, which keeps the
per-item records of every downstream mapped non-composite step.
For a mapped composite the per-item record is a parent level whose completed children
are reused. For a mapped non-composite step (`mode: code`, whether handler or command,
`agent`, or `manual`) it is the work itself, so renaming it would re-run every finished
item on a routine backfill, which costs more than the manual sequence this rule
replaces. Both mapped shapes are re-entered, so the items a new roster adds are
discovered, and an item whose content changed under the same key is reused until
`--from <step> --force` re-does it.
The fingerprint cascade and `--force` keep the wider scope: they fire on an operator
edit or an explicit force, where re-doing completed item work is the intent.
Downstream composites keep their children on that path too; a downstream collector is
judged by its own digest comparison when the walk reaches it.
An invalidation persists until its task runs again: reconciliation at the next
orchestrator entry projects a terminal attempt back into `status.yaml` only when no
`status.yaml.stale` names that attempt.
A `status.yaml.stale` counts as `invalidated` only while no `status.yaml` exists beside
it; once the task has run again, the `.stale` file is the record of a past invalidation,
not a pending one, and the step reads by its new completion.

### Recovery Rules

Recovery semantics are explicit:

- `completed` with validated outputs, a matching fingerprint, and unchanged collected
  outcomes -> skip
- `completed` with a fingerprint mismatch -> rerun this step and downstream
- collected fan-in document reports outcomes other than those last delivered -> rerun
  this step and downstream
- `failed` -> retry (with retry policy if configured)
- `cached` -> skip
- `running` with live process -> do not reclaim
- `running` with dead process or stale heartbeat -> reclaim
- outputs exist but status is missing or not `completed` -> treat as incomplete and
  revalidate or rerun

The normal resume path does not require humans to manually clean partial outputs.

### Resume-Safe Discovery

The discovery engine (`discover_items_from_source`) provides resume-safe item filtering.
For each item in the fan-out source file:

1. Compute the item key from the step’s `for_each.key` template.
2. Read `.state/tasks/{step_id}/{item_key}/status.yaml`.
3. Filter out items with terminal status (`completed`, `cached`, or domain-registered
   terminal statuses).
4. Re-add `failed` or stale `running` items as actionable.
5. Also filter items whose `status` field in the source file itself is terminal.

The result is a `FanOutDiscovery` with `actionable_contexts` (items to process) and
`filtered_items` (items skipped with reason).
This makes resume a normal code path, not a special recovery mode.

### Consumable Outputs

[Harness-Owned Publication](#harness-owned-publication) defines when the harness
*publishes* an output.
This section defines when a later reader may *consume* one.
The two are different questions: publication happens once, inside the run; consumption
happens afterwards, against a run tree that may have been resumed, partially
re-executed, edited, or copied from another host.

`runtime_projection.scan_task_output_projection` answers the second question.
It reads the existing status, attempt, result, run-config, and run-plan records and
rebuilds a task and output view as `metaproc:TaskOutputProjection/0.1`. It writes no
runtime state and is not an execution or lineage authority—nothing downstream of it
decides what to run.

A recorded output enters the consumable set only if every gate below holds.
They are evaluated in order, and the first failure is the reported reason:

| # | Gate | Reason when it fails |
| --- | --- | --- |
| 1 | Task status is `completed` or `cached` | `task-not-successful` |
| 2 | Result is validated and itself terminal-successful | `result-not-validated` |
| 3 | Result names an attempt | `legacy-unbound-result` |
| 4 | That attempt is the task’s latest | `attempt-mismatch` |
| 5 | Result carries a step fingerprint | `legacy-unbound-step` |
| 6 | That fingerprint matches the scope’s `run-plan.yaml` record | `step-mismatch` |
| 7 | The port is declared in the step’s outputs | `undeclared` |
| 8 | The recorded path rebases inside the local run tree | `external` |
| 9 | The artifact exists | `missing` |
| 10 | It matches its declared `kind` (file or directory) | `kind-mismatch` |

Everything else is reported as an unaccepted output carrying its reason, rather than
being dropped: a reader that sees no entry for a port learns nothing, whereas one that
sees `step-mismatch` knows the artifact is real but stale.

Gates 3–6 are the load-bearing ones and exist for a specific failure.
Without them a *current* plan can relabel an *old or unknown* output as its own—the run
tree still holds the artifact a previous fingerprint produced, and nothing in the file
itself says which step definition wrote it.
Requiring the exact latest attempt and an exact fingerprint match is what binds a
recorded artifact to the step that actually produced it.
([Reuse Key Inputs](#reuse-key-inputs) covers what the fingerprint is computed over;
here it functions only as an identity to compare.)

Gate 8 handles a run tree hydrated at a different path than it was written at.
The `run_dir` recorded in `run-config.yaml` anchors the rebase, so a path recorded on
another host resolves into the local tree; a path that genuinely points outside it stays
unaccepted rather than being silently rewritten.
Because the anchor is that one recorded directory, a resume refuses to run anywhere else
([Inputs and Outputs](#inputs-and-outputs)): the results it wrote there would fail this
gate.

**Coverage gaps:** Missing state must not read as complete coverage.
When a snapshot declares an executable scalar task, a mapped item task, or a composite
child scope that has no durable state at all, the projection emits a typed
`RuntimeCoverageGap` (`task-state-missing` or `scope-state-missing`) instead of simply
omitting it. A run where half the declared work never started otherwise looks exactly
like a run where it all succeeded.

Two shape rules follow from where records actually live.
An ordinary scalar composite is represented by its child scope.
A repeated composite also has a parent task recording the outcome of each pass.
A mapped composite keeps its parent item tasks, because those records do own each mapped
attempt and result.

Validation failures inside the projection surface as view warnings rather than hiding
the structural process graph; the graph is most wanted precisely when a run is
inconsistent.

## Fan-Out and Items Files

An **items file** is a list-typed dep that drives a fan-out step.
Its parsed value is `list<map_item>`, a list of records (YAML maps), each with named
fields, where each record drives one iteration of the step.
The role is declared by a step’s `for_each.over: deps.<name>` reference.
The framework parses items files generically by extracting the envelope payload’s
`items` list. Domain packages supply typed envelope models; the orchestration layer only
needs the generic items-file contract.

Fan-out applies to `mode: agent`, `mode: code`, and `mode: composite`. All three share
neutral item discovery, resolved-key validation, per-item addressing, and the
`run_fan_out` runner.
Their invocation paths remain distinct: agent work carries adapters, execution profiles,
and auth-pool dispatch; code work invokes a handler or command; composite work
recursively evaluates a child spec in-process, keeping composite mapping inside the
engine without requiring a consumer code handler to spawn a nested Metaproc CLI.

Duplicate resolved item keys are rejected before execution because they would address
the same task, log, artifact, and child-scope namespace.
A mapped composite is local to one orchestration host, writes its child scope under
`<run>/<step>/<item-key>/`, and shares the root execution context.
Its optional `max_concurrency` limits active scope evaluators; executable child leaves
remain governed by the run-level admission authorities.

Every field named in `bind_fields` must be present and non-empty on every item.
There is no optional dispatch field, so an items file where a field applies to only some
items carries an explicit sentinel value rather than omitting it.

**Terminology note (items file vs.
roster):** *Items file* is the framework’s primary term for this concept.
*Roster* is retained as domain-specific language inside the illustrative
`example_plugin` profile, where step IDs, dependency names, and module names like
`setup-roster` and `mine/roster.py` use that word.
It is not part of the framework’s vocabulary.
The two terms refer to the same construct.

**Fan-out and map:** Two framings of the same operation: *fan-out* names the operational
shape (one step, many parallel workers, dispatch via run pool or worker dispatch), and
is the term used throughout the framework code.
*Map* names the functional operation (`map(step, items)`, applying the step to each
element of an items file).
They describe the same thing from different angles, not two different things.

### Candidate Source, Not Authoritative Completion State

For the illustrative downstream profile:

- `items.md` or `events.md` is the shared candidate items file at process scope
- per-item `.state/tasks/{step_id}/{item_key}/status.yaml` is the authoritative
  completion record
- the harness joins those two surfaces to compute actionable work

This avoids concurrent writers mutating one shared frontmatter file and keeps the same
items file reusable across variants.

### Example Items File (`items.md`)

```yaml
---
items:
  schema: "example_plugin:ItemsDocument/0.1"
  event_date: "2026-03-24"
  items:
    - item: AAPL
      category: technology
      report_session: after_close
    - item: MSFT
      category: technology
      report_session: after_close
---
# Items

Shared items file for all variants. Per-item completion state lives in
`.state/tasks/{step_id}/{item_key}/status.yaml`.
(Analysis-domain code calls this a *roster*; the framework calls it an *items file*.)
```

The framework does not need to know what an item is.
It only needs a declared items file whose parsed value is `list<map<...>>`.

### Example Events File (`events.md`)

```yaml
---
events:
  schema: "example_plugin:MineRosterDocument/0.1"
  source_dataset: sample-500
  items:
    - event_id: AAPL_2025-Q1
      item: AAPL
      period: 2025-Q1
      event_date: "2025-01-30"
      category: technology
---
# Mine Events

Fan-out source for mine. Authoritative completion state still lives in per-task
`.state/tasks/{step_id}/{item_key}/status.yaml`.
```

The exact envelope name is domain-owned.
From the framework’s perspective this is just an items-file dep produced by
`setup-roster` (an analysis step ID; the framework would name a similar step
`setup-items`).

### Fan-Out Lifecycle

`run-process` is the production entry point.
It walks the full DAG, dispatches composite children recursively, and delegates fan-out
steps to the configured local or cloud backend.
`run-parallel` remains plumbing for worker VMs and low-level troubleshooting.

```text
run-process (DAG orchestrator)
  -> resolve deps and build plan
  -> group steps into dependency levels
  -> execute each runnable level
  -> recurse into child processes for composite steps
  -> dispatch fan-out items to local pools or cloud workers
  -> validate outputs and write runtime state

items-producing step
  -> materializes the shared items-file dep at process scope

fan-out runtime
  -> joins items-file entries with per-item `.state/` records
  -> launches only actionable items
  -> validates outputs and writes per-item state
```

### Fan-In Collections

An input declaring `collect: <step>` receives that fan-out step’s per-item outcomes as
one manifest (`metaproc:FanInOutcomes/0.1`) instead of rediscovering upstream state by
walking directories.
Each record carries the item key, its terminal state, whether it succeeded, and its
error where there is one.

`require:` states which outcomes satisfy the edge.
`succeeded` needs every item to have succeeded.
`finished` accepts any terminal outcome, so a partially failed upstream still satisfies
the edge and the consumer decides what a failure means.
The two are named for the condition each states, because “completed” reads as terminal
in some contexts and as success in others.

`require: finished` also governs blocking: a consumer declaring it is not blocked when
the failure lies at the collected step or anywhere feeding it, since an item dying two
stages back is exactly why the collection has partial coverage.
This tolerance is evaluated over the consumer’s affected direct dependencies.
An independent required dependency that did not descend from the failure remains
satisfied, but a second required dependency that did descend from the same failure still
blocks the consumer; one tolerant collection never rewrites another edge’s contract.
Two authored clauses that name the identical upstream collapse to one
`ResolvedStep.needs` entry, so author a distinct intermediate dependency when both a
tolerant collection and a strict requirement on that same upstream are required.

Where an item failed a contract, its record carries the structured failure alongside the
message: the failing `invariant`, its `location` in the document, the `contract` the
output declared, and the `kind` of refusal.
A consumer routing work by owner needs that distinction, because a missing output and a
refused invariant are different people’s problems and the rendered sentence cannot
express the difference.

The manifest is a contract for the consuming step, so its fields are stated here rather
than left to be inferred from a sample.
The envelope under `fan_in_outcomes` carries `schema`, `upstream_step`, `total`,
`succeeded`, `failed`, and `items`. Every entry in `items` carries `key`, `state`, and
`succeeded`; `error` when the item recorded one; `output_failures` when the item
recorded structured contract failures; and `stopped_at` with `stopped_state` when its
state is `not_reached`.

Each entry in `output_failures` preserves every populated field of the `OutputFailure`
written to the item’s own `status.yaml`:

| Field | Present | Meaning |
| --- | --- | --- |
| `output` | always | The declared output name from the process spec, not a filename |
| `path` | always | The rendered artifact path recorded by the producing task |
| `message` | always | The validator’s recorded explanation |
| `kind` | always | One `OutputFailureKind`: `missing`, `empty`, `unreadable`, `structural`, or `semantic` |
| `contract` | when the output declared one | The contract id the output was validated against |
| `invariant` | when the validator supplied one | The structural error code or semantic validator; an input error reclassified as `unreadable` can retain its code |
| `location` | when the refusal carried a position | The validator’s path within the document, such as `$.ticker`; list or tuple locations are dot-joined, such as `items.0.field` |

A field whose value is absent is omitted rather than written null.
For example, a `missing`-kind failure carries `output`, `path`, `kind`, and `message`;
it does not invent a contract or invariant.
When SoftSchema executes and rejects both structural and semantic validation, Metaproc
retains both sets of failures in that order.
A structural refusal remains first in the status summary.
Retry and abort policy for that output uses its structural failures until the shape is
valid; the semantic records show the additional checks that actually ran rather than
implying they were skipped.

An item that never reached the collected step is reported with where it stopped and that
step’s failure detail, rather than as a bare absence.
An item that raised and an item that silently produced nothing are different problems
with different owners, and the collection is where a consumer learns which it has.

The manifest reports against the collected step’s **expected roster**, not against the
task directories on disk.
An item that died upstream never creates a directory there, so a collection over what
arrived would report three of four items as full coverage; reporting against the roster
distinguishes succeeded, failed, and never-reached.
The manifest is derived from durable per-item state on every read and never stored as
truth, so it cannot drift from the state it describes.
The document copies each item’s full error, including its attempt log path.
The outcome projection, not the document’s bytes, decides consumer reuse
([Reuse Key Inputs](#reuse-key-inputs)): a resume that changes an item’s outcome re-runs
a consumer that already completed, while the same failure under a new attempt rewrites
the document with that attempt’s log path and re-runs nothing.

### Declared Retry on the Code Path

A `mode: code` step honors the same contract-layer declarations the pool path honors.
`for_each.retry` supplies the budget and `outputs.<name>.on_invalid` supplies the
verdict, resolved by `classify_output_failures` from the invariant that refused the
output rather than the sentence describing it.
Nothing in the executor interprets a failure: the producing output declares what its own
contract failure costs, and the loop honors it.

The budget is resolved per step, not once per caller.
A chain runs several steps and the budget is declared on the step with a reason to
retry, so applying the first step’s policy to the whole walk would give a stage a budget
nobody declared for it and withhold one that was declared.

A mapped code step with a declared `for_each.retry` also retries positively transient
operational failures (`is_transient_failure`: rate limits, per-minute quotas, 5xx
errors, timeouts, and connection resets).
A step declaring no policy is invoked once.

Each attempt writes a durable append-only `TaskAttemptRecord` under
`attempts/<attempt_id>/attempt.yaml` via `start_attempt_at` and `end_attempt_at`, with a
monotonically increasing `attempt_number` across retries and resumes (also mirrored to
`status.yaml` as `attempt` and passed to handlers as `context.attempt`). Every failed
attempt records its terminal `disposition` (`retryable` or `permanent`), its
`failure_class` (`invalid_output` for a contract failure, or `classify_failure`’s
verdict for an operational one), and any structured `output_failures` on both the
per-attempt record and `status.yaml`.

### Per-Step Concurrency

`for_each.max_concurrency` bounds one step’s items in flight, independent of any other
step’s. A run-wide cap and an execution profile both answer different questions, the
first being the whole run’s budget and the second which adapter and model, so expressing
a per-step ceiling through either conflates it with something else and leaves the limit
invisible in the spec that describes the work.

Both limits bind and the smaller wins: a step ceiling above the run cap cannot mean
exceed the budget, and one below it is a real constraint the run cap must not override.
In a chain the gate is per step rather than shared across the walk, so a tight ceiling
on one stage does not throttle the others an item passes through.
Omitted, the step is bounded only by the run-wide cap.

### Spend Cap and Dispatch Breaker

Resource budgets report; they do not stop work.
A run launched with `run-process --max-spend-usd X` carries one cap on its measured list
cost, shared by every scope it enters.
The cap is cumulative over the run’s life, recorded as `max_spend_usd` in
`run-config.yaml`, and kept by a resume that does not pass the flag.
A process may declare `spend_cap: {required: true}`, which refuses a launch left with no
cap before any step runs, or `spend_cap: {default_usd: X}`, the cap a launch without the
flag and without a recorded cap runs with.

A mapped step declares what one of its items costs:

```yaml
- id: label
  mode: composite
  uses: deps.child
  spend:
    per_item_usd: 0.065  # one item, no attempt retried
    source: "measured: 6.50 USD over 100 invocations"
    max_attempts: 2  # optional
  for_each: { ... }
```

Three mechanisms read the cap:

- **Pre-dispatch check:** After reuse has chosen the actionable items and before any of
  them starts, a priced step refuses when the spend already measured plus actionable
  items × `max_attempts` × `per_item_usd` exceeds the cap.
  The refusal names each number and the cap that would admit the step.
  Only actionable items count, so a resume is priced for the work it will run, not for
  the whole plan. `max_attempts` defaults to one plus the largest resolved
  `retry.max_retries` among the agent steps an item runs: the step itself for an agent
  fan-out, every agent step of the child (and of nested children) for a mapped
  composite. Exit-code and invalid-output retries share one attempt counter, so no step
  exceeds that number.
  A priced step in a run without a cap prints its worst case and runs.
- **In-run stop:** Mapped composite and code steps ask a per-step gate before each item
  starts. Once measured spend reaches the cap, no further item starts; items already
  running finish, and the rest keep no task record, so a resume picks them up.
  Steps running in parallel share the cap but check it independently, so a run can
  overshoot by at most the items already running in each step when the cap is reached.
  An agent fan-out is scheduled by the run pool and takes the pre-dispatch check only.
- **Dispatch breaker:** `for_each.breaker: {max_failure_fraction, min_finished}` stops a
  mapped composite or code step once more than that fraction of the items it finished in
  this invocation failed, after at least `min_finished` finished.

Measured spend is list cost as resource projection computes it (`log_list_cost_usd`): an
estimate at list prices, and a lower bound where a log’s model has no price.
The ledger counts each agent log once under its logical path, adds a finished task’s
logs as it ends, and records its total in `.state/spend-ledger.yaml`. At launch it takes
the larger of that record and a rescan of the logs present, so a resume on a machine
without the earlier logs still counts their spend.

A stop keeps the step and the process `failed`, which every reader already treats as
unfinished and resumable, and adds a `stopped` record to `process-status.yaml` with the
reason (`spend-cap` or `failure-rate`), the phase (`pre-dispatch` or `in-run`), the
numbers that decided it, and how many items were not dispatched.
`metaproc status` shows the run as `BUDGET-STOPPED` or `BREAKER-STOPPED`. A
budget-stopped run resumed with the same cap refuses again at the pre-dispatch check; a
higher cap continues it.
Neither the price nor the breaker enters the step fingerprint, so retuning either never
invalidates completed work.

### Item-Aligned Chains

`for_each.align: same_key` declares a step’s `needs` edge item-scoped rather than
step-scoped: this step’s task for item *k* waits only on the upstream task for item *k*.
Consecutive code steps carrying it form a chain that executes once per item instead of
once per step, so an item advances as soon as its own predecessor commits rather than
waiting for the slowest sibling.

`graph.item_aligned_chains` decides where this applies, and refuses more than it
accepts. Alignment requires that the upstream also fan out over the *same resolved
source*, because matching key strings across unrelated rosters is coincidence rather
than identity. A step needing anything outside the chain ends it, since that edge is
genuinely step-scoped.
Two steps aligning to one upstream leave both edges step-scoped: item-scoped forks are
meaningful but a linear chain cannot express one, and resolving it by first-wins would
make the result depend on step order in the spec.

Failure follows the same granularity.
An item failing partway through a chain skips its own remaining steps and touches no
sibling, so the chain finishes with partial coverage instead of blocking the graph.
Measured on a four-item run where one item fails at the second of three stages: under
the level walk no item completes the third stage, because the step failure blocks it
wholesale; under an aligned chain three of four complete.

Resume is per item and per step.
An item that finished the head but not a later step is still actionable, so the chain
discovers against the whole chain rather than the head and skips only the steps already
completed for that item.
Filtering on the head’s completion would drop such an item from the chain entirely and a
resumed run would silently do nothing for it.
Work that was in flight when a run died restarts, since it never committed.
The current level-walk integration and its two completion views are described in
[arch-execution-model.md § How Item-Aligned Resume Works Today](arch-execution-model.md#how-item-aligned-resume-works-today).

Absent `align`, nothing changes.
The edge stays step-scoped and the level walk executes it exactly as before, which is
the compatibility floor for every existing spec.

### Optional Preview Artifacts

Preview artifacts such as `{step-id}.items.yaml` are derived from the source and status
store. They are informational only, not authoritative execution state.

## Adapter Contract

Reference implementation details such as exact CLI flags belong in adapter-specific
documentation; the contract below is adapter-neutral.

### Interface and Capabilities

```yaml
adapter:
  type: claude-code-cli
  config:
    model: opus
    timeout_s: 1200
    budget_usd: 5.0
    tools: [Read, Write, Edit, Bash, Grep, Glob, WebSearch, WebFetch]
```

The adapter contract describes:

- input artifacts
- output artifacts
- instructions
- working directory
- runtime config
- optional workspace config
- event stream (including `tool_execution_start`, `tool_execution_end`, and
  `rate_limit_event` records consumed by
  [Tool-Use Observability](#tool-use-observability))
- final adapter metadata

### Reference Adapters

Every path that launches an agent seeds `Adapter.prepare_env` with `agent_seed_env()`
rather than a bare copy of the process environment: `run-process`, `run-parallel`, and
both `run-step` modes, plus the credential and tool-use probes that parse an agent’s
output. The seed forces terminal styling off (`NO_COLOR`, `FORCE_COLOR=0`,
`CLICOLOR`/`CLICOLOR_FORCE` off, `TERM=dumb`), because an agent’s transcript is
machine-read output and a styling banner has been misread as a step’s failure cause.
Adapters do not apply this policy themselves; they receive the seeded environment and
add their own keys to it.
A step’s authored `env` block is applied after `prepare_env`, so deliberate
configuration still wins; only the ambient operator environment loses.
The exception is a key the adapter itself sets there: an adapter that implements
`validate_step_env` names those keys, and planning treats each one an agent step’s `env`
sets like a rejected adapter-config key, dropped with a warning in non-strict
same-family planning and refused under `METAPROC_ADAPTER_STRICT` or across adapter
families. The Gemini adapter names its settings and system-prompt variables
(`GEMINI_CLI_SYSTEM_SETTINGS_PATH`, `GEMINI_CLI_SYSTEM_DEFAULTS_PATH`,
`GEMINI_SYSTEM_MD`, and `GEMINI_CLI_HOME` under `user` scope).

`command:` steps are deliberately excluded.
They run author-controlled programs rather than agent CLIs, and those programs may be
tuned to the ambient environment, so forcing `TERM=dumb` on them would be a broader
behavioral change than the transcript contract requires.

**Pinned CLI versions and drift detection:** Each CLI-backed adapter declares a pinned
version via `CliVersionSpec` in `adapters/cli_version.py` (`claude-code-cli`: `2.1.358`;
`codex-cli`: `0.177.4`; `gemini-cli`: `0.73.0`; `pi-cli`: `1.12.0`). Before executing
steps, `run-process` invokes each active adapter’s `preflight()` hook, which runs
`check_cli_version()` (cached once per process) and surfaces on-PATH version drift as a
prominent warning without blocking the run; adapter-specific
`METAPROC_SKIP_*_VERSION_CHECK` variables bypass the check in CI or test environments.

Registered adapters (in `ADAPTER_REGISTRY`):

- **`claude-code-cli`** (pinned `2.1.358`): Invokes `claude -p @<prompt>`. Supports
  model, effort, permission-mode, tools, max-budget, output-format, verbose, worktree,
  and strict-mcp-config flags.
  Three auth modes, resolved in this order:
  1. `ANTHROPIC_API_KEY` (pay-per-token; used on laptops and CI).
  2. Interactive login session at `~/.claude/` (personal-plan subscription; used on dev
     laptops after `claude login`).
  3. Personal-plan OAuth blob via Secret Manager on GCP Batch workers: the operator
     pushes the Keychain-held `~/.claude/.credentials.json` to Secret Manager with
     `metaproc claude-auth push`; dispatch binds `METAPROC_GCP_SECRET_CLAUDE_CREDS` →
     `CLAUDE_CODE_CREDS_JSON` through container-side hydration, and the adapter’s
     `bootstrap(home)` hook materializes the credential file on first use (see
     [arch-cloud-execution.md](arch-cloud-execution.md)).
- **`codex-cli`** (pinned `0.177.4`): Invokes
  `codex <top-level-flags> exec --json <exec-flags> <prompt_text>` (reads prompt file
  inline; no `@<file>` surrogate, mirroring Gemini’s pattern).
  Supports model (reviewed IDs in `config/model_catalog.py`, exposed through
  `CODEX_VALID_MODELS`), effort (via `-c model_reasoning_effort=`), sandbox
  (`read-only`, `workspace-write`, `danger-full-access`), approval_policy (`untrusted`,
  `on-failure`, `on-request`, `never`), permission_mode (`bypassPermissions` maps to
  `--dangerously-bypass-approvals-and-sandbox`; the other three map to explicit sandbox
  and approval pairs; the adapter never emits `--full-auto`), tools (`WebSearch` and
  `WebFetch` map to `--search`; `Bash`, `Read`, `Write`, `Edit`, `Grep`, and `Glob` are
  satisfied by the sandbox; unknown tools are debug-logged and dropped),
  `append_system_prompt` (inlined above the prompt body), `working_directory`
  (`-C <dir>` in the exec-flag group), and `config_overrides` (raw `-c key=value`
  passthrough with JSON-encoded values).
  Grammar-aware flag placement is load-bearing: `-a`/`--ask-for-approval` and `--search`
  are top-level-only and must precede `exec` or Codex rejects them with
  `unexpected argument`. Three auth modes.
  Codex 0.177.4 uses, in order, `CODEX_API_KEY`, then `CODEX_ACCESS_TOKEN`, then the
  stored login; `codex exec` never reads `OPENAI_API_KEY`:
  1. ChatGPT-plan OAuth blob at `$CODEX_HOME/auth.json` (default `~/.codex/auth.json`)
     with top-level `auth_mode: "chatgpt"` (Vehicle B; subscription-billed,
     free-per-request). Headless push requires `cli_auth_credentials_store = "file"` on
     the seeding laptop.
  2. `OPENAI_API_KEY` (Vehicle A; pay-per-token; primary path for laptops, CI, and GCP
     Batch workers). The adapter passes it to Codex as `CODEX_API_KEY` only when nothing
     else can log in: `CODEX_API_KEY` and `CODEX_ACCESS_TOKEN` are unset or blank, the
     effective `CODEX_HOME` has no `auth.json`, and every config layer Codex reads
     (system, user, project, legacy managed, `config_overrides`) selects the `file`
     credential store. When it cannot tell, it does not pass the key and logs why.
     The decision is made against the child environment after the step’s `env` is
     applied, so a step that names its own `CODEX_HOME` keeps that home’s login.
  3. GCP Batch Vehicle B via Secret Manager: `metaproc codex-auth push` pushes
     `~/.codex/auth.json` to Secret Manager; dispatch binds
     `METAPROC_GCP_SECRET_CODEX_CREDS` → `CODEX_CREDS_JSON` as a Batch container-side
     hydration binding; the adapter’s `bootstrap(home)` materializes
     `{home}/.codex/auth.json` (mode 0600, parent 0700), pops the env var to prevent
     child-process leaks, and rejects `apikey` blobs (API-key auth arrives as
     `OPENAI_API_KEY` directly).
     Event parsing uses the flat top-level `type` envelope Codex CLI emits: terminal
     events are `turn.completed` (success; carries `usage` inline: `input_tokens`,
     `cached_input_tokens`, `output_tokens`, and, where reported,
     `cache_write_input_tokens`) and `turn.failed` (failure; `error.message`).
     Intermediate `error` events are Codex-internal reconnect retries and not terminal.
     Log compaction strips `item.started`, `item.updated`, and known reconnect-noise
     `error` events while keeping `item.completed` (`agent_message`, `reasoning`,
     `command_execution`, `file_change`, `mcp_tool_call`, `web_search`, `todo_list`) and
     both terminal events.
- **`gemini-cli`** (pinned `0.73.0`): Invokes `gemini` in headless mode with the durable
  audit prompt streamed through stdin.
  The prompt path is not exposed to the model, so workspace ignore rules cannot block
  prompt delivery. The default native settings also set `respectGitIgnore: false`, so the
  agent’s own file tools can read ignored files anywhere in the workspace, not only
  declared runtime inputs; operators should treat the workspace, including files such as
  `.env`, as readable by a Gemini step.
  Supports model, permission-mode (`yolo`), output-format, and sandbox.
  Injects system prompt and native settings (thinking config, agent overrides) via temp
  files and env vars. Auth via `GEMINI_API_KEY`, Vertex AI, or OAuth.
- **`pi-cli`** (pinned `1.12.0`): Invokes `pi --mode json -p @<prompt>`, passing
  `--no-session` by default (omitted when `no_session_persistence: false`) and
  `--no-mcp` for tool isolation.
  Supports `--provider` (`anthropic`, `openai`, `google`, `google-vertex`, `deepseek`,
  `moonshot`, `vertex-maas`, plus Pi’s built-in `azure` and `amazon-bedrock`), `--model`
  (cross-provider roster), `--thinking`, `--tools`, `--append-system-prompt`, and
  `--verbose`. Auth via `~/.pi/agent/auth.json` (from `pi /login`), provider-specific
  env vars, custom provider config in `~/.pi/agent/models.json` (supports shell commands
  for dynamic token minting), or injected `api_key` from the harness (for `vertex-maas`
  per-batch token injection via `METAPROC_PI_API_KEY`). Event parsing extracts usage
  from `agent_end` events; log compaction strips streaming noise while preserving
  thinking chains.

Authoritative step success must still be defined by:

- declared artifacts
- emitted runtime records
- harness validation

Not by conversational state in a parent agent.

#### Pi CLI Adapter: Multi-Provider Model Dispatch

The Pi adapter enables running the same process spec against models from multiple
providers without changing process definitions.
The adapter maps the framework’s `provider` and `model` config fields to Pi’s
`--provider` and `--model` CLI flags.

Valid models span Pi’s built-in provider families and the custom providers in the
packaged `pi-models.default.json`. The authoritative list is
`known_model_ids("pi-cli")`, which combines the reviewed Pi built-in IDs in
`src/metaproc/config/model_catalog.py` with the packaged catalog:

- **Anthropic:** `fable`, `opus`, `sonnet`, `haiku`, and full IDs such as
  `claude-opus-5-6`, `claude-sonnet-5-6`, `claude-fable-5-2`, `claude-opus-5-5`,
  `claude-sonnet-5-5`, and `claude-haiku-5-5`.
- **OpenAI:** Built-in `gpt-6.3-astra`, `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-sol`,
  `gpt-6.1-terra`, `gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-sol`,
  `gpt-5.6-terra`, `gpt-5.6-luna`, and `gpt-5.5` (with packaged context-window and
  post-promo `gpt-5.6-sol` cost overrides).
- **Google (`google-vertex`):** Built-in `gemini-4-argon`, `gemini-4-carbon`,
  `gemini-4-hydrogen`, `gemini-4-neon`, `gemini-3.8-flash`, `gemini-3.7-flash`,
  `gemini-3.6-flash`, `gemini-3.5-flash`, `gemini-3.5-flash-lite`,
  `gemini-3.1-flash-lite`, `gemini-3-flash-preview`, `gemini-3.1-pro-preview`, and
  `gemini-3.1-pro-preview-customtools`, plus the packaged `gemini-helium`. Gemini 3.6
  Flash and Gemini 3.7 Flash shut down on Vertex on 2027-01-28 (Vertex restricted 3.6
  Flash access for new and inactive projects on 2026-11-19).
  [Gemini 3.6 Flash availability](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-6-flash).
- **DeepSeek:** `deepseek-flash` (`DeepSeek-V4.1-Flash-1214`) and `deepseek-v4-pro`.
- **Moonshot (packaged custom provider):** `kimi-k3.2-flash`, `kimi-k3.1-pro`,
  `kimi-k3.1-pro-highspeed`, and `kimi-k3`.
- **Vertex AI MaaS (packaged custom provider):** `zai-org/glm-5.2-maas`,
  `deepseek-ai/deepseek-v4.1-flash-maas`, and
  `deepseek-ai/deepseek-v4.1-flash-1017-maas`.

Accepted providers are the entries of the registry in `src/metaproc/config/providers.py`
(`anthropic`, the default, plus `openai`, `google`, `google-vertex`, `deepseek`,
`moonshot`, and `vertex-maas`) and Pi’s built-in `azure` and `amazon-bedrock`. A custom
provider defined in `~/.pi/agent/models.json` can serve any OpenAI-compatible endpoint
once it has a registry entry.

##### Vertex AI MaaS Custom Provider

**Design rationale (authoritative mechanism in
[arch-cloud-execution.md](arch-cloud-execution.md) and
[arch-authentication.md](arch-authentication.md)):** Third-party models in Vertex AI
Model Garden (GLM-5.2, DeepSeek V4.1 Flash) expose an OpenAI-compatible endpoint that Pi
connects to via a custom `vertex-maas` provider in `models.json`. The packaged `apiKey`
is a shell command that prints the token Metaproc supplies; Metaproc injects a fresh
`google.auth` access token per batch (**not per item**) and Pi sends it as
`Authorization: Bearer <token>`. This is why the framework treats `vertex`-prefixed
providers specially in the adapter: it resolves the token once via `resolve_gcp_token()`
and writes it into each item’s `runtime_config`, instead of leaving the operator to
refresh tokens manually.
Failure raises an exception; there is no degraded fallback path.

This indirection is what makes multi-model evaluation work without per-model operator
setup: the same process spec runs with different adapter config overrides at invocation
time.

## QA and Validation

QA is a **domain concern**, not a framework feature.
Metaproc provides the execution substrate, including handler invocation, `.state/`
recording, and dependency ordering, but has no opinion on check taxonomies, severity
models, or report formats.

Domains implement QA as ordinary `mode: code` step handlers.
A downstream package owns its QA end-to-end: contracts, check rules, reporting, and any
CLI handler. For example, a package can expose `example_plugin.qa.handler:check` and
reference it from a `qa-check` code step.

This follows the three-layer model:

1. **Metaproc** (layer 1): orchestration, contracts, state, resumability
2. **Shared process libraries** (layer 2): reusable validation patterns, extracted when
   a second domain proves the need
3. **Domain code** (layer 3): specific checks, report formats, severity rules

Check taxonomies, severity models, and report formats stay in the domain layer rather
than the framework.

Failure handling splits along the same seam, and the dividing line is worth stating
because both halves are easy to put in the wrong layer:

> **The framework owns what a failure does to execution.
> The domain owns what a failure means.**

Retrying, failing a step, and aborting a run are framework business because only the
framework can perform them.
Severity, ownership, and taxonomy are the domain’s, and the framework should be unable
to read them even when it stores them on the domain’s behalf.

### Failure Layers as Implemented

The concepts doc’s failure layers (operational, contract, domain) map onto two
classifiers and one enum:

- **`FailureClass`** is the per-item class: `rate_limited`, `quota_exhausted`,
  `server_error`, `timeout`, and `crash` are the operational layer; `invalid_output` is
  the contract layer’s single entry, subdivided by `OutputFailureKind` (missing, empty,
  unreadable, structural, semantic); `unknown` is the unrecognized remainder.
- **`classify_error`** decides operational retriability from the rendered error string:
  a permanent blocklist first, a transient list second, bare `exit code N` retries, and
  wholly unrecognized text fails.
  It survives for records written before structured failures existed; contract failures
  should route through `classify_output_failures`, which reads what refused the output
  instead of the sentence describing it.
- Unknown operational failures default to non-retriable, which is the deliberate reading
  of the concepts doc’s rule: silently retrying an unrecognized failure hides a new
  failure mode.

Handling follows the class: retriable classes retry per `RetryPolicy` on the pool path.
A per-minute quota refusal lowers or holds the run pool’s provider ceiling; other
`quota_exhausted` failures (hard caps, a capped credential, a full disk) do not move it.
A per-minute quota refusal retries at most `MAX_QUOTA_RETRIES_DEFAULT` (3) times within
the declared budget; an agent step waits at least `QUOTA_RETRY_MIN_BACKOFF_S` (60
seconds) first, while a mapped code step keeps its policy backoff, because its items run
in sequence. A quota failure with a named reset time also pauses submissions until then
rather than burning attempts against a closed window.

The execution paths apply these policies at different boundaries.
Scalar agent steps classify operational and output failures, report each to the run pool
as mapped agent steps do, and retry within the resolved budget.
Mapped code steps and aligned code chains apply each step’s declared `fan_out.retry`
budget to retryable contract failures.
Scalar code steps run once.
Pool status counts some failure classes, but `invalid_output` remains a single bucket
and run-level step summaries do not retain item failure classes.

`on_invalid: fail_run` fails the item permanently, just as `fail` does, and does not
stop sibling work (`requires_run_abort` exposes the declaration).

### Cause Preservation at Aggregation Boundaries

> **No aggregation boundary may discard a cause it received.**

An **aggregation boundary** is any point where one record about many things replaces
many records about one thing.
A step summarizing its items is one, a run summarizing its steps is one, and so is a
serializer that omits a field or a typed model that ignores a key it did not declare.
Each is free to summarize.
None is free to summarize a cause down to nothing, because the layer above it has no
second source.

This is the implementation half of the placement rule in
[process-framework-theory.md](process-framework-theory.md): a failure is not explained
until it is placed, and it can only be placed where the cause survived the trip upward.
A summary reporting how many items failed, without what refused them, leaves an operator
to reconstruct by hand something the framework already knew and then discarded.

A summarizer satisfies the invariant by carrying one of three things: the causes
themselves, a count bucketed by `FailureClass` or `OutputFailureKind`, or an explicit
pointer to the records that hold them.
An absent optional value may be omitted.
A populated cause must survive as detail, a classified count, or a usable reference; an
undeclared model field must not silently discard it.

**The run-level step record:** A failed step recovers its durable task causes before
writing `process-status.yaml` and `step_fail`. Scalar tasks retain the recorded error
regardless of adapter or step mode; scalar composites retain their child step errors.
Mapped tasks summarize the current `run-plan.yaml` item roster, count distinct recorded
causes, and exclude retained directories outside that roster.
Command and handler errors end with their own attempt’s `log:` or `traceback:` path, so
the count compares causes without that suffix; each item’s status keeps its full error.
For example, two timeouts among three items produce
`2 of 3 items failed (2 x timeout after 600s)`. The summary lists at most five causes,
most frequent first, within 4,000 characters, and reports the remainder as
`and K more causes (N items)`. An item-aligned chain uses the same aggregation for each
failed member, and absent downstream items carry the recorded upstream cause in their
fan-in outcomes. This reporting does not change the chain’s reached-item completion
policy.

Expected executor refusals propagate as `CLIError` until the orchestrator writes their
step failure. An input, credential-binding, quota, or slot refusal before launch creates
no attempt record. If an attempt already exists, such as a manual step waiting for an
acknowledgment, its running state becomes failed with the actual error.
This path also covers failures during item-chain setup.
Mapped agent and composite steps check every actionable item’s inputs before launching
any of them, so a missing input there refuses the step and names the item.
A mapped code item checks its own inputs as it starts, and a refusal is that item’s
failure: it records failed status and a `permanent` attempt carrying the refusal, its
siblings continue, and the step summary and fan-in outcomes attribute the cause to it.

A composite preserves a child’s error rather than returning a bare failed boolean.
Process-level output validation records each resolved artifact’s `output`, `path`,
`kind`, and `message`; mapped composites write that evidence to their item status for
fan-in consumers. An invalid declaration with no resolved artifact retains its error
without inventing a path or validator result.
Both root and child scopes record output-boundary failure in their own process status,
so completed child steps cannot make a failed output contract appear successful.

`metaproc status` retains all failed step summaries in the run error.
When emitted, `process_complete.errors` carries the same mapping; older events without
the field have an empty mapping and require their step events or task records for
detail. A missing error or roster is explicitly reported as unavailable rather than
inferred from a numeric exit code or omitted as an empty successful result.

**The typed event reader:** `RunPoolEvent` includes lifecycle, quota-pause,
quota-backoff, pressure, and health-sample events.
The pressure and concurrency models retain the controller ceilings, effective target,
and bottleneck written to the log.
Optional fields allow older records without those measurements to remain readable.
The reader still skips malformed records and unknown event types, so a new writer event
or field must update the typed contract and its writer-to-reader tests together.
Health samples live in the separate `health.jsonl` stream; including their type does not
merge the two files.

**Admission:** `host_slot_acquired` is written after a RunPool slot is taken.
Both the RunPool and scalar launch paths write `host_admission_denied` once on the first
unsuccessful slot scan, with `reason: no_available_slot` and `decision: wait`. A
terminal refusal records the actual `timeout` or `unavailable` reason, exception
message, and `waited_s`, the seconds that acquisition spent before the refusal.
A pool configured to fail open, as `run-process` configures its run-owned pool, and the
scalar path both record `decision: bypass` when they launch without a slot; any other
pool records `decision: fail`. Every refusal identifies the namespace, configured limit,
and launch label. `metaproc pool events --type host_admission_denied --summary` counts
them by decision and reason and totals the terminal wait seconds.
No occupied-slot count or successful admission is inferred from these records.
A scalar-path wait that ends in a slot has no closing record or duration, so a wait
event alone does not establish the eventual outcome.
The governor records `consecutive_normal` and `consecutive_elevated` on each
`pressure_check` and `health_sample`, including a sustained `elevated` hold with no
capacity change. `concurrency_adjust` is emitted only when capacity changes.
Zero counters are recorded; absent historical measurements remain optional.

### Plugin System

The plugin system separates generic framework concerns from domain-specific logic.
Domains register their types and conventions through a protocol-based registry.

#### Plugin Protocol

```python
class MetaprocPlugin(Protocol):
    name: str
    def register(self, registry: PluginRegistry) -> None: ...
```

`PluginRegistry` (in `src/metaproc/plugins/protocol.py`) exposes 13 registration hooks:

- **`register_softschema(binding)`:** Register a SoftSchema `Contract` (model, contract
  ID, envelope key, profile, and status).
- **`register_envelope(doc_type, model)`:** Register a Pydantic model by document
  envelope key (for example, `prediction:` or `items:`).
- **`register_terminal_statuses(statuses)`:** Register additional terminal progress
  statuses alongside `completed` and `cached`.
- **`register_process_rule(rule)`:** Register a custom `ProcessRule` validator for
  process specs.
- **`register_compare_defaults(fields, envelope_key)`:** Register default fields and
  envelope keys for cross-variant `compare-matrix` reports.
- **`register_viz_decorator(predicate, decorate)`:** Register a visual node decorator
  that adds badges, icons, accents, or tooltips during `VizModel` rendering.
- **`register_adapter_config_transform(transform)`:** Register a per-step adapter
  configuration transform applied during planning.
- **`register_execution_env_transform(transform)`:** Register an execution environment
  transform applied before subprocess launch.
- **`register_resource_event_source(source)`:** Register a consumer-owned
  `ResourceEventSource` for discovering and extracting typed `ResourceEvent` records.
- **`register_tool_profile_source(source)`:** Register a consumer-owned
  `ToolProfileSource` for aggregating external tool-wrapper logs into `ToolRunProfile`
  summaries.
- **`register_bootstrap_env(defaults)`:** Register default environment variables for
  container bootstrap.
- **`register_shell_command_classifier(classifier)`:** Register a custom classifier for
  shell commands in trace extraction.
- **`register_quality_directives(directives)`:** Register step-scoped quality directives
  evaluated by trace quality views.

The registry does not carry process-embedded form metadata hooks.
Template directories and other domain dependencies are ordinary declared files, not
plugin-side conventions.

#### Discovery

Two-phase plugin discovery:

1. **Standard entry points:**
   `importlib.metadata.entry_points(group="metaproc.plugins")` for installed packages.
2. **Workspace fallback:** Walks up from CWD to find the workspace root
   (`pyproject.toml` with `[tool.uv.workspace]`), scans all workspace members for
   `metaproc.plugins` entry points, and loads them via `importlib.import_module`.

The workspace fallback ensures plugins work when running `uv run --project metaproc`
without `--all-packages`.

#### Example Plugin Registration

The fictitious downstream plugin (`example_plugin.metaproc_plugin`) registers:

- SoftSchema `Contract` bindings via `register_softschema`
- Envelope models via `register_envelope`
- Terminal progress statuses via `register_terminal_statuses`
- Compare-matrix defaults (direction, move_pct, position_type, allocation) via
  `register_compare_defaults`
- Any consumer-specific tool-profile or resource-event sources via
  `register_tool_profile_source` and `register_resource_event_source`

Entry point declaration in `pyproject.toml`:

```toml
[project.entry-points."metaproc.plugins"]
example = "example_plugin.metaproc_plugin:plugin"
```

## Robustness Subsystems

These subsystems handle the realities of running hundreds of agent subprocesses against
external APIs. They are all harness-owned; agents never interact with them directly.

### Retry System

The retry system classifies subprocess failures as **retryable (transient)** or
**permanent** and automatically retries transient failures with exponential backoff.

#### Error Classification (Retry Verdict)

A subprocess is opaque—its exit code is always 1 for failures—so for anything it
reports, the error string from `status.yaml` is the only signal there is.
`classify_error()` reads it and owns rules 1–3 and 5 below.
Rule 4 is the exception: an output failing its contract is refused by the framework
itself, which holds a structured record (`OutputFailure`) and does not parse its own
prose back; `classify_output_failures()` owns rule 4.

1. **Permanent patterns** (checked first): `enospc`, `enomem`, `quota`,
   `permission denied`, `billing`, `credits`, `monthly usage limit`, `monthly limit`,
   `out of extra usage`, `out of usage`, `exit code 137`, `exit code 143`, `cancelled`,
   `unexpected status 401`, `missing bearer`, `unexpected status 400`,
   `unexpected status 403`, and `unexpected status 404` always produce `FAIL`. A
   per-minute quota refusal (`tpm quota`, `rpm quota`, `tokens per minute`,
   `requests per minute`, `per_minute` or camel-case `PerMinute`, `no spare capacity`,
   `RetryableQuotaError`) is exempt from `quota` alone and produces `RETRY`, unless it
   also names a daily (including camel-case `PerDay`), monthly, billing, credit, or
   `TerminalQuotaError` limit.
2. **Transient patterns:** `timeout`, `stalled`, `rate limit`, `too many requests`,
   `429`, `truncated_headers`, `gcloud auth`, `unavailable`, `500`,
   `internal server error`, `api_error`, `503`, `502`, `504`, `deadline exceeded`,
   `deadline_exceeded`, `econnrefused`, `econnreset`, `connection`, and `log_runaway`
   produce `RETRY`.
3. **Bare “exit code N”:** Defaults to `RETRY` (most are transient API errors).
4. **Output validation failure:** Decided from the structured `OutputFailureKind` record
   by `classify_output_failures()`, not from the error string (a legacy substring check
   remains in `classify_error()` only for pre-structured status records).
   `missing`, `empty`, and `unreadable` (plus framework repeat invariants
   `repeat.fresh_output` and `repeat.until`) produce `RETRY`, because another attempt
   may produce what this one did not; `structural` and `semantic` produce `FAIL`,
   because a document the contract refuses will be refused identically.
   An output’s `on_invalid` overrides its own failures.
5. **Default:** `FAIL`.

#### Failure Classification (Failure Reason)

Separately from the retry verdict, `classify_failure()` categorizes the *reason* for
failure into a seven-member `FailureClass` enum for observability and aggregation:

| FailureClass | Patterns |
| --- | --- |
| `QUOTA_EXHAUSTED` | `monthly usage limit`, `monthly limit`, `quota`, `out of extra usage`, `out of usage` (checked first) |
| `RATE_LIMITED` | `rate limit`, `too many requests`, `429` |
| `TIMEOUT` | `timeout`, `stalled`, `deadline exceeded`, `deadline_exceeded`, `log_runaway` |
| `SERVER_ERROR` | `unavailable`, `500`, `internal server error`, `api_error`, `503`, `502`, `504`, `econnrefused`, `econnreset`, `connection`, `truncated_headers`, `gcloud auth` |
| `INVALID_OUTPUT` | `output validation failed` |
| `CRASH` | bare `exit code ` or `command exit code ` |
| `UNKNOWN` | default |

Failure classes are recorded per item in `status.yaml` and `TaskAttemptRecord`. In
`RunPoolStatus`, `FailureCounts` aggregates six counters (`rate_limited`,
`server_error`, `timeout`, `invalid_output`, `crash`, and `unknown`); `QUOTA_EXHAUSTED`
is tracked through per-item records and `ControllerStatus.quota_hold_remaining_s` rather
than a separate `FailureCounts` field.
This surfaces in `pool status` and in NFS error detail extraction for cloud workers.

#### Retry Policy

`RetryPolicy` is a Pydantic model with four fields, retrying by default:

| Field | Default | Purpose |
| --- | --- | --- |
| `max_retries` | 12 | Maximum retry attempts per item |
| `initial_backoff_s` | 5.0 | First retry delay |
| `backoff_multiplier` | 1.5 | Exponential multiplier |
| `max_backoff_s` | 600.0 | Backoff cap |

Backoff: `initial_backoff_s * (backoff_multiplier ^ (attempt - 1))`, capped at
`max_backoff_s`. Content failures (`INVALID_OUTPUT`) re-run the authored prompt against
the same inputs with the latest structured validation facts appended.
The original prompt remains an exact prefix; output, kind, path, contract, invariant,
location, and message are JSON-quoted in a framework-authored correction section.
The section bounds individual values, total size, and failure count so a pathological
validator result cannot consume the next attempt’s context window; it records how many
failures were omitted.
JSON-escaped values have their own rendered-size ceiling, so control-heavy text cannot
crowd every actionable coordinate out of the section.
Subprocess and transport failures never create or replace this section because they
produced no validation facts; a later retry retains any still-pending feedback from an
earlier content failure.
The content-failure budget is capped separately at `MAX_CONTENT_FAILURE_RETRIES_DEFAULT`
(3) however large `max_retries` is.
A per-minute quota refusal is capped the same way at `MAX_QUOTA_RETRIES_DEFAULT` (3),
because each retry relaunches a full agent session; the mapped reset-clock wait keeps
the declared `max_retries`, since it waits out a named reset instead of relaunching into
the window that refused it.

#### Policy Resolution

The retry policy resolves through a priority chain:

1. `--no-retry` CLI flag (disables retry entirely)
2. `--max-retries` CLI override
3. step-level `for_each.retry`
4. process-level `defaults.retry`
5. `RetryPolicy()` (framework default: on, `max_retries=12`)

A spec that declares no `retry:` block therefore still retries.
A step that must fail fast opts out per output
(`on_invalid: {missing: fail, empty: fail, unreadable: fail}`) or per policy
(`retry: {max_retries: 0}` under `defaults`).

#### Log Error Extraction

`extract_log_error` reads the last 30 lines of a subprocess JSONL log in priority order:
structured terminal failure events (Pi `agent_end` `errorMessage`, Codex `turn.failed`
`error.message`, or `status: "error"` records), then non-success terminal `result`
records (as emitted by Gemini CLI), and finally trailing non-JSON stderr lines written
after the last structured record (so startup banners are never mistaken for failure
causes). The extracted summary enriches the status error string fed to `classify_error`.

#### Integration

The retry scheduler is orchestrator-owned in `run_parallel._run_agent_pool`. Three
structures coordinate scheduling:

1. **`not_started`** (`deque`): First-pass items awaiting their initial submission.
2. **`active`** (`dict[Future, shared]`): Items currently running in the pool.
3. **`retry_heap`** (min-heap keyed by `ready_at`): Failed items awaiting backoff.

When a pool slot opens, `_fill_pool` prioritises retry-due items over untouched
first-pass items; retries interleave with the first pass rather than waiting for an
entire batch to complete.
Each item tracks its own `attempt_number` in its `shared` dict; the retry index passed
to `compute_backoff` is `attempt_number - 1` (first retry = index 1 =
`initial_backoff_s`). An item also carries its latest `output_failure_feedback`. The
scheduler replaces that field only after a retryable validation failure, and
`_build_prepare_launch` appends it to the next attempt’s resolved prompt.
A transient retry before any content failure therefore receives the original prompt
unchanged.
Attempt-numbered prompt snapshots preserve what each launch received even when
zero-backoff retries start within the same second.

The loop condition `while not_started or active or retry_heap` guarantees liveness:
items in backoff are never lost even when `active` is temporarily empty.
`asyncio.wait(FIRST_COMPLETED)` drives completion-order processing, with timeout derived
from the earliest `retry_heap` entry to wake up promptly for due retries.

Non-fan-out agent steps run the same content-failure loop inline in
`run_process._execute_agent_step`: declared outputs are repaired, conformed, and
validated after each attempt
([Agent-Artifact Repair Passes](#agent-artifact-repair-passes)),
`classify_output_failures` reads the structured failure record against the output’s
`on_invalid`, and retryable verdicts re-run the step under the `INVALID_OUTPUT` cap with
the same correction section used by fan-out retries, recording `attempt: N` in the
step’s status. Nonzero exits and subprocess timeouts use the same classification,
backoff, credential checks, and `max_retries` budget as fan-out failures.
The log tail is folded into nonzero-exit errors; timed-out attempts retain the timeout
cause and a retryable disposition even when the budget is exhausted.
A timeout is never accepted as a successful shutdown based on the agent’s success claim
or existing outputs.
Write-boundary violations stay terminal on this path.

The pool exposes `record_retry_scheduled` and `record_retry_consumed` methods that
maintain a `pending_retries` counter in `runpool-status.yaml`. Observability consumers
(`scan_run_status`, `wait_for_completion`, `metaproc pool status`) use this counter and
`is_pool_alive` to determine whether a run is still active.

### Log Compaction

Log compaction (`logutil/compaction.py`) strips redundant streaming events from CLI
JSONL log files while preserving all information needed for debugging, cost tracking,
and the browser.

#### When It Runs

- **Automatically:** After each subprocess exits via `try_compact_log()` (best-effort;
  never fails the run), which compacts streaming noise and then runs `gzip_text_path`
  when the sealed file meets the compression threshold.
- **Manually:** Via the `compact-logs` CLI command (single file or recursive directory).

Recursive sweeps (`compact_logs_path` and `_walk_jsonl_files`) skip `.logs/native/` so
externally owned CLI session transcripts are never modified.

#### Adapter-Aware Compaction

- **Pi CLI** (`_compact_pi`): Drops `message_update`, `message_start`,
  `tool_execution_update`, `turn_start`, and `turn_end` events.
  Keeps `session`, `agent_start`, `agent_end`, `message_end`, `tool_execution_start`,
  `tool_execution_end`, `auto_retry_start`, `auto_retry_end`, and anything unrecognized
  (safe default). For **thinking preservation**, the last `message_update` before each
  `message_end` is buffered; if that update carries thinking content and `message_end`
  does not (DeepSeek and GLM style), a synthetic `message_final` event is emitted.
  Models whose `message_end` already carries thinking emit no duplicate `message_final`.
- **Codex CLI** (`_compact_codex`): Drops `item.started`, `item.updated`, and known
  reconnect-noise `error` events.
  Keeps `thread.started`, `turn.started`, `item.completed`, `turn.completed`, and
  `turn.failed`.
- **Claude and Gemini:** Pass-through (no events dropped).

#### File Safety

Uses atomic write with backup (`atomic_output_file` with `.bak` suffix).
The backup is removed on success unless `--keep-original` is passed.

#### Idempotency

A compaction header (`{"type": "compaction", "version": 1, ...}`) is prepended.
Files already starting with this header, as well as already-compressed `.jsonl.gz` and
`.jsonl.zst` files, are detected as already compact and skipped.

#### `CompactionResult`

Reports `path`, `adapter`, original and compacted size and line counts, and
`already_compact`, plus computed `lines_removed`, `bytes_saved`, and `reduction_pct`.

### Memory Pressure Monitoring

Cross-platform memory pressure measurement with no external dependencies.
Provides a normalized `MemoryPressure` reading used to gate launches.

#### Pressure Levels

| Level | Available Memory | Concurrency Action |
| --- | --- | --- |
| `NORMAL` | >25% | ramp concurrency up |
| `ELEVATED` | 15–25% | hold current concurrency |
| `HIGH` | 8–15% | reduce |
| `CRITICAL` | <8% | do not launch new work |

The thresholds sit lower than intuition suggests, deliberately.
A workstation running a browser and an editor idles around 30–50% available, and
treating that as cause for caution would hold concurrency down during normal operation.
`_classify_available` in `osutils/memory_pressure.py` is the source of truth.

#### Platform Backends

- **macOS:** Budgets from `vm_stat` reclaimable pages (free, inactive, and purgeable)
  over `hw.memsize`, using the page size `vm_stat` reports.
  `kern.memorystatus_level` is read alongside it and carried as `alarm_pct`, never as
  the budget: it counts active pages, so it runs roughly 2× the reclaimable figure.
  Swap comes from `vm.swapusage`. See
  [memory-accounting-reference.md](https://github.com/jlevy/metaproc/blob/main/docs/memory-accounting-reference.md).
- **Linux:** Computes `MemAvailable / MemTotal` from `/proc/meminfo`. Optionally refines
  using PSI (Pressure Stall Information) from `/proc/pressure/memory`: if
  `psi_some_avg10 > 5`, the PSI-derived percentage replaces the meminfo estimate when
  lower.
- **Unsupported platforms:** `measure()` raises `UnsupportedTelemetryPlatformError`. A
  pool that cannot read memory does not guess at a safe-looking number and launch
  anyway.

#### Integration

Memory pressure is consumed in one place: `RunPool._monitor_loop`, which samples on
every tick and passes the resulting level to `_adjust_concurrency`. There is no
per-batch check in `run_parallel` and no pause on CRITICAL; CRITICAL reduces the memory
ceiling by 50% on each tick, and the reduction is non-preemptive, so processes already
running are left alone and the narrower ceiling applies to what launches next.

The level is the only thing that crosses that boundary.
`_adjust_concurrency` never sees a byte count, which is why a starting estimate made
from a wrong budget is not corrected by later sampling.
See [arch-runpool.md](arch-runpool.md) for the policy table and the ramp factors.

### Pre-Flight Checks

`engine/preflight.py` validates system and cloud prerequisites before launching work.
Each check returns a `(passed: bool, message: str)` tuple.

#### Checks

- **Local disk space (`check_disk_space`):** Requires at least 5.0 GB free by default
  via `shutil.disk_usage` (overridable via `METAPROC_PREFLIGHT_MIN_DISK_GB`).
  `check_disk_space_for_batch` sizes the required budget for multi-lane, multi-item
  batches (`n_lanes × n_items × per_item_mb + headroom_gb`).
- **GCP access token (`check_gcloud_auth`):** Resolves a GCP access token via
  `google.auth` (`resolve_gcp_token`). Included by
  `run_preflight(*, needs_gcloud: bool = False)` when `needs_gcloud=True` (for example,
  `pi-cli` with a Vertex provider).
- **Cloud dispatch checks (`run_cloud_preflight`):** Validates `METAPROC_GCP_PROJECT`,
  configured service account, `METAPROC_GCP_CONTAINER_IMAGE`, machine type, integer
  dispatch resource knobs (boot disk, max duration, CPU, memory), Application Default
  Credentials (`check_adc`), Filestore server config (`check_filestore_config`), and the
  `gcloud` CLI. Remote VMs also have `check_filestore_mount` to confirm the NFS mount is
  present and writable.
- **Non-fatal cloud warnings (`run_cloud_preflight_warnings`):** Checks whether the
  tracked Git branch has local Metaproc source edits ahead of `origin/main` without
  `METAPROC_WHEEL_GCS` set, warning before Batch dispatch runs the image-baked wheel.

#### Integration

`run_preflight()` is called from `run_parallel` before launching items (skipped in
dry-run); `run_cloud_preflight()` and `run_cloud_preflight_warnings()` run before
`--cloud` Batch submission.
Failing hard checks abort launch with `CLIError`.

### Log Size Guardrails

Runaway agent logs (for example, from an SSE streaming anomaly that emits redundant
delta payloads) are guarded by two complementary mechanisms.

#### Live Enforcement in RunPool

Each managed process can specify `max_log_bytes` on its `ProcessConfig`. On every
monitor tick, `RunPool._monitor_loop` inspects the active log size via `check_log_limit`
(`runpool/monitor.py`). When `log_size > max_log_bytes`, the pool terminates the process
group with `kill_reason = "log_limit"` so runaway output cannot exhaust host or
Filestore disk space.

#### Standalone Streaming-Anomaly Inspection

`logutil/compaction.py` also provides `check_log_runaway(log_path)` as a standalone
log-inspection helper for diagnosing streaming anomalies (where normal Pi CLI logs emit
roughly 2 KB per output token, while a streaming anomaly can inflate logs to megabytes
per token). It checks two thresholds:

- `LOG_RUNAWAY_SIZE_FLOOR = 100 MB` (files below this return `None`)
- `LOG_RUNAWAY_BYTES_PER_TOKEN = 500 KB/token` (ratios above this flag
  `is_runaway=True`)

`check_log_runaway` counts cumulative output tokens across `message_end` events and
returns a `LogRunawayCheck` (or `None` when below the size floor or before any message
completes). It is safe to call on an actively appended log; `run_parallel` does not poll
it automatically during execution (live enforcement relies on `RunPool`’s
`max_log_bytes` limit).

### Agent-Artifact Repair Passes

Two passes run over a freshly emitted agent artifact, in order, before its declared
outputs are validated.
They answer different questions and are deliberately kept apart: repair asks whether the
document is YAML at all, conform asks whether it says the types its contract names.

Both are scoped to **agent-authored outputs only**, which is two call sites and no
others: `run_parallel._handle_success`, where the agent fan-out lands a successful item,
and `run_process._execute_agent_step`. Neither runs on a code branch—not
`run_process._execute_code_step`, and not `run_parallel`’s own `mode: code` batch loop.
A code handler builds its artifact from typed values through a real writer, so a
document that will not parse there is a bug in the handler, wrong for every item rather
than for this one, and repairing it would launder a serializer defect into a clean run.
Any `mode: code` handler emitting unparsable frontmatter leaves the file byte-identical
and fails the item.

Both resolve a declared output path through the shared
`validation.resolve_output_fpath`, so every pass over an output names the same file.
Path resolution is shared; existence probing is not.
Both rewriting passes read and write plain text, so neither follows validation’s
compressed sibling, and a compressed artifact is validated without being repaired or
conformed.

#### Pass 1: YAML Frontmatter Auto-Repair

Addresses a specific LLM output failure mode: unquoted colons in YAML values (for
example, `detail: Strong beat (Note: actually Q1 not Q2)`) that YAML parsers interpret
as nested mappings.

`repair_frontmatter_file(path)`:

1. Extract frontmatter between `---` markers.
2. Try `_ruamel_safe_load`. If it succeeds, return (no repair needed).
   The pre-check uses the downstream validator’s parser so `ruamel.yaml` and the repair
   check never disagree.
3. Scan each line for `key: value` patterns where the value contains unquoted `: `.
4. Wrap problematic values in double quotes (escaping internal quotes).
5. Verify the repaired YAML actually parses.
   If not, skip (no write).
6. Write back the repaired content.

#### Pass 2: Contract-Directed Scalar Conform

Addresses the failure mode a parseable document still has: a YAML plain scalar carries
no type marker, so a brand genuinely named `1850` arrives as an integer and fails a
`type: string` contract.
An agent writing frontmatter by hand has no serializer in the path to quote it.

`conform_declared_outputs(item_dir, outputs, variables=..., registry=...)`, in
`engine/schema_conform.py`, borrows both halves rather than reimplementing either:

1. **The contract’s own model says what is wrong:** The payload is validated with the
   same Pydantic model that will judge it seconds later, and the only errors acted on
   are `string_type`—Pydantic’s way of saying a string belongs here and something else
   arrived. Unions that already accept the value, explicit nulls, missing fields, shape
   mismatches, and genuinely wrong values are reported under other error types and pass
   through untouched. No second opinion about the schema is kept here to drift from the
   first, and shapes a hand-rolled schema walker would miss—`dict[str, X]`, tuples,
   optional unions—come free.
2. **The document’s own serializer says how to write it:** The frontmatter is loaded
   round-trip, each offending scalar is replaced by its own source text as a string, and
   the document is written back through the same `new_yaml` serializer everything else
   writes with. The emitter decides quoting; handing it `"1850"` is what makes it write
   `'1850'`.

One direction only: a scalar becomes a string where the contract asks for one, and
nothing else changes.
Round-trip mode preserves comments, key order, quoting style, anchors, line endings, and
the notation of every scalar the pass does not touch, so a one-scalar correction is a
one-line diff on a published artifact.
Two notations are not recoverable from the round-trip value: a boolean’s spelling and an
integer’s leading `+`.

A related normalization runs at *read* time rather than write time:
`validation.normalize_for_structural_pass` converts dates, decimals, and UUIDs to their
serialized form so validation judges the document the schema describes.
That makes a run fair; the conform pass writes the correction to disk so the published
artifact is right for readers who do not run Metaproc’s normalizer.

### Tool-Use Observability

Per-call telemetry for the tool-calling surface: which tools a variant invoked, how many
calls failed with which signature, whether provider-native web search was enabled, and
how many provider rate-limit events blocked the workflow.
Consumed by `write_usage_report` ([Usage and Cost Tracking](#usage-and-cost-tracking)).

**Terminology:** *Native web search* is the provider-neutral term for a model invoking
its built-in web-retrieval path outside a consumer-wrapped tool surface: Vertex Gemini
grounding, Anthropic `web_search_*`, OpenAI `web_search_preview`, and similar paths.
*Grounding* is Vertex’s name for its specific path (and the `groundingMetadata` response
field); reserve it for Vertex-specific references.

#### Data Sources

Two complementary log layers feed tool-use telemetry:

1. **Plugin-registered tool-wrapper logs:** Downstream tool wrappers write per-tool
   invocation logs under `.logs/tools/<tool-name>/invocations.jsonl` (typically starting
   with a config-stub line carrying mode, cutoff date, and `native_web_search` settings,
   followed by per-invocation rows).
   A consumer plugin registers a `ToolProfileSource` via
   `PluginRegistry.register_tool_profile_source(source)` (`matches(path)` and
   `aggregate(paths, variant_fn=...)`); `write_usage_report` dispatches matching files
   to registered sources to build per-variant `ToolRunProfile` summaries.
2. **Adapter JSONL logs:** Session logs under `.logs/tasks/.../*.jsonl` (the same logs
   consumed by [Log Compaction](#log-compaction)) emit `tool_execution_start`,
   `tool_execution_end`, and `rate_limit_event` records, capturing model-issued tool
   calls and provider rate-limit blocks.

Adapter logs and wrapper logs cover different layers: adapter logs capture every tool
call the model issued (including internal retry loops) and provider rate-limit events,
while plugin wrapper logs capture wrapper-side outcomes (exit code, wall time, config
stubs). Both feed the same usage report.

#### Aggregation Contract

Three Pydantic models in `src/metaproc/models/usage.py` encode the contract:

| Model | Scope | Key fields |
| --- | --- | --- |
| `ToolCallStats` | Per-tool, inside a `ToolRunProfile` | `tool_name`, `calls`, `ok`, `failures: dict[str, int]`, `duration_s` |
| `ToolRunProfile` | Per-variant, inside a `UsageReport` | `variant`, `records`, `per_tool: dict[str, ToolCallStats]`, `total_configs`, `live_mode_configs`, `native_web_search_configs`, `cutoff_disc_pct` |
| `ProviderRateLimitStats` | Per-`(provider, adapter, variant)` tuple | `provider`, `adapter`, `variant`, `count` (status=blocked events only) |

Invariant (caller-maintained): within every `ToolCallStats`,
`calls == ok + sum(failures.values())`. Models do not validate the invariant so that
aggregators can build up stats incrementally.

#### Failure-Kind Taxonomy

`src/metaproc/logutil/tool_failures.py` defines `FailureKind`, a nine-member `StrEnum`:

- **`ok`:** Call succeeded.
- **`malformed_args`:** Adapter-side plumbing bug (bad JSON, invalid arg, unrecognized
  argument).
- **`tool_timeout`:** Tool deadline exceeded.
- **`tool_error`:** Tool-side failure (generic bucket).
- **`help_invocation`:** Adapter hallucinated a deprecated or non-existent tool name and
  the wrapper returned a help banner.
  Distinct from `tool_error` because remediation is prompt-level rather than tool-level.
- **`tool_rejected`:** Wrapper refused the call before execution (tier policy or auth
  rejection).
- **`rate_limit_exhausted`:** Tool call hit a provider rate limit that did not clear
  within the retry budget.
- **`adapter_dropped_call`:** Adapter stripped a `tool_use` block from its response
  stream so downstream never saw the invocation.
- **`unknown`:** Shape recognized but no classifier rule matched.

`classify_pi_tool_result` classifies `tool_result` blocks from Pi CLI and Claude Code
streams and raises `ValueError` on unexpected block shapes instead of silently bucketing
as `unknown`. Consumer plugins classify their own wrapper rows inside their registered
`ToolProfileSource`.

#### Cutoff-Discipline Invariant

`ToolRunProfile.cutoff_disc_pct = live_mode_configs / total_configs * 100` when
`total_configs > 0`, else `None`. Measures the share of per-item sessions that ran in
`mode=live` (`backtest_date=null`) instead of launching with a pinned `backtest_date`.
Higher values indicate higher leakage risk when evaluating time-bounded workflows.
Reported per variant on every usage report when plugin tool profiles supply config
counts.

#### Native Web-Search Presence Signal

`ToolRunProfile.native_web_search_configs` counts sessions whose config stub carried
`native_web_search: true`. This is a presence-only signal: it shows which variants
enabled native web search at dispatch time, not per-turn search queries or citations.
For Vertex via the external Pi CLI (`@earendil-works/pi-coding-agent`), Pi’s provider
layer does not expose Vertex `groundingMetadata` on `AssistantMessage`, so per-turn
grounding activity is not present in the Pi JSONL stream.

## Usage and Cost Tracking

A dual-view cost tracking system keeps **actual cost** from provider-authoritative
external events separate from **list cost** estimates reported by agent CLIs or computed
from vendor rates. Agent turns, step counts, and retries are never treated as provider
request counts.

### Data Model

**`UsageStats`** (`logutil/usage.py`, engine-level accumulator): tracks `input_tokens`,
`output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `cost_usd`,
`cost_is_estimated`, `has_token_usage`, `has_cost`, `duration_s`, `tool_calls`,
`has_tool_calls`, `model`, `provider`, `steps`, and `warnings`, plus computed
`total_tokens`.

**Token basis:** `output_tokens` targets the tokens charged at the output rate,
including reasoning, when the source evidence supports that count.
For partial Gemini records with missing or invalid input or total counts, extraction
falls back to reported output.
That fallback is a lower bound with unknown reasoning, so it is not necessarily
comparable with complete output counts from another adapter.
Missing counts contribute zero; `UsageStats` does not encode per-bucket completeness.
[Adapter-Specific Extraction](#adapter-specific-extraction) describes each adapter’s
evidence and normalization.

`input_tokens` is uncached input; cache reads and writes are carried separately in
`cache_read_tokens` and `cache_write_tokens`, each with its own rate.
The four available buckets sum to `total_tokens`, the normalized total of the evidence.
This need not equal a provider’s complete billed total when records are partial.
Costs reported by agent CLIs or calculated from the table in
[Pricing Table](#pricing-table) remain list-cost estimates, distinct from
provider-authoritative billing.

**`UsageReport`** (normalized output, `metaproc:UsageReport/0.2`): Pydantic model with
`totals`, `by_variant`, `by_model`, `by_provider`, and `by_step`—each a
`UsageBucket`—plus `warnings`. Cost is nested as
`CostPair(actual: CostView, list: CostView)`. Tool-use telemetry rides alongside in
`tool_profiles: dict[str, ToolRunProfile]` and
`rate_limit_stats: list[ProviderRateLimitStats]`; see
[Tool-Use Observability](#tool-use-observability) for the full contract.

### Pricing Table

Loaded from `metaproc/data/pricing.md` (YAML frontmatter validated by `PricingConfig` in
`models/pricing.py`). Top-level fields are `last_updated` and `providers`, organized as
`providers -> <provider> -> models -> <model>`. Each `ModelPricing` entry carries
`actual_price` (`PriceRates`: `input_per_1m`, `output_per_1m`, `cache_read_per_1m`,
`cache_write_per_1m`), optional `list_price`, `cost_source`, `source_url`,
`list_source_url`, `last_reviewed`, and `notes`.

### Adapter-Specific Extraction

Each adapter reaches the [Data Model](#data-model) token basis from a different provider
shape.

- **Pi CLI:** Extracts per-turn usage from `agent_end` events, summing across assistant
  messages (`input`, `output`, `cacheRead`, `cacheWrite` tokens and estimated
  `cost.total`).
- **Gemini CLI:** Extracts per-model breakdown from `stats.models` or falls back to
  aggregate stats, separating cached input from uncached input.
  Gemini excludes reasoning from the `output_tokens` it reports and the stats block
  carries no reasoning count of its own, so reasoning-inclusive output is recovered as
  the residual of `total_tokens` over input, counted exactly once.
  Reconstruction requires valid, finite, nonnegative numeric total and input counts;
  measured zero input is valid evidence.
  Reported output remains the floor and is the fallback when either measurement is
  unavailable. Reasoning is unknown in that fallback.
  On Metaproc’s complete Gemini fixture the residual is 24,778 against reported output
  of 9,429, so using only the reported field would understate the output-rate estimate.
- **Claude CLI:** Treats nested `modelUsage` as the authoritative whole-attempt usage
  when present. Anthropic counts extended-thinking output in the output field it reports,
  so that field is already billed output and is taken as it stands.
- **Codex CLI:** Treats cached input as a subset of total input for pricing.
  Codex CLI rolls reasoning into the `output_tokens` it reports, so that field is
  already billed output and is taken as it stands.

### Aggregation and Output

`aggregate_usage` performs single-pass accumulation across log files, bucketed by
variant, model, and provider.
Uses dual-cost accumulator to track actual and list costs simultaneously.

`write_usage_report` writes `usage.md` with YAML frontmatter (structured data) and a
prose summary with Markdown tables for provider and model breakdowns.

CLI: `metaproc write-usage <phase-dir>` scans all `.jsonl` files, parses, aggregates,
and writes `usage.md`.

### Run Resource Ledger and Terminal Reports

Run-level operational reporting uses one deterministic pipeline:

```text
local source logs and external ResourceEvents
  -> normalized, reconciled resource-events.jsonl
  -> resources.json and resource-usage-summary.md
```

`ResourceEvent` identities come from producer invocation IDs where possible and from
stable evidence fields otherwise.
Equivalent duplicates collapse; conflicting events with one identity fail.
Process step and item lifecycle events attribute elapsed time directly to their owning
hierarchy nodes; the shared process log remains an evidence source rather than a metric
owner. `resources.json` uses the strict standalone `metaproc:ResourcesDocument/0.1`
contract and reports hierarchical metrics, exact `(provider, product, meter, unit)`
quantities, coverage gaps, launch-time budget evaluations, and causal finalization
state. Documents carrying earlier `metaproc.resources/v1` or `metaproc.resources/v2`
tokens remain readable.
List cost comes from the CLI’s reported cost or the `data/pricing.md` rate card.
A token-bearing usage event whose model has no rate card adds its tokens but no list
cost, so both documents name each such model with its invocation count in
`unpriced_models`, and a list-cost total beside a nonempty list is a lower bound.

The first `run-process` launch freezes the recursive process and step topology and
normalized budgets under `.state/run-config.yaml:resources`; resume never rewrites it.
Budgets are observational and do not refuse or terminate work.
The terminal finalizer runs before lease release on success, failure, propagated
timeout, or cancellation.
`metaproc status` may recover missing or stale reports only after the orchestrator is
inactive, using local evidence and the frozen snapshot without provider calls or cached
totals.

`resource-usage-summary.md` stores all structured values in the `resource_usage`
frontmatter envelope and carries the complete SoftSchema contract, schema, envelope, and
status description. Its Markdown body is explanatory only.
`metaproc resource-report` and the Metabrowser resource view expose actual cost and list
estimate separately, along with meters, coverage, budgets, and outcome.

After resource finalization, the same terminal path writes `operations-summary.md`
(`metaproc.operations:AgentOperationsSummary/v1`, envelope `agent_operations`). It folds
evidence already on disk: root and scope process status, run plans, task and attempt
records, transcript terminal results, RunPool events and health samples, and the
resource summary. It reports elapsed time, per-item chain time across mapped top-level
stages, step durations, concurrency, attempt dispositions, agent models, and resources.
It writes no `.jsonl` and never calls resource recovery, so it cannot make the resource
projections stale. A section whose evidence cannot be read is null with its reason, and
any failure is logged without changing the run’s outcome.
A run can skip that terminal path: killed by a signal, interrupted between the resource
and operations finalizers, or with a fold that raised.
So `metaproc status` on an inactive run writes the summary when it is missing, whether
or not the resource artifacts beside it also need recovering, and leaves an existing one
alone. `metaproc operations summary` and `metaproc operations rollup` read the same fold
for finished runs.

## Run Pool and Process Management

`run-parallel` and `run-process` use an adaptive, asyncio-based process pool
(`metaproc.runpool`) for local agent subprocess management.

For the full run pool design, including architecture, adaptive concurrency, per-process
health monitoring, kill protocol, observability, and CLI commands, see
[arch-runpool.md](arch-runpool.md).

Key capabilities:

- **Adaptive concurrency:** Dynamically grows and shrinks concurrent agent processes
  based on real-time memory pressure and provider rate limits, with hysteresis to
  prevent oscillation.
- **Per-process health monitoring:** Tracks RSS (including child process trees),
  wall-clock time, log file size, and descendant count; kills runaway processes.
- **Atomic status file:** Externalizes pool state to `runpool-status.yaml` for
  observability and CLI tools.
- **External control:** `metaproc kill` for graceful drain or force-kill via sentinel
  protocol.
- **Drop-in integration:** `run-parallel` always uses RunPool for process management.

## Run Status and Agent Orchestration Primitives

The `status` and `wait` commands provide structured run monitoring and orchestration for
multi-phase workflows.

- **`metaproc status <run-dir>`:** Reads `.state/process-status.yaml` and task status
  files under `.state/tasks/...`, aggregates `ProgressCounts` (completed, running,
  failed, pending, retrying), and computes timing statistics and optional system metrics
  (memory pressure, subprocess count).
  Supports text and JSON output.
  The process execution state is distinct from process definition freshness, and scalar
  code-step errors are projected from durable task state into process status and events.
- **`metaproc status --check <condition>`:** Programmatic check mode for agent
  orchestration: asserts completion state via exit codes (`0` passed, `1` failures, `2`
  still running). `--check completed` accepts an inactive run with zero recorded tasks
  when no terminal process failure is recorded.
  It does not prove that expected work or output exists; validate coverage and required
  artifacts as described in the
  [operator reference](metaproc-operator-reference.md#a-green-run-is-not-a-reviewed-run).
- **`metaproc wait <run-dir>`:** Blocks until a run reaches terminal state, then prints
  final status. A terminal process failure returns failure even when no fan-out item
  records exist.

Architecture: core logic lives in `engine/run_status.py` as a Python API; CLI commands
are thin wrappers. The `status` command reads `.state/` artifacts (the same ones
`run-parallel` writes), not JSONL logs.
The `wait` command polls `scan_run_status()` at a configurable interval.

The `runpool` subsystem
([Run Pool and Process Management](#run-pool-and-process-management)) externalizes live
process-level details (RSS, descendant count, kill reasons) via `runpool-status.yaml`.
The two layers complement each other: `status` provides item-level progress; `runpool`
provides process-level health.
See [arch-runpool.md](arch-runpool.md) for full run pool design.

## Process Orchestration (`run-process`)

`run-process` is the primary user-facing command for executing a process spec.
It walks the step dependency graph (DAG) in topological order, executing independent
steps in parallel at each level.

### Execution Flow

1. Load `ProcessSpec` from the given `.process.md` file.
2. Resolve the spec into a `Plan` via `build_plan()` (variable resolution, fan-out
   expansion, adapter config merges).
3. Validate step references (`--skip`, `--from`, `--only`) against known step IDs.
4. Compute the run directory, write or validate `.state/run-config.yaml` and
   `.state/input-bindings.yaml`, acquire `.state/orchestrator-lease.yaml`, and publish
   the exact root `.state/run-plan.yaml`.
5. Compute the active subgraph: if `--from` is set, use `downstream()` to select the
   target step and its transitive dependents; if `--only` is set, restrict execution to
   that single step (or nested path with `--only-scope-step`). Otherwise all steps are
   active.
6. Compute topological levels via `topo_sort()` restricted to active step IDs.
7. Walk levels sequentially.
   Within each level, execute all runnable steps in parallel via `asyncio.gather()`.
8. After each level, check results: for any failed step, compute `propagate_failure()`
   (respecting `on_failure: continue` and `require: finished` fan-in edges) and mark
   affected dependents as `blocked`. `--continue-on-error` defaults to `True`, so
   independent branches keep executing; pass `--no-continue-on-error` to fail fast on
   the first step failure.
9. Write `process-status.yaml` after each level and at completion.
10. Write structured events to `process-events.jsonl` via `ProcessEventLogger` (see
    [`process-events.jsonl`](#process-eventsjsonl)).

### Step Dispatch

Each step routes based on its mode:

| Mode | Dispatch |
| --- | --- |
| `code` | Execute `handler` (Python callable) or `command` (shell subprocess) |
| `agent` (no fan-out) | Build prompt, launch adapter subprocess, validate outputs |
| `agent` (with `for_each`) | Fan-out via backend (see [Fan-Out Backends](#fan-out-backends)) |
| `composite` | Resolve `uses`, apply `with`, and recurse in-process under `{run_dir}/{step_id}/`; with `for_each`, create one child scope under `{run_dir}/{step_id}/{item_key}/` |
| `manual` | Wait for `{run_dir}/.state/tasks/{step_id}/manual-ack.yaml` (or `{run_dir}/.state/tasks/{step_id}/<item_key>/manual-ack.yaml` when mapped), then validate outputs and publish completion |

Code step stdout and stderr are captured to
`{run_dir}/.logs/tasks/{step_id}/process_<attempt_id>.log` (and
`{run_dir}/.logs/tasks/{step_id}/<item_key>/process_<attempt_id>.log` for mapped code
items).

### Fan-Out Backends

Fan-out steps dispatch through one of two backends:

| Backend | Flag | Mechanism |
| --- | --- | --- |
| `local` | `--backend local` (default) | `RunPool` subprocess pool via `run-parallel` |
| `gcp-worker` | `--backend gcp-worker --cloud` | Submit the orchestrator, which partitions items across N worker VMs via GCP Batch ([Cloud Execution Infrastructure](#cloud-execution-infrastructure)) |

A local-backend process may itself be the one command submitted through `gcp run`. In
that single-host cloud placement, `gcp run` owns one Batch task and source bootstrap;
the nested `run-process` owns the DAG and the root execution context.
This is the supported cloud placement for mapped composites.

Local agent fan-out uses RunPool
([Run Pool and Process Management](#run-pool-and-process-management)) with step-scoped
`.state/` and `.logs/` directories.
One `RunExecutionContext` owns the optional semaphore shared by fan-out pools, scalar
agent launches, and code work across composite scopes, and lazily owns one run-scoped
`RunPool` through `RunPoolOwner`. Every scalar agent leaf reached through root or mapped
child scopes submits a prepared launch to that pool, so adaptive pressure response,
process-tree supervision, status, and events cover the whole run rather than one child
at a time.

`RunPoolOwner` supports multiple execution profiles sharing the run-owned pool as
distinct status lanes: the first agent leaf sizes the pool from its execution profile’s
`RunPoolResources` (`max_concurrency`, `host_max_concurrency`,
`estimated_process_rss_bytes`, and `initial_memory_budget_fraction`), and each later
profile joins as another registered lane when its resolved `RunPoolResources` match.
If any sizing field differs between profiles, `RunPoolOwner` raises `CLIError` naming
the differences, because the pool sizes its startup concurrency, ceiling, and host-slot
limit once with no per-lane resource accounting.

The context’s run-owned executor supervises synchronous handlers, commands, and blocking
credential operations off the event loop.
That executor defaults to 32 workers and grows to an explicit higher
`--max-concurrency`, so executor capacity cannot silently reduce the authored run
ceiling. At terminal cleanup, the context cancels queued executor work and waits for
started work before the orchestrator releases its run lease.
A cancelled executor call is drained before its leaf slot is released; if credential
acquisition returns a late lease, teardown completes first.

Scalar agent launches reuse `LocalBackend` process-group lifecycle through the
`launch_and_supervise` helper.
Cancellation during launch drains any late handle.
Completion, cancellation, and timeout all close the full process group, escalate
stubborn descendants to `SIGKILL`, and flush a log-filter thread before returning.
Shell-backed code steps apply the same process-group ownership rule inside their sampled
command runner.
A code command owns its descendants only for the duration of the step; it
must not daemonize intentional background work because any remaining group member is
terminated when the command leader exits.
Cleanup failure is logged and does not replace an already-observed exit-zero result.
The run context supplies the hard leaf ceiling, host admission supplies cross-run
capacity, and the single run-owned RunPool adapts local scalar-agent concurrency.

**Note on backend abstraction:** `local` is a registered `LaunchBackend` implementation
in the backend registry (`runpool/registry.py`; see
[arch-cloud-execution.md](arch-cloud-execution.md)). `gcp-worker` is different—it is a
multi-VM dispatch mode handled directly in `run-process` via `dispatch_to_workers()`,
not a `LaunchBackend`. It partitions items across N worker VMs, each of which runs
`run-parallel --backend local` internally.
The bare `--backend gcp-worker` form is accepted only inside the Batch orchestrator
container and is rejected on an operator host.

### CLI Flags

| Flag | Purpose |
| --- | --- |
| `--var KEY=VALUE` | Parameter bindings (repeatable) |
| `--from <step>` | Start from this step (ancestors must be completed) |
| `--only <step>` | Run only this single step (no downstream) |
| `--only-scope-step <path>` | Within `--only STEP`, select a nested scope path and descendants (repeatable) |
| `--scope-through-target` | With `--only-scope-step`, run the target and prerequisites, omitting downstream steps |
| `--skip <step>` | Skip specific steps (repeatable) |
| `--dry-run` | Show execution plan without running |
| `--backend` | Fan-out backend: `local` (default), or `gcp-worker` with `--cloud` outside Batch |
| `--max-concurrency` | Local run-wide executable-leaf limit across fan-out pools, scalar steps, and composite scopes; per-worker ceiling for `gcp-worker` |
| `--initial-concurrency` | Starting concurrency for fan-out RunPools (defaults to auto-estimation) |
| `--num-workers` | Number of worker VMs for `gcp-worker` backend |
| `--machine-type` | GCP machine type for workers |
| `--spot / --no-spot` | Use Spot VMs for workers (default: `--spot`) |
| `--variant` | Override adapter/variant for steps |
| `--artifact-namespace` | Artifact namespace for output grouping (defaults to `--variant`) |
| `--variant-file` / `--profile-file` | Additional execution-profile registry file (repeatable) |
| `--step-variant STEP=PROFILE` | Execution-profile override for one non-composite top-level step (repeatable; recorded in `run-config.yaml`) |
| `--adapter-config KEY=VALUE` | Adapter config overrides (repeatable) |
| `--force` | Re-run steps even if already completed |
| `--continue-on-error / --no-continue-on-error` | Continue executing independent branches on per-step failure (default: `--continue-on-error`; pass `--no-continue-on-error` to fail fast) |
| `--continue-on-step-failure` | With `--no-continue-on-error`, keep composite scopes walking their own DAG on sub-step failure while the root fails fast |
| `--cloud` | Submit orchestrator to GCP Batch ([Cloud Execution Infrastructure](#cloud-execution-infrastructure)) |
| `--orchestrator-machine-type` | GCP machine type for orchestrator VM with `--cloud` (default: `e2-standard-4`) |
| `--max-duration` | Max runtime for orchestrator Batch job with `--cloud` (default: `8h`, e.g., `2h30m`, `3600s`) |
| `--auth-account` | Adapter type to lease pool credentials from (activates auth-pool dispatch) |
| `--auth-backend` | Pool storage backend: `local` or `gcp-secret-manager` |
| `--auth-fallback-policy` | Cross-adapter fallback policy: `none` (default), `same-provider`, `cross-provider`, or `both` |
| `--auth-policy` | Label selection policy: `priority-order`, `round-robin`, or `least-active` |
| `--auth-include-labels` | Restrict pool selection to listed labels (repeatable; mutually exclusive with `--auth-exclude-labels`) |
| `--auth-exclude-labels` | Exclude listed labels from pool selection (repeatable) |
| `--auth-cross-quota-group / --no-auth-cross-quota-group` | Expand 429 cooling across sibling labels sharing a quota group (default: true) |
| `--auth-preflight-quota-guard` | Pre-fan-out quota gate posture: `off`, `warn` (default), or `refuse` |
| `--max-spend-usd` | Cumulative cap on measured list cost in USD across the run’s life |

### Completion and Resumability

`--force` invalidates a step and all its downstream dependents by renaming the relevant
on-disk `status.yaml` files to `status.yaml.stale` (via `_invalidate_downstream()`).
This covers both the standard step directory and any output-derived item directories.
The run-wide force policy descends into composite scopes, so their child tasks are
invalidated rather than immediately reused.
Root `--skip` selectors are not matched against child step IDs.

Without `--force`, step completion is checked by `_is_step_completed()`: it reads
`.state/tasks/{step_id}/status.yaml` first and falls back to
`.state/process-status.yaml` (which is authoritative for fan-out steps, since they have
no single step-level `status.yaml`), revalidates declared outputs for non-fan-out steps,
and checks the step fingerprint against `recorded_step_hash`. For fan-out steps that do
run or resume, per-item reuse is decided by `discover_items_from_source()` against each
item’s `.state/tasks/{step_id}/{item_key}/status.yaml` (only `completed` and `cached`
items with valid outputs are skipped; `failed` items remain actionable).

`--from` and `--only` require that omitted ancestor steps have already completed
(verified by `_verify_ancestors()`), unless `--force` is set.

### Process Status

`run-process` writes `{run_dir}/.state/process-status.yaml` after each level.
The file records per-step state (`pending`, `running`, `completed`, `failed`,
`cancelled`, `skipped`, `blocked`) and a derived overall state (`running`, `failed`,
`cancelled`, `completed`). Task-level `status.yaml` records may also carry `deferred`
when a retry-later checkpoint is awaiting re-dispatch.
When a spend cap or dispatch breaker halts a mapped step, the step and process remain
`failed` (unfinished and resumable) and carry a structured `stopped` (`DispatchStop`)
entry on the step and in the top-level `stopped` list.

## Dependency Graph (`engine/graph.py`)

The dependency graph module provides pure functions for DAG validation and traversal.
No IO, no side effects—it operates on resolved `ResolvedStep` objects after variable
resolution and fan-out discovery.

### `needs` Field

Steps declare dependencies via the `needs` field (a list of step IDs).
The `needs` field is propagated through `build_plan()` and validated by
`validate_step_graph()`.

### Graph Functions

| Function | Signature | Purpose |
| --- | --- | --- |
| `validate_step_graph` | `(steps) -> list[str]` | Returns error strings for duplicate IDs, dangling `needs` references, and cycles |
| `detect_cycles` | `(steps) -> list[list[str]]` | DFS-based three-color cycle detection; returns list of cycles (each a list of step IDs) |
| `downstream` | `(steps, root_id) -> list[str]` | BFS traversal returning all transitive dependents of `root_id` (excluding `root_id`) |
| `propagate_failure` | `(steps, failed_step_id) -> list[str]` | Returns transitive dependents of `failed_step_id` that should be blocked, excluding steps with `on_failure: continue` and consumers whose affected direct edges all declare `require: finished` |
| `topo_sort` | `(steps, step_ids=None) -> list[list[str]]` | Kahn’s algorithm variant returning steps grouped into parallel **levels**; steps within a level have no inter-dependencies and can run concurrently |
| `item_aligned_chains` | `(steps) -> list[list[str]]` | Returns maximal disjoint linear chains (length ≥ 2) of steps connected by `for_each.align: same_key` over the same resolved fan-out source |

`topo_sort` accepts an optional `step_ids` filter to restrict the sort to a subgraph
(used by `--only` and `--from`). Dependencies outside the active set are treated as
already satisfied.
Each level is sorted alphabetically for deterministic execution order.

### Integration

- `build_plan()` calls `validate_step_graph()` on the resolved steps and raises on
  errors.
- `run-process` calls `topo_sort()` to compute execution levels, `item_aligned_chains()`
  to identify item-scoped code chains, `propagate_failure()` to block dependents on
  failure while honoring `on_failure: continue` and `require: finished`, and
  `downstream()` to compute the active subgraph for `--only` and `--from`.
- `--force` calls `downstream()` to invalidate a step and all its transitive dependents.

## Cloud Execution Infrastructure

Metaproc runs a process on GCP Batch through
`metaproc run-process <spec> --backend gcp-worker --cloud`, which submits the process
orchestrator and its fan-out workers while preserving the process graph, resume state,
leases, claims, and monitoring contracts described above.
`metaproc gcp run` is a lower-level primitive for one command in one Batch task; it is
not a second process-orchestration API.

The full design (job construction, container bootstrap, orchestrator and worker
entrypoints, cross-host coordination, log retrieval, and secret hydration) is in
[arch-cloud-execution.md](arch-cloud-execution.md), also readable as
`metaproc help arch-cloud`. That document owns cloud execution; this section is
orientation only, so that the two cannot drift apart.

Authentication across the cloud boundary is in
[arch-authentication.md](arch-authentication.md) (`metaproc help arch-auth`), and the
operator procedure is [cloud-dispatch.runbook.md](cloud-dispatch.runbook.md)
(`metaproc help cloud-dispatch`).

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
