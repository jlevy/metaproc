---
title: Contract Failure Primitives
description: Stop flattening what output validation already knows, and let a process declare what a validation failure costs, without the framework learning any domain's vocabulary.
date: 2026-08-20
status: Design record; implemented foundation with extensions tracked in the execution plan
---
# Design: Contract Failure Primitives

**Date:** 2026-08-20

**Status:** Design record.
Phase 1 and part of Phase 2 are implemented.

The [execution plan](../specs/active/plan-2026-09-10-runpool-execution-followups.md)
governs remaining implementation under `mp-d019` and review acceptance `mp-rrkw`. This
record retains the failure primitives, compatibility rationale, and implementation
history. Active scope, checklists, and status belong to that plan and tbd.

## Overview

Before Phase 1, output validation produced structured facts and then discarded them.
`validate_artifact` returned a record naming the failing field, the validator that
refused it, and the value it saw.
Metaproc kept the first such record, formatted it into a sentence, joined it with
semicolons, and stored the result in `StatusRecord.error`, a `str`.

`classify_error` then decided whether a contract failure was worth retrying by testing
whether the words `schema`, `envelope`, or `mismatch` appeared in that string.

Downstream consumers inherited that prose-only channel.
A consumer wanting to know which output failed or which invariant refused it had to
repeat the substring matching.

The implemented foundation preserves structured output failures, makes retry
classification depend on their kind, and fixes the representation bug described below.
The active execution plan tracks the remaining run-abort and classifier/count
extensions.

## Background

This section records the pre-Phase 1 behavior that motivated the implemented foundation.

### The Round Trip Through Prose

The pre-Phase 1 path, in four steps:

1. `validate_artifact` returns `ArtifactValidationResult`, whose `structural.errors` are
   records like
   `{"kind": "schema_violation", "path": ["earnings_date"], "validator": "type", "validator_value": "string", "message": "...", "value": "2026-08-21"}`.
2. `_format_artifact_validation_error` keeps `errors[0]`, discards the rest, and renders
   `f"{contract_id}: {kind}: {message}"`. Two copies of this function exist, in
   `engine/validation.py` and `commands/validate.py`.
3. The strings are joined into `output validation failed: ...` and stored on
   `StatusRecord.error`.
4. `classify_error` substring-matches that string to choose `RETRY` or `FAIL`, per rule
   4 of the retry priority chain.

Step 4 is where the cost becomes concrete rather than aesthetic, because the substring
test reads the whole sentence and the sentence contains the artifact’s filename.

Two declared outputs of one real process, each missing for the same transient reason, an
agent killed before it wrote its file:

```text
output validation failed: schema-manifest.md: file not found                    -> FAIL
output validation failed: source-snapshot.md: file not found                    -> RETRY
```

Identical failures, opposite verdicts, because one filename contains `schema`. The
comment above the rule states the intent exactly, that missing files are transient and
worth retrying while structural mismatches are not, and the implementation could not
honour it, because by the time it runs, the fact that distinguishes the two cases is
gone.

Substring matching is the right tool one layer down and the docstring in
`engine/retry.py` says why: a subprocess is opaque, its exit code is always 1, so the
error string is the only signal there is.
Contract validation is the opposite case.
The framework held the structured record and chose to flatten it.

### What a Consumer Had to Build

A pipeline needed three things from a finished run: which artifacts were
contract-checked, which invariant refused a failing one, and whether any failure of a
kind that should stop the run had occurred.
None was reachable, so it built a tool that re-walks the finished tree, maps filenames
to contracts from a hand-maintained table, and classifies failures by pattern-matching
error text.

The design tests in
[process-framework-theory.md](../../../src/metaproc/docs/process-framework-theory.md)
name this outcome:

> A workflow forced to answer “no” by building its own coordinator on top of the
> framework is the signal that the framework, not the workflow, needs the change.

Each part of that tool is a symptom.
The table duplicates what the process spec already declares.
The re-walk exists because nothing aggregates from run state.
The regular expressions exist because the record is prose.

### The Bug Underneath the Largest Failure Class

One pipeline measured 504 artifacts against their contracts and found 12 failures, of
which **8 were one representation defect** and none was a data problem.

The structural pass validates the parsed document.
The JSON Schema compiled from a pydantic model describes the serialized form.
A `date` field is `type: string` in the schema, but YAML parses an unquoted `2026-08-21`
into a `datetime.date` before validation sees it.
Reproduced against a registered contract, same field, same value, two representations:

