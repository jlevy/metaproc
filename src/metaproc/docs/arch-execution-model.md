---
title: "Architecture: Execution Model"
description: Executable reference model for the task-level execution contracts
author: metaproc team
status: Approved
---
# Architecture: Execution Model

> **This document owns the *implementation*.** The executable reference model: durable
> facts, the pure reducer, the status projection, invariant tests, and the scale
> envelope. For why the contracts are shaped this way and what was deliberately left out,
> see [execution-model-design.md](execution-model-design.md)
> (`metaproc help execution-contracts`). Readable as `metaproc help arch-execution`.

**Date:** 2026-08-16 (last updated 2026-12-30) **Status:** Approved

`src/metaproc/execution_model/` is the executable form of the
[execution model design](execution-model-design.md): the durable facts a run is made of
and a pure reducer over them.
The core modules perform no I/O and read no clock, so scheduler semantics are testable
without processes, files, or timing.
The production engine is checked against it; it does not replace the engine, and the
engine must not copy its whole-state recomputation shape (see [Scale](#scale)).

## Package Layout

| Module | Owns |
| --- | --- |
| `model.py` | Durable facts as frozen dataclasses (`TaskKey`, `TaskRecord`, `AttemptRecord`, `CommitRecord`, `ExpansionRecord`, `StepTemplate`, `DependencyClause`), their enums, and `RunState` with indexed lookups |
| `reducer.py` | `reduce(state, event, now) -> (state, commands)`, clause evaluation, task-state projection, the force cascade, and retry backoff |
| `projection.py` | The typed status view: `ProcessStatus`, `StepView`, `TaskView`, and the per-task blocker vocabulary |
| `trace.py` | Replays a completed run’s durable attempt facts (with legacy status fallback) through `reduce` to check terminal-state agreement against the engine; kept out of `__init__.py` so the model surface stays pure |

Facts versus projections is the central distinction: generations, attempts, commits,
expansions, and cancellations are *facts*; readiness, blocking, and aggregate status are
*projections* of them and are never stored as truth.

## The Reducer Surface

Events are durable facts arriving: `ExpansionClosed`, `ExpansionFailed`,
`AttemptStarted`, `AttemptEnded`, `ForceIssued`, `Tick`. Time enters as a parameter, so
retry backoff and deadlines are testable without waiting.

Commands are what the runtime should do next: `MaterializeExpansion`, `DispatchAttempt`,
`ScheduleRetry`, `CancelAttempt`.

Three contracts of this surface are easy to miss:

- **Commands are idempotent proposals, re-derived from state:** An unacted command is
  emitted again on every event until the corresponding fact arrives.
  The runtime deduplicates; the reducer never remembers what it already proposed,
  because remembering is state and all state is in `state`.
- **There is no accept-commit command:** A commit is applied as a fact when a current,
  unfenced attempt ends successfully.
  An engine that needs a distinct acceptance step (validation, quarantine) owns that
  step in the runtime and reports its outcome as the attempt’s disposition.
- **The reference model interprets only the task-level semantics:** The step-scoped
  barrier interpretation of `needs` lives in the production engine, and
  `test_engine_equivalence.py` ties the two together for degenerate step-scoped graphs.

## Task States, as Implemented

| Derived state | Durable condition | Scheduler action |
| --- | --- | --- |
| `unmaterialized` | required expansion not closed, or scope not instantiated | wait; expose the roster or scope blocker |
| `blocked` | at least one clause can no longer be satisfied | settle to terminal `skipped` with a reason |
| `waiting_dependencies` | clauses unsatisfied but still satisfiable | none |
| `ready` | all clauses satisfied; no accepted commit for the desired generation | dispatch |
| `running` | a live attempt exists | monitor |
| `retry_wait` | last attempt ended retryably, retry time in the future | wake at the timestamp |
| `succeeded` / `failed` / `cancelled` / `skipped` | terminal outcome for the desired generation | wake or propagate through clauses |

Recomputation after a force is **not** a scheduler state: the task reads `ready` or
`waiting_dependencies` and is dispatched normally, and the projection reports the
superseded commit as an `upstream_generation_changed` blocker so a post-force status
does not read like a stall.
Admission and external waits (`budget_wait`, `admission_wait`, `dispatching`,
`waiting_external`) live outside the reducer because admission is separate from
readiness (see [Admission](execution-model-design.md#admission)).

Clause evaluation is a small relational core: the mapping selects related upstream tasks
over a *closed* expansion (an open roster answers “unknowable”, never “empty”);
`succeeded` requires an accepted commit, `finished` any terminal outcome; an empty
related set is vacuous success for `all` and failure for `any`; `broadcast` over a
roster that closed with other than exactly one key is deterministically dead.

## The Projection

Two things in Metaproc are called a projection, and they are not the same one.
This section is the execution model’s `project(state)`, which answers *what should run
next* from the reducer’s in-memory state.
The other is `runtime_projection.scan_task_output_projection`, which answers *what an
existing run tree contains and which of its outputs are consumable* by reading durable
`.state/` records ([Consumable Outputs](metaproc-design.md#consumable-outputs)). Both
are rebuildable and neither is authoritative, but they have different inputs, different
schema tokens (`metaproc:ProcessStatus/0.1` versus `metaproc:TaskOutputProjection/0.1`),
and different readers.
Where this document says “the projection” unqualified, it means `project(state)`.

`project(state)` builds `metaproc:ProcessStatus/0.1` as a pure function of durable
facts, so “rebuildable, never authoritative” holds by construction.
Task views carry state, generation, attempt count, skip reason, and one primary blocker;
step views carry counts, an aggregate outcome, and coverage, because partial success is
a normal product state.

The blocker vocabulary answers “why is this not running” with the specific upstream
tasks or roster generation named: `dependency_unsatisfiable`, `dependency_pending`,
`expansion_not_closed`, `scope_not_instantiated`, `retry_backoff`, `admission_wait`,
`budget_wait`, `waiting_external`, `upstream_generation_changed`. Precedence is
deliberate: unsatisfiable outranks unclosed, which outranks a retry timer, matching the
order in which an operator can act.
`admission_wait` and `budget_wait` are defined but never returned, because the reducer
does not model admission; a ready task reports no blocker rather than a fabricated one.

## Invariants and Tests

`tests/execution_model/` proves the semantics by property tests, one class per invariant
group: clause satisfaction, expansion closure (the premature-barrier case), commit
linearization, fencing across every disposition, item-scoped failure propagation,
deterministic retry backoff, transitive force with same-key narrowing, replay
determinism, projection contract, and the scale envelope.
The suite is verified by mutation, not trusted for passing: defeating the fence check or
treating an unclosed expansion as empty each fails exactly the test that owns that
semantics.

Those tests check the model against itself, which proves internal consistency and
nothing about whether the model describes Metaproc.
`test_engine_equivalence.py` closes that gap for the degenerate case: it resolves every
spec under `examples/` through the engine’s own `build_plan`, translates the resulting
steps into model templates, and asserts the model’s ready-set waves equal `topo_sort`’s
levels and that a failed step settles exactly the set `graph.downstream` blocks.

## Scale

The in-memory envelope is confirmed at 10^3 to 10^4 tasks per run, roughly 0.03s per
scheduling pass over 2,400 tasks, and is guarded by
`tests/execution_model/test_scale.py`. Lookups are indexed rather than scanned, which is
what keeps a pass linear.
The aligned-roster guard counts equality work at production width instead of relying on
a timing ratio, so it detects the known quadratic failure without making correctness
depend on CI-machine load.
Generous absolute-time guards still catch implementations that are unusable inside the
declared envelope.

The reference model recomputes projections and commands from whole state on every event,
which is O(n) per event and quadratic over a full drain.
That is the right trade for an executable specification and the wrong one for the
engine: a production task scheduler must maintain its ready set incrementally against
these semantics rather than copy this shape.
The durable side of the envelope (filesystem metadata load, per-task status writes,
event-log volume, and resume time) is unmeasured at this scale.

## Adoption Path

The model serves as a behavioral oracle for the production engine.

**What runs in the engine today.** Several item-scoped and durability semantics from
this design run in the production engine, bridged into the topological level walk:
[item-aligned chains](metaproc-design.md#item-aligned-chains)
(`graph.item_aligned_chains` and `engine/item_runner.py`), fan-in collections with
`require: finished`, per-step ceilings, declared retry on the code path, a
content-failure retry loop on the non-fan-out agent path, and append-only attempt
history (`TaskAttemptRecord`). The chain, fan-in, and declared-retry semantics are
replay-checked against this model by `test_replay_equivalence` through
`execution_model/trace.py`, which translates a completed run’s durable attempt facts
(with a status fallback for older runs) into the reducer’s six events and asserts
terminal-state agreement.
Per-step ceilings are a concurrency width the replayed state does not observe, and the
agent loop’s budget is resolved from step defaults that `trace.py` does not read.

### How Item-Aligned Resume Works Today

A **step** is a node in the process spec.
A fan-out creates one **task** for each item, addressed by `(step, item key)`. For
example, a three-step chain over item `alfa` contains the tasks `(stage-a, alfa)`,
`(stage-b, alfa)`, and `(stage-c, alfa)`. `align: same_key` makes each downstream task
depend on the preceding task for the same item.
It does not depend on the other items in that step.

A **resume** is another invocation with the same run ID. It reads the durable records
left by the earlier invocation and reuses work recorded as complete.

The production engine schedules topological levels of steps and implements a linear
item-aligned chain through three pieces of control flow:

1. `graph.item_aligned_chains` identifies a maximal linear `same_key` chain over one
   item source. The orchestrator accepts the chain only when every member uses
   `mode: code`.
2. The level walk skips members after the head because `engine/item_runner.py` runs
   those members as part of the chain.
3. The chain head is the level walk’s only dispatch point for the whole chain.

This bridge leaves two completion views in the same loop:

| Completion view | Question | Durable source |
| --- | --- | --- |
| Step aggregate | Does the outer walk record this step as complete? | `.state/process-status.yaml` |
| Task state | Did this item complete this step? | `.state/tasks/<step>/<item>/status.yaml` |

Ordinary resume can use the step aggregate to skip a step.
For completion reuse inside an aligned chain, task state must decide.
If `(stage-a, alfa)` is complete but `(stage-b, alfa)` is incomplete, resume must reuse
the first task, run the second, and continue through any later incomplete tasks.
The aggregate fact “stage-a is complete” says nothing about `(stage-b, alfa)`.

The chain head therefore has two roles that must remain separate: it owns its own
fan-out tasks, and it is the dispatch point for every member of the chain.
Applying the ordinary completed-step skip to the first role also bypasses the second.
The later members have already been removed from the level walk, so none gets another
chance to run or report a skip.
The command can exit without an error or a chain message while leaving the incomplete
task untouched.

When deciding whether to reuse prior work, resume routes a chain head to the chain
executor instead of applying the outer completed-step skip.
`_discover_chain_items` enumerates the full item source, and the executor checks
completion for each `(step, item)` pair.
It reuses `completed` and `cached` tasks and invokes tasks with any other state or no
status record. The behavioral regression in `tests/test_item_aligned_chain_resume.py`
removes one later task’s status and output for a completed item, resumes without
`--force`, and verifies that the task runs while the item’s other completed tasks are
reused. `--force` has different semantics: it explicitly invalidates a step and
downstream work rather than recovering work that has no completed task record.

Aligned execution is limited to linear `mode: code` chains.

### Durable Attempt Facts

On orchestrated and waited task paths, each launch creates a typed `TaskAttemptRecord`
(`metaproc:TaskAttemptRecord/0.1`) under the task’s `attempts/<attempt-id>/attempt.yaml`
before execution and finalizes it once with the disposition and failure class.
Accepted irregularities—such as an agent whose declared outputs validate despite a
nonzero exit—are stored in a separately versioned `accepted-anomalies.yaml` sidecar
(`metaproc:TaskAttemptAnomalies/0.1`) in the same attempt directory and projected onto
`TaskAttemptRecord.anomalies` in memory.
The sidecar is published before a successful terminal attempt fact and ignored while the
attempt is live, so an interrupted write remains recoverable without reporting a false
success. `status.yaml` points to the current attempt, replay prefers the exact attempt
history, and older runs without attempt histories fall back to `status.yaml` and the
direct per-task `attempt.yaml` compatibility snapshot.

Success is terminal only after the validators owned by that execution path have run.
In particular, a local fan-out keeps successful attempts live until its step-wide write
boundary check finishes; outputless tasks still receive a completed result.
If valid output is discovered after a durable attempt has already ended as failed, the
framework does not rewrite that attempt’s history.

### Reference Model Semantics Outside the Production Engine

The following semantics are modeled and tested in `src/metaproc/execution_model/` but
are not implemented in the production engine’s level walk:

- **Fenced commits and attempt-private staging:** per-generation commit manifests and
  fenced publication across distributed or stale attempts.
- **Closed dynamic expansion records:** durable expansion generations replacing roster
  reconstruction from task directories during replay.
- **Cross-fork item streaming and agent/composite alignment:** item-aligned execution
  beyond linear `mode: code` chains.
- **Derived-subset lineage and per-item causal force:** item-aligned subset rosters and
  forcing one item through a chain without invalidating siblings.
- **Durable `ProcessStatus` projection and admission facts:** persisting
  `metaproc:ProcessStatus/0.1` and modeling credential-capacity or admission waits as
  first-class scheduler facts.

## Relationship to the Engine’s Own Records

The model’s records are a parallel vocabulary, not a drop-in replacement for the
engine’s runtime files.

`execution_model.model.AttemptRecord` and `metaproc.models.runtime.TaskAttemptRecord`
describe the same real-world fact: one execution try with an identity, generation, fence
epoch, and disposition.
`execution_model/trace.py` maps the runtime disposition by value and maps its
`failure_class` to the model’s `failure_category`.
`metaproc.models.runtime.AttemptRecord` is the older `.state/attempt.yaml` launch
snapshot; it lacks terminal history and is only a compatibility fallback for replay.

`ProcessStatus` declares `metaproc:ProcessStatus/0.1` and follows the repo’s
schema-token field naming, but it is an in-memory frozen dataclass rather than a
Pydantic model, so the schema registry (which indexes on-disk artifacts) does not
register it.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
