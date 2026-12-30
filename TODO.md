# Metaproc Roadmap

This index stays brief; tbd beads and linked plans hold implementation detail.

## Current Release

The [latest published release](https://github.com/jlevy/metaproc/releases/latest) is
listed on GitHub. See the [changelog](CHANGELOG.md) and
[release notes](docs/project/releases/) for user-facing changes.

## Release Follow-Ups

- **Decide the Gemini `respectGitIgnore` default** (`mp-x1qh`): v0.4.0 shipped
  `respectGitIgnore: False`, so a Gemini step can read ignored files including `.env`.
  Disclosure has landed—the amended [v0.4.0 notes](docs/project/releases/v0.4.0.md)
  carry it, the shipped design doc states it, and subsequent release notes through
  [v0.8.1](docs/project/releases/v0.8.1.md) repeat it as a standing caution—so what
  remains is the behavior question disclosure does not settle: whether reading ignored
  files should become opt-in per step or per profile.

## Active Development

- **Process-tree and host safety** (`mp-bd6v`; umbrella feature `mp-qigc`): incubate a
  standalone `safeproc` package with owned pre-execution supervision and brokerless
  monitoring of existing process trees; add cross-platform host admission and
  containment without a standalone pool; integrate Metaproc’s retained RunPool through
  that boundary; and defer any pool-extraction spike until the seam has operating
  evidence
  ([system plan](docs/project/specs/active/plan-2026-09-01-runpool-host-safety.md),
  [package plan](docs/project/specs/active/plan-2026-09-01-safeproc-local-incubation.md)).

- **Execution stability, operator diagnostics, and flexibility** (`mp-7p3z`): the
  [active plan](docs/project/specs/active/plan-2026-09-10-runpool-execution-followups.md)
  puts prominent, actionable operator diagnostics first (`mp-5les`) and maps the
  review’s six remaining open findings (F4–F5 and F7–F10; F6 closed via `xflock`
  `slots.lock` and atomic `slots.json`, upgraded to `xflock` 0.3.0 `f02` with
  cooperative cancellation in v0.8.1) to implementation owners and acceptance evidence.
  It also owns the mapped-scope follow-ons under `mp-82ls`, `mp-tibt`, and `mp-rrfn`;
  their existing pauses and evidence requirements remain in effect.
  Contract-failure extensions roll up through `mp-d019`: run-wide abort, plugin
  classifiers, and per-kind counts, with
  [design rationale](docs/project/design/contract-failure-primitives.md).

- **Atomic file publication and filesystem-rules compliance** (`mp-ayff`):
  write-contract enforcement (`devtools/check_atomic_writes.py`), `metaproc.io` helpers,
  and lock and host-admission serialization shipped across nine closed children; ten
  behavioral follow-ups remain (live-log compaction safety, `resource-events.jsonl`
  append/replace collision, failed-attempt archive cleanup, symlink bounds, and
  partial-failure exit codes), governed by
  [Write Contracts](src/metaproc/docs/arch-file-io-utilities.md#write-contracts) (no
  standalone plan spec).

- **Model catalog compatibility** (`mp-qmr0`): the
  [follow-up plan](docs/project/specs/active/plan-2026-09-10-model-catalog-followups.md)
  tracks remaining live route and pricing verification (`mp-jnws`) plus five
  catalog-runtime follow-ups after the November and December refreshes closed client
  compatibility (`mp-xgrd`) and retirement migrations (`mp-4w8q`).
  [Catalog maintenance](docs/project/model-catalog-maintenance.md) defines the recurring
  review procedure.

- **Agent operations summary (draft)** (`mp-enxg`): the
  [draft plan](docs/project/specs/active/plan-2026-09-11-agent-operations-summary.md)
  tracks automatic trace extraction, primary-evidence freshness, and run-to-run
  comparison phases beyond the shipped on-disk summary slice (not yet decomposed into
  implementation beads).

## Deferred Quality Ratchets

- **Post-release hardening** (`mp-7kwn`): add PyPI attestations after the reviewed
  action clears the supply-chain cool-off (`mp-s901`), add the checked-JavaScript
  promise-safety overlay when its dependency graph is safe (`mp-608l`), and complete the
  incremental `noImplicitAny` migration (`mp-kptm`).
- **Timing-test cleanup** (`mp-wgax`): replace bounded sleeps only when observed
  flakiness justifies the change; the complete suite and per-test timeouts remain the
  backstops.

## Completed Workstreams

- [Standalone extraction](docs/project/specs/done/plan-2026-07-26-standalone-extraction.md):
  independent public repository, AGPL package, CI, trusted publishing, v0.2.0, and exact
  downstream pin.
- [Focused resource observability](docs/project/specs/done/plan-2026-08-03-focused-resource-observability.md):
  ledger-backed metrics, compatibility reads, budgets, terminal reporting, recovery, and
  browser and CLI projections.
- [Consolidated mapped-scope runtime](docs/project/specs/done/plan-2026-08-25-consolidated-mapped-scope-runtime.md)
  (`mp-0iy8`): `for_each` on a composite step, one recursive execution context, one
  run-owned RunPool for local mapped leaves, and mapped scopes projected through the
  existing plan, status, trace, and pool views.
  Shipped in v0.4.0; its follow-on work is listed under Active Development.
- [Documentation organization](docs/project/specs/done/plan-2026-08-26-documentation-organization.md):
  the shipped documentation set moved into `src/metaproc/docs/`, and `metaproc help`
  grew from 3 topics to 17.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
