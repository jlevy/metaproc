---
title: Reuse Policy and Code Input Digests
description: First-principles design record for Metaproc's two-value reuse_policy (validated_outputs | never), automatic scalar and mapped mode:code item_inputs digests, and why exact_inputs was retired.
date: 2026-12-29
status: active
tracking_bead: mp-69a6
---
# Reuse Policy and Code Input Digests

**Date:** 2026-12-29 **Status:** Active

This record explains why Metaproc uses a two-value `reuse_policy` (`validated_outputs`
and `never`) paired with automatic execution-time input-file digests for `mode: code`
steps, why the earlier `exact_inputs` proposal was retired, and how every step mode and
recovery path behaves on resume.

For the shipped user-facing specification, see
[metaproc-design.md §10.2–10.3](../../../src/metaproc/docs/metaproc-design.md#102-reuse-policy)
and
[metaproc-operator-reference.md](../../../src/metaproc/docs/metaproc-operator-reference.md).

## 1. First Principles: What Makes a Prior Result Stale

When a workflow reruns against the same `RUN_ID`, a previously completed task $T$ with
outputs $O$ can fail to be reusable for four distinct reasons:

1. **Missing or invalid outputs:** $O$ was deleted, corrupted, or fails schema or
   contract validation.
2. **Step definition changed:** the step’s configuration, model, prompt runbook bytes,
   or composite child spec (`uses_path`) changed.
3. **Declared inputs changed:** data $T$ reads changed—for example, a fan-in `collect:`
   manifest reflects new upstream outcomes, a roster row’s bound fields changed, or a
   declared input file’s bytes changed.
4. **External world or explicit operator intent:** $T$ reads state outside declared
   inputs (a live API, clock, database, or external index) or produces a side effect
   (publishing, notifying, stamping a live status summary) that must run fresh on every
   launch.

Metaproc’s resume principle (`metaproc help concepts`, §6.2 principle 7) states that
resume is a normal operating mode and that reuse follows content rather than seals.
Separating reasons (1)–(3) from reason (4) yields two orthogonal mechanisms instead of a
single overloaded caching knob:

- **Automatic, always-on content reuse (`validated_outputs`, the default):** Metaproc
  checks every honest, cheap, non-magical content signal it actually observes—validated
  outputs, `fingerprint_step`, `collected-inputs.yaml`, and execution-time `item_inputs`
  digests for `mode: code` tasks.
- **Explicit always-run opt-in (`reuse_policy: never`):** individual leaf steps whose
  work depends on unmodeled external state declare `never` so resume always re-runs
  them.

## 2. Why `exact_inputs` Was Retired

Earlier design notes sketched a third value, `exact_inputs`, intended for deterministic
code steps. Prototyping `exact_inputs` by hashing a Python handler’s `.py` source file
and authored input files inside `fingerprint_step` exposed five structural defects
(formerly tracked under `mp-gg7r`):

1. **Plan-time versus execution-time mismatch:** `fingerprint_step` is computed at plan
   time (for `metaproc plan`, `deps`, `status`, Metabrowser, and launch snapshots) and
   compared against `result.yaml` at execution time.
   Hashing files written mid-run (such as files inside an upstream directory output)
   guarantees that the plan hash and execution hash disagree, causing Metaproc to reject
   its own valid outputs as `step-mismatch`.
2. **Code execution during read-only inspection:** locating a `module:func` handler’s
   `.py` file imported parent packages during `metaproc plan`, `deps`, `status`, and
   Metabrowser projection, executing arbitrary `__init__.py` code during read-only
   commands and failing on hosts where the handler package is not installed.
3. **False hermeticity:** hashing one handler `.py` file misses imported helper modules,
   installed library upgrades, `.pyc` timestamps, already-imported modules in the same
   process, and environment state.
   A policy named `exact_inputs` promises hermeticity that only a build system (Bazel or
   Nix) can deliver.
4. **Wrong granularity for fan-outs:** folding input bytes into a step-level hash
   invalidates every completed item in a fan-out when one roster row is added or one
   item’s input file changes, and mid-launch edits leave mixed hashes across items.
5. **Cross-host worker divergence:** remote GCP workers hash their own filesystem copy,
   so any minor workspace drift causes infinite re-dispatch and budget spend on resume.

Instead of keeping a misleading policy name or rebuilding Bazel inside Metaproc,
`exact_inputs` is retired and rejected with a clear migration error.
The honest half of its goal—re-running a `mode: code` step when its declared input files
or bound roster fields change—runs automatically at execution time via `item_inputs`
under `validated_outputs`, with zero plan-time hashing and zero module importing.
When a Python handler’s code itself changes, operators explicitly force the affected
subgraph with `--from <step> --force`.

## 3. Execution-Time Code Input Digests (`item_inputs`)

Both **mapped** and **scalar** `mode: code` steps compute `fingerprint_item_inputs`
right before task execution (never at plan time) and persist `item_inputs` in
`result.yaml`:

- **`item_sha256`:** SHA-256 of the task’s bound roster fields (`for_each.bind` plus
  `bind_fields` for mapped steps; empty mapping for scalar steps), with checkout-local
  paths normalized relative to `checkout_root` so resumes from a second checkout of the
  same commit reuse unchanged work.
- **`inputs`:** SHA-256 of each declared regular-file input resolved for that task.

Excluded by contract:

- the fan-out source file itself (adding a row must not re-run existing items);
- the step’s own declared outputs (an in-place updater that both reads and writes a file
  must not self-invalidate);
- `collect:` inputs—including collected fan-in documents materialized by an enclosing
  composite and passed into child steps via `with:`—because `collected-inputs.yaml` owns
  their invalidation by outcome projection rather than volatile attempt logs or error
  text;
- stream inputs and unresolved templates;
- directory contents (recorded as a directory marker only, avoiding full tree walks on
  every resume).

On resume:

- **Mapped `mode: code` items** compare `item_inputs` per item in `_item_task_is_done`
  and re-run only items whose fields or input files changed.
- **Scalar `mode: code` steps** compare `item_inputs` in
  `_maybe_cascade_for_code_inputs` before `_is_step_completed`; a change invalidates the
  step and downstream steps (preserving downstream mapped non-composite item records via
  `keep_downstream_mapped_items=True` so mapped consumers only re-run affected items).
- **Legacy completions** whose `result.yaml` predates `item_inputs`
  (`item_inputs is None`) keep their prior reuse behavior and do not auto-rerun on
  upgrade.

## 4. Two-Value `reuse_policy` Semantics and Behavior Matrix

`ReusePolicy = Literal["validated_outputs", "never"]` is defined once in
`metaproc.models.authored` and shared by `ProcessStep`, `ResolvedStep`, `DefaultsBlock`,
and `StepDetails`. `ProcessDefaults.reuse_policy` allows only `validated_outputs` so
authors cannot accidentally disable resumability process-wide (`--force` on the CLI
handles full reruns).

| Surface | Behavior under `reuse_policy: never` | Rationale |
| --- | --- | --- |
| Scalar `mode: code` or `mode: agent` | Re-runs on every launch even when previously completed; prints `completed earlier; reuse_policy never — running again`. Does not blindly cascade downstream. | Downstream `mode: code` steps (via `item_inputs`) and `collect:` consumers react only when content or outcomes actually change. |
| Scalar `mode: manual` | When re-entering or invalidating a previously `completed` step (including via upstream cascade or `--force`), atomically rotates `manual-ack.yaml` to `manual-ack.yaml.stale`, marks `running`, and waits for a fresh operator acknowledgment. If a previous attempt failed or crashed before completing, any pending `manual-ack.yaml` is preserved. | An approval gate declared `never` must genuinely ask again rather than passing silently on an old acknowledgment, without losing an ack written during crash recovery. |
| Scalar step with `repeat` | Interrupted mid-loop (`resumable_repeat` exists): resumes from the last validated pass. Completed loop (`repeat_finished` is true): declines reuse, invalidates downstream as a replacement loop, and starts fresh from iteration 1. | `reuse_policy` governs reuse of *completed* work, not crash recovery of an unfinished loop. |
| `mode: composite` | Rejected on the composite step itself (`ProcessStep` validation). | Scalar composites already re-enter their child DAG on bare resume; placing `never` on the composite would either be silently inert or unexpectedly force every child. Place `never` on the specific child leaf step(s) instead. |
| `for_each` mapped step | Rejected (`ProcessStep` validation). | Mirrors `repeat`; prevents accidental mass re-billing of large fan-outs on resume. Mapped `mode: code` steps already re-run changed items via `item_inputs`, and `--from <step> --force` forces a full fan-out rerun. |
| Child leaf inside a **scalar** (non-repeated) composite | Supported. Bare resume re-enters the scalar composite, re-runs the `never` leaf, and reuses sibling `validated_outputs` leaves. | Non-repeated scalar composites walk their child DAG on resume. |
| Child leaf inside a **mapped** or **repeated** composite | Rejected both during static launch validation (`viz_loader._load_bundle` for local/`--dry-run`/`plan --format svg\|html`, and `viz_loader.validate_static_composite_specs` for `--cloud`, both skipping `produced_by` children) and at runtime scope entry (`_prepare_composite_scope`). Remedy names the selectable root step (`--from <root> --force`). | Completed mapped-composite item scopes and completed repeated-composite loops are skipped at the parent level without re-entering their child DAG; checking `produced_by` children only at runtime ensures stale generated specs never block `--from <producer> --force`. |
| `metaproc override <step> --satisfied` | Wins over `reuse_policy: never` on bare resume; `--force` overrides both. | Explicit runtime operator intent overrides static spec policy. |
| `--from <downstream>` / `--only <downstream>` | `_verify_ancestors` accepts a previously completed `never` ancestor. | Targeted resumes below an already-completed `never` step remain usable without re-running omitted ancestors. |
| `--dry-run` | Prints `, reuse: never` beside the step’s mode summary. | Surfaces always-run steps before execution. |

### Composing `never` with Automatic Code Input Digests

Consider a live-refresh pipeline:

1. `fetch` (`mode: code`, `reuse_policy: never`) queries an external API and writes
   `snapshot.json`.
2. `transform` (`mode: code`, `reuse_policy: validated_outputs`) declares
   `inputs: { snapshot: { ref: fetch.snapshot } }` and writes `table.yaml`.
3. `analyze` (`mode: agent`, `reuse_policy: validated_outputs`) consumes `table.yaml`.

On resume:

- `fetch` always runs.
- If the external API returned byte-identical `snapshot.json`, `transform` checks
  `item_inputs`, sees identical SHA-256 bytes, and **skips**—so `analyze` also skips
  with zero LLM cost.
- If the external API returned new bytes, `transform` detects `input 'snapshot'`
  changed, invalidates `transform` and `analyze`, re-runs `transform`, and `analyze`
  runs over the updated `table.yaml`.

## 5. Discovery API Cleanup

`discover_items_from_source` previously accepted `reuse_policy: str | None` and checked
`reuse_policy == "validated_outputs"`, silently degrading any other value—including
`"never"`, `"exact_inputs"`, and an internal `"trust_state"` sentinel—to skipping output
validation. It now accepts explicit booleans `validate_outputs: bool = True` and
`skip_completed: bool = True`, eliminating that silent footgun.

## 6. Upgrade and Compatibility Notes

- **Step fingerprints unchanged:** existing `validated_outputs` steps serialize
  identically and keep the exact same `fingerprint_step` hash.
- **Legacy scalar `mode: code` runs:** completed tasks whose `result.yaml` predates
  `item_inputs` stay reused until they run again.
- **Retired specs:** specs declaring `reuse_policy: exact_inputs` or
  `defaults.reuse_policy: never` now fail cleanly at load time with migration guidance
  instead of silently misbehaving.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