```text
record: {earnings_date: "2026-08-21"}   no structural error
record: {earnings_date: 2026-08-21}     schema_violation, validator "type":
                                        value datetime.date(2026, 8, 21) is not of type 'string'
```

Both are valid input to the model and mean the same thing.
No author can fix this except by remembering to quote, which YAML does not enforce.
Across the 40 contracts registered in that environment, 24 fields are `date` or
`datetime` typed, and 39 of the 40 run a real structural pass rather than skipping it,
so the exposure is broad rather than incidental.

## Design

### Where the Layer Boundary Falls

`metaproc-design.md` (“QA and Validation”) already draws it: QA is a domain concern, and
check taxonomies, severity models, and report formats stay in the domain layer.
Nothing here disturbs that.

The clause worth stating explicitly, because it is what makes this proposal compatible
with “QA and Validation” rather than an exception to it:

> **The framework owns what a failure does to execution.
> The domain owns what a failure means.**

Execution outcomes are the framework’s business because only the framework can perform
them. Severity, ownership, and taxonomy are the domain’s, and the framework should be
unable to read them even when it stores them.

The temptation is to learn one consumer’s three failure classes and give them flags.
That fits one pipeline and misfits the next.

### Primitive 1: Keep the Record

`StatusRecord.error` stays as written, so every existing reader keeps working.
Beside it, a structured list:

```python
class OutputFailure(BaseModel):
    output: str                       # the declared output name
    path: str                         # rendered artifact path
    contract: str | None              # contract id, when one was declared
    kind: Literal["missing", "empty", "unreadable", "structural", "semantic"]
    invariant: str | None             # the validator that refused it
    location: str | None              # path within the document
    message: str                      # human text, unchanged
```

This is not a new vocabulary.
`invariant`, `location`, and `message` are softschema’s `validator`, `path`, and
`message` carried through unchanged.
`kind` subdivides an existing category rather than adding one:
`FailureClass.INVALID_OUTPUT` already aggregates into `FailureCounts` and surfaces in
`pool status`, as a single undifferentiated bucket.
These are the distinctions `validate_item_outputs` already draws internally and discards
on the way out, plus `unreadable`, which softschema reports as `outcome: "input_error"`
and metaproc currently does not distinguish.

The framework makes no judgement beyond `kind`, and makes that one from facts it already
has.

### Primitive 2: Make the Existing Retry Rule Declarative

Rule 4 of the retry chain is already a policy about contract failures.
It is hardcoded, and it is expressed as a substring test over a sentence.
With structured failures it can be expressed over the facts, and a process can state its
own:

| action | meaning |
| --- | --- |
| `fail` | fail the step. Today’s behaviour, and the default. |
| `retry` | fail the step and re-run it, subject to the existing retry policy. |
| `fail_run` | fail the step and stop the run. For failures that recur across every item. |

Two of the three are `RetryVerdict` today.
Only `fail_run` is new, and the concepts doc already contemplates it: an option
governing whether a run aborts on failure may change the run’s verdict, provided it
never changes whether a dependency counts as satisfied.

The field is `on_invalid`, not `on_failure`, because a step already has an `on_failure`
and it answers a different question: whether *this* step runs when an *upstream* step
failed. That is the consumer’s side of an edge.
This is what a step’s own output failing its contract costs.
Two policies, two owners, two names.

Declared per output, keyed by kind, contract, or invariant, matched most-specific-first:

```yaml
outputs:
  segment_summary:
    schema: "example:SegmentSummary/v1"
    on_invalid:
      missing: retry              # the agent died before writing; another attempt may work
      structural: fail_run        # a representation defect recurs across every item
```

A process that wants richer logic registers a classifier through the existing plugin
registry, receiving the `OutputFailure` and returning an action plus an optional label
the framework stores and never reads.
That label is where a domain’s taxonomy lives, on the domain’s side of the QA boundary.

Omitting `on_invalid` preserves rule 4’s current behaviour, expressed over `kind`
instead of substrings, which also repairs the filename sensitivity shown above.

### What This Deliberately Does Not Add

