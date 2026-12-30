---
title: Metaproc Execution Model
description: Durable contracts beneath task-level scheduling—dependency clauses, expansion closure, attempt fencing, input policies, admission, and outcomes—and their rationale.
---
# Metaproc Execution Model

> **This document owns the *contracts*.** What an edge means, when a roster is complete,
> which attempt owns a result, and what a status file may claim: the decisions that are
> expensive to change once process specs depend on them.
> For how they are implemented today, including the reducer, the projection, and
> item-aligned resume, see [arch-execution-model.md](arch-execution-model.md)
> (`metaproc help arch-execution`). Readable as `metaproc help execution-contracts`.

The design decisions beneath task-level scheduling: what an edge means, when a roster is
complete, which attempt owns a result, and what a status file is allowed to claim.
[Process Framework Theory](process-framework-theory.md) supplies the vocabulary and the
design tests this instantiates; [arch-execution-model.md](arch-execution-model.md)
covers the executable reference model that implements these decisions in
`src/metaproc/execution_model/`.

## Why an Execution-Model Revision

Metaproc executes a process by walking topological *levels* of the step graph: every
step in level *k* finishes before level *k+1* starts.
Within one fan-out step it runs a streaming ready-set over items.
The gap between those two schedulers is where fan-out workarounds live.
Closing it makes the task the scheduled unit, which requires durable, unambiguous
answers to four questions because an event-driven scheduler lacks the implicit
guarantees of a level walk.

Eight decisions follow, each with its rationale.
Everything here is engine-internal unless a section says “authored”.
Where a section shows authored YAML such as `process_semantics: metaproc/process/0.7`,
`from:`, `map:`, or `after:`, that snippet is **target contract notation** for the
task-level model, not currently parsed `.process.md` syntax; shipped `.process.md` files
use `needs:`, `for_each.align: same_key`, `collect:`, and
`require: succeeded | finished` (see
[Authored Process Model](metaproc-design.md#authored-process-model)).

## Process-Semantics Versioning

In the target contract, a spec declares the semantics version its edges are written
against (contract notation, not yet parsed by the shipped `.process.md` loader):

```yaml
process_semantics: metaproc/process/0.7
```

Absent the field—the case for all current `.process.md` files—a spec keeps step-scoped
barrier semantics for `needs`. This compatibility floor never expires.

The rule, from the theory doc’s design test 16:

> A framework upgrade must never silently change what an existing spec’s edges mean.

Every semantic addition is gated on the declared version, the compiler records the
meaning it resolved, and resume executes the persisted resolution rather than whatever
the current compiler would infer later.
An audit-then-flip migration was considered and rejected: it makes correctness depend on
having audited every spec in every consuming repository, which is not a property the
framework can check.

## Task Identity

A task is addressed by:

```text
TaskKey = (run_id, scope_path, step_id, item_key?)
```

`scope_path` is the sequence of enclosing composite scopes, empty for a top-level step.
A child task inside a composite scope instantiated for item `k` of step `prelim` has
scope path `prelim[k]`, giving keys like `prelim[k]/fetch`. Hierarchy is what lets a
composite be a scope rather than a task holding a resource slot.

A key is meaningless without the identity domain it belongs to, so the model records a
**key-space identifier** alongside every roster and enforces uniqueness within it.
Two rosters may both contain the string `ACME` while meaning different things: an entity
versus one of its listed identifiers, a current name versus a name as of a date, or an
entity versus an entity-scenario pair whose display key was flattened.
Logical keys are structured data; the filesystem path is a rendering.

A task has a **desired generation**, a monotonically increasing integer.
Retry does not change it; a new attempt for the same generation is simply another try.
Force, or a changed upstream commit, increments it.
This is the distinction that makes invalidation precise: retrying a task must not
invalidate descendants that have not run yet, while forcing it must mark descendant
commits stale along exactly the dependency mappings that reach the changed generation.

## Dependency Clauses

An edge is a **dependency clause** with four independent axes:

```text
DependencyClause = (upstream, mapping, requirement, cardinality, binding)
```

1. **Mapping:** which upstream tasks relate to this downstream task: `same_key`,
   `broadcast`, `collect_all`, `group_by`, or an explicit relation artifact.
2. **Requirement:** which upstream outcomes satisfy the clause: `succeeded`, `finished`
   (terminal either way), `failed` for recovery paths, `always` for ordering-only edges.
3. **Cardinality:** `all`, `any`, or a threshold.
4. **Binding:** which committed outputs reach the consumer, and in what form: one
   artifact per aligned task, a typed collection of references with outcome descriptors,
   or an ordered group.

The reference model implements `same_key`, `broadcast`, and `collect_all`, with `all`
cardinality and `succeeded | finished` requirements.
The internal model keeps all four axes separate regardless, because collapsing them is
what forces the next migration.
`broadcast` requires a non-expanding upstream, or an expansion that closed with exactly
one key: there is no principled “the one” item of a fan-out.

The requirement names are `succeeded` and `finished` because each says exactly which
condition it means; “completed” reads as a terminal umbrella in some contexts and as
success in others, so it is avoided.
`finished` includes cancelled and dependency-skipped tasks, and every expected task in a
closed expansion contributes an outcome descriptor, so a consumer can tell a successful
artifact from a failure, a cancellation, and a skip.

In the target authored contract, clauses derive from typed inputs rather than a second,
richer `needs` language, which would create two sources of truth (target contract
notation; shipped `.process.md` specs currently spell this with `needs:`, `ref:`,
`for_each.align: same_key`, and `collect:` / `require:`):

```yaml
# Target contract notation (not currently accepted by the .process.md parser)
steps:
  - id: interpret
    for_each: {over: deps.roster, bind: item}
    inputs:
      measurement:
        from: measure.outputs.result
        map: same_key
        require: succeeded
```

Under that contract, `needs: [measure]` remains as sugar and lowers to an explicit
clause when the mapping is unambiguous, and a control-only edge with no data binding
uses `after:`. A fan-in consumer receives a typed collection and never rediscovers
upstream state by walking directories.

Two stability rules complete the model.
`same_key` may be inferred only from proven lineage: both steps expand from the same
expansion generation, or one roster declares itself derived from the other in the same
key space with subset membership validated.
Matching key strings across unrelated rosters is coincidence.
Operator flags never alter clause satisfaction: `--continue-on-error` governs whether
the scheduler abandons unrelated work and what verdict the run reports, never whether a
dependency is satisfied.

## Expansions and Closure

A roster-backed fan-out materializes as an **expansion generation** whose closure is a
durable fact: the generation identifier, the producing task’s commit, the roster
fingerprint, the key-space identifier, the key set, uniqueness validation, the
derived-from relation where one exists, and the closure stamp.

A fan-in clause is satisfiable only when the expansion is closed *and* the clause’s
outcome and cardinality condition holds over the closed set.
Without this, an event-driven scheduler has a live premature-barrier bug: at some
instant every visible task is terminal, the clause looks satisfied, and a still-running
producer then reveals more items.
Level-synchronous execution hides this today, because the producing step provably
finished before any consumer starts.
Closure makes that implicit guarantee explicit before the thing providing it is removed.

The empty case follows from the same rule: an empty *closed* roster satisfies `all`
vacuously and fails `any`; an absent or still-materializing roster satisfies neither.
Re-running a roster producer creates a new generation, never a mutation; tasks from the
old generation become historical.

## Attempts, Commits, and Fencing

Three distinct durable records:

```text
TaskRecord    = (task_key, desired_generation, current_attempt, terminal_outcome?)
AttemptRecord = (attempt_id, task_generation, fence_epoch, claim, placement, disposition)
CommitRecord  = (task_generation, attempt_id, validated_manifest, fingerprints, receipts)
```

Attempt history is append-only.
Outputs are staged attempt-privately and become visible only at commit.
At most one commit is accepted per task generation, covering the *complete* output set,
so a crash between two output files cannot leave a half-visible completion.
A commit carries provenance: upstream commit identifiers, input fingerprints, and the
code, configuration, and as-of parameters in force.

Fencing is required, not an optimization, because reclaiming a stale lease does not stop
the previous holder: a worker that was merely slow or partitioned can finish afterwards
and try to publish. A commit succeeds only if the attempt’s fence epoch is still current
and no commit exists for the generation.
A superseded attempt’s ending, *whatever its disposition*, is recorded as history and
nothing more.
On a filesystem this is a create-only commit record under a scheduler-owned
claim, or an atomic rename plus epoch check; on an object store, a generation
precondition. The storage primitive may vary; the semantic requirement does not.

## Inputs: Identity, Reuse, and Evidence

A changed input can mean three different things, and the authored contract names which:
`on_change` on a process input is `record`, `rerun`, or `new_run`.

- **`record`** (the default): the value is execution evidence.
  The change is recorded and the run continues; nothing about it decides reuse.
  A launch timestamp, or the checkout revision a run was launched from, is this.
- **`rerun`**: the value is a reuse input.
  A change invalidates the tasks that consumed it and their descendants, along the same
  dependency mappings scheduling uses, and the run continues.
  A corrected roster, a refreshed dataset, or an as-of value that is a computational
  input rather than a study identity is this.
- **`new_run`**: the value is work identity.
  The scope that binds it holds one value for its whole life, because its task state,
  results, and summaries are stated in terms of it, and a launch that resolves another
  is refused: the new value is a different run.
  Used sparingly; being important does not make a value immutable.

`record` and `new_run` are implemented: a scope’s bound inputs are recorded in
`input-bindings.yaml` when it is first entered and compared at every entry
([input-bindings.yaml](metaproc-design.md#input-bindingsyaml)). `rerun` is part of the
contract model and is not implemented in the shipped engine; a value bound through
`with:` or read by a handler at runtime sits outside the step fingerprint, and
`--from <step> --force` re-executes affected steps.

All three policies preserve provenance.
In the contract model, each attempt references the launch context dispatched to it and
its effective input bindings, and each commit references its producing attempt and the
upstream commits it consumed, so mixing versions inside one run stays legible and old
output is never relabeled with the latest config.
Shipped `TaskAttemptRecord` files record lifecycle facts, dispositions, failure classes,
and step hashes.

## Admission

Readiness is a dependency fact: every clause is satisfied.
Admission is a resource fact: some authority granted capacity, here, now.
They are answered by different components and must not be conflated.

A request is a **claim**, vector-valued from the start even though the local executor
honors concurrency and estimated resident memory.
Each ceiling is scoped to the truth it tracks: host memory per host, shared across every
run on it; provider concurrency and rate per provider-account-model namespace;
politeness per declared resource key; step maxima per authored scope; run budgets as a
durable per-run ledger; operator caps globally and temporarily.

“One pool per run” is not the abstraction.
One *logical scheduler* per run derives readiness; admission authorities sit at their
own scopes; a placement backend chooses where an attempt runs; an executor supervises
it. RunPool remains the local executor and host-admission implementation.

A composite scope holds no slot: child tasks compile under the scope path and enter the
same scheduler and authorities, and only executable child attempts consume capacity.
The alternative, a parent task holding one slot while running a child scheduler,
deadlocks once the pool fills with parents.
Fairness is deterministic: retries first, aging, fair rotation across scopes, and
optional per-step maxima; minimum-slot reservations are omitted without demonstrated
starvation.

## The Resolved Plan

The compiler persists, and resume executes: the static template graph and every explicit
dependency clause, including what each piece of shorthand resolved to and why; each
step’s expansion contract; every expansion record materialized so far; and the semantics
version in force. This is what makes `metaproc plan` meaningful under dynamic width, and
it is what lets `metaproc status` say “waiting for roster `item_roster` generation 2 to
close” instead of a generic pending state.

## Outcomes

A task’s terminal outcome is one of `succeeded | failed | cancelled | skipped(reason)`.
`partial` is **not** a task outcome: it is an aggregate over a step, scope, or run,
alongside `succeeded`, `failed`, `cancelled`, and `incomplete`. Dependency clauses
consume individual task outcomes while operators read aggregates, and conflating them
makes `partial` mean two different things at two altitudes.
Operational labels such as `ready` and `admission_wait` are projections derived from
durable facts, never stored as truth.

## Scope Boundaries

Three contract boundaries are intentionally unspecified in this revision:

- **Quota-namespace defaults:** How provider, account, and model or region compose into
  a default namespace key per adapter.
  Keying solely by execution profile fails in both directions: two profiles can share
  one account quota, and one profile can span regional quotas.
- **Durable-side scale envelope:** The in-memory envelope is confirmed and guarded in
  [arch-execution-model.md](arch-execution-model.md#scale); filesystem metadata load,
  per-task status writes, event-log volume, and resume time at that scale are outside
  the reference model.
- **Threshold cardinality and `group_by`:** Declared on the clause axes in the model and
  not exercised by the reducer.

## What This Design Does Not Include

Kept out on purpose, so the model stays small:

- arbitrary runtime creation of step types or edges
- a general expression language for dependency predicates
- a database-backed workflow service
- speculative preemption or multidimensional bin packing
- any domain primitive in the engine
- minimum-slot reservations without demonstrated starvation
- a second durable scheduler inside the launch library
- opaque nested child runs with independent schedulers
- cross-roster alignment by string coincidence
- mutable roster generations
- status projections treated as truth

The model is small: templates, closed expansions, mapped dependency clauses, task
generations, attempts, commits, admission claims, and effects.
Everything else is projection or policy.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