**No `continue` action.** “Record the failure and treat the step as complete” looks like
a fourth action and is not, because it answers a consumer’s question on the producer’s
behalf. Whether a failed upstream task blocks a downstream one is the **requirement**
axis of a dependency clause, and the concepts doc is explicit that requiring success and
requiring completion are different, legitimate statements that belong to the edge.
Putting it on the producing output forces one answer for every consumer of that output.

Metaproc already has a coarse form of that axis.
A step’s `on_failure: continue` runs that step even when an upstream one failed, and
`propagate_failure` honours it by excluding it from the blocked set.
What is missing is per-edge granularity, cardinality, and outcome descriptors for the
consumer, which is design test 5. Adding `continue` to the producer would duplicate an
existing mechanism at the wrong grain instead of fixing its grain.

**No handling for domain verdicts.** An artifact whose own data contradicts a claim it
makes is not a contract failure to be stepped over.
The concepts doc settles the case directly: domain verdicts, such as an item
legitimately having no answer, are successful outputs, not failures.
The answer is contract design, giving the shape an explicit representation for a refusal
or an empty result, so the verdict propagates as data and stays visible in aggregation.
That is available today and needs nothing from this proposal.

### The Bug: Normalize Representation Before the Structural Pass

Before validating a parsed document against a schema compiled from the serialized form,
convert values whose Python type has an unambiguous serialized form, meaning `date`,
`datetime`, `time`, `Decimal`, and `UUID`, to that form.
One place, every contract, no configuration.

This is correctness, not an extension point.
A document and the schema describing it should not disagree about what a date is.

### The Same Bug on the Write Side

Read-time normalization makes a *run* fair: validation judges the document the schema
describes. It does nothing for the artifact on disk, which is published and read by
consumers that do not run metaproc’s normalizer.

A YAML plain scalar carries no type marker, so an agent hand-writing frontmatter has no
serializer in the path to quote a brand genuinely named `1850`, and it arrives as an
integer.
The counterpart pass, `engine/schema_conform.py`, validates the payload with the
contract’s own model, acts only on pydantic’s `string_type` verdict, and replaces those
scalars with their own source text through the round-trip serializer.
Borrowing the model rather than reading the generated JSON Schema is what keeps the two
from drifting: there is no second opinion about types kept in the pass.

One direction only, and scoped to agent-authored outputs for the same reason the YAML
repair pass is: a code handler emitting the wrong type has a real bug that conforming
would hide.

The two layers overlap on dates by design.
They answer different questions -- “is this run fair?”
and “is this artifact right?”
-- and only the second outlives the run.
See
[Agent-Artifact Repair Passes](../../../src/metaproc/docs/metaproc-design.md#agent-artifact-repair-passes)
for the pipeline and the scoping rule.

### What Falls Out

Aggregation already exists and gains resolution: `FailureCounts` can subdivide
`invalid_output` by `kind` without a new surface.
“Re-run what failed its contract” becomes a predicate over run state rather than a new
mode. Neither needs a primitive.

## Goals

- A consumer can ask which output failed, against which contract, and which invariant
  refused it, without parsing prose.
- Two identical failures receive the same retry verdict regardless of the artifact’s
  filename.
- A process can declare that some contract failures stop a run, without the framework
  knowing why.
- A document and the schema describing it agree about representation.
- A published artifact says the types its contract asks for, for readers who never see
  the run.
- A process that declares nothing is unaffected.

## Non-Goals

- Learning any domain’s failure taxonomy.
  The framework stores a label and never reads one.
- Repairing artifacts.
  Correcting a claim an artifact’s own data contradicts is domain knowledge and stays
  with the domain.
- Replacing `StatusRecord.error`. It stays as written so existing readers keep working.
- Fan-in requirement policy.
  It is the right home for tolerating failures and it is a separate change.

## Implementation Plan

### Phase 1: Preserve the Failure, and Fix the Representation Bug

- [x] Add `OutputFailure` to `src/metaproc/models/runtime.py` and an
  `output_failures: list[OutputFailure]` field on `StatusRecord`, defaulting to empty.
- [x] Change `validate_item_outputs` in `src/metaproc/engine/validation.py` to return
  `list[OutputFailure]`, with a thin adapter preserving the current `list[str]` for
  existing callers. Keep every error, not `errors[0]`.
- [x] Collapse the two copies of `_format_artifact_validation_error` into the adapter.
  `check_artifact_contract` is the single check now, so `metaproc validate` and the step
  boundary cannot disagree about an artifact.
- [x] Normalize `date`, `datetime`, `time`, `Decimal`, and `UUID` in the parsed document
  before the structural pass.
- [x] Carry the structured failures through every `mark_failed_at` call site that
  records an output validation failure: `run_process.py`, `run_step.py`, and both paths
  in `run_parallel.py`, including the agent pool that fan-out agent steps run on.
- [x] Re-express retry rule 4 over `kind` rather than substrings, preserving its
  documented intent, and test that a missing output retries whatever its filename
  contains.
- [x] Test that a quoted and an unquoted date both validate, and that a genuine type
  error still fails.

### Phase 2: Let a Process Declare What a Failure Costs

- [x] Add `on_invalid` to `IOSpec` in `src/metaproc/models/authored.py`, keyed by
  `kind`, contract id, or invariant name, defaulting to rule 4’s behaviour.
- [x] Honour it where output validation is checked.
  A clause is read from the output that failed, so a sibling’s declaration never governs
  it.
- [x] Feed the latest structured failures into the next agent prompt when the default
  kind policy or an `on_invalid` override selects a retry.
  Fan-out and non-fan-out paths use the same correction section; transport failures
  never synthesize or replace validation feedback.
  Attempt-numbered prompt snapshots preserve the exact correction section sent to each
  launch.
- Run-wide `fail_run` is pending (`mp-cl0d`; review acceptance `mp-rrkw`). It currently
  fails the item permanently, exactly as `fail` does; `requires_run_abort` reports the
  declaration and is the seam a coordinator-level abort attaches to.
  Use one run-owned abort decision to prevent new launches, cancel and drain active
  siblings, and preserve the initiating cause and output evidence.
  Cover nested scopes and define the interaction with tolerant fan-in and
  `continue_on_error`.
- Pending: allow a plugin to register a classifier receiving an `OutputFailure` and
  returning an action and an optional label; store the label on the record (`mp-3uaf`).
- Pending: subdivide `invalid_output` in `FailureCounts` by `kind`, and group by label
  where one is present (`mp-m4vi`).
- [x] Test action classification and retry behavior, and that a process declaring
  nothing behaves exactly as before.
  Run-wide abort behavior remains in `mp-cl0d`.

### Compatibility Notes

Routing every format through `validate_artifact` changed how a non-frontmatter output is
read.
It used to be loaded straight into the contract’s model, so the document root *was*
the model, and the enveloped reading would have refused every artifact written that way.
A root that does not already carry the contract’s envelope key is wrapped, so both
spellings validate.

What does change: a contract id that resolves to nothing now fails the output instead of
passing silently, on every format rather than only `frontmatter-md`.

## Testing Strategy

A consumer’s corpus is the reference set: 504 real artifacts, 12 failures across 5
invariants, 8 of them the date defect.
After Phase 1 the 8 pass, the other 4 keep failing with `kind` and `invariant`
populated, and the missing-output retry verdict no longer depends on the filename.

A process declaring no `on_invalid` produces the same state as before, with three
exceptions: the retry verdicts rule 4 was already getting wrong, a failed task now
carrying `output_failures` beside its unchanged `error`, and the contract-resolution
change in Compatibility Notes above.
That regression is the one that matters most, because every existing process is that
case.

## Open Questions

- Is `fail_run` reachable cleanly from inside per-item validation, or does it need to
  surface through the coordinator?
  Per-item validation can *detect* it, and does; performing the abort needs the
  coordinator, which is why the declaration is currently readable and inert.
- Should the normalization list be fixed or extensible?
  Fixed is simpler and covers the observed defect; extensible invites a domain to
  normalize its way out of a real disagreement.
- Should `skipped_reason` be preserved too?
  Both softschema passes report why they were skipped, which is what distinguishes a
  contract that is enforced from one that is merely declared.
  A consumer has already rebuilt this by inspecting the registry, which is the same
  signal as the tool described above.

## References

- [process-framework-theory.md](../../../src/metaproc/docs/process-framework-theory.md),
  for the requirement axis, the two-axis failure model, and the design tests cited here.
- [QA and Validation](../../../src/metaproc/docs/metaproc-design.md#qa-and-validation)
  for the layer boundary and
  [Retry System](../../../src/metaproc/docs/metaproc-design.md#retry-system) for the
  retry chain this makes declarative.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
