# Project Records

This directory keeps implementation plans, design records, and provenance separate from
the documentation that describes what Metaproc does.
That documentation ships inside the package; see
[README § Documentation](../../README.md#documentation), or run `metaproc help`.

The rule: a document here explains how the project got where it is, or where it might
go. A document that describes the system as it is belongs in `src/metaproc/docs/`, where
it ships.

## Current Work

The [roadmap](../../TODO.md) lists active releases and deferred quality work.
The tbd issue graph holds task-level status and dependencies.
The review follow-ups and draft plans have three active planning entry points alongside
the host-safety plans below:

- [Execution stability, operator diagnostics, and flexibility](specs/active/plan-2026-09-10-runpool-execution-followups.md)
  (`mp-7p3z`)
- [Model catalog compatibility](specs/active/plan-2026-09-10-model-catalog-followups.md)
  (`mp-qmr0`)
- [Agent operations summary](specs/active/plan-2026-09-11-agent-operations-summary.md)
  (`mp-enxg`, draft)

[Model Catalog Maintenance](model-catalog-maintenance.md) defines the recurring evidence
review for accepted model IDs, defaults, lifecycle status, and adapter compatibility.

## Specifications

- Active implementation plans use [`specs/active/`](specs/active/)
- [Completed plans](specs/done/) retain design decisions and rollout evidence

When implementation finishes, update the plan’s status and evidence before moving it
from `active` to `done`. Open follow-up work belongs in the roadmap or a new plan, not
in a completed specification.

## Research

[Research records](research/README.md) preserve measurements, source analysis, and other
evidence used by plans without presenting proposed behavior as part of the shipped
system.

The host-safety record set is divided by subject and update cadence:

- [Agent CLI Startup Memory](research/research-2026-09-01-agent-cli-memory-usage.md)
  owns comparative measurement, client demand, and profile identity.
- [Gemini CLI Project-State Startup Memory](research/research-2026-09-01-gemini-cli-project-state-memory.md)
  owns the controlled session-retention cause, source path, and state-isolation
  contract.
- [Host Memory Accounting and Control](research/research-2026-09-01-host-memory-accounting-and-control.md)
  owns platform gauges and the admission, pacing, and containment model.

Those records feed the
[RunPool Host Safety Envelope](specs/active/plan-2026-09-01-runpool-host-safety.md) and
the narrower
[Safeproc Local Incubation](specs/active/plan-2026-09-01-safeproc-local-incubation.md)
package plan. Consumer-specific incident records and deployment runbooks remain in the
consumer that owns them.

The model-catalog refresh records preserve upstream release evidence, agent CLI pin
audits, and bounded live probe outcomes:

- [Model Catalog and Agent CLI Refresh (2026-12-28)](research/research-2026-12-28-model-and-harness-refresh.md)
- [Model Catalog and Agent CLI Refresh (2026-11-18)](research/research-2026-11-18-model-and-harness-refresh.md)

## Design Records

- [Analysis reference profile](design/metaproc-analysis-profile.md): worked example
  profile from one downstream analysis domain, kept here so the shipped design document
  stays consumer-agnostic.
- [Contract failure primitives](design/contract-failure-primitives.md): the implemented
  foundation and compatibility rationale; remaining work is in the execution plan.
- [Artifact compression](design/artifact-compression.md): the codec model for gzip and
  Zstandard, the two sizes no caller picks by codec, logical-stream identity across
  encodings, and what gates making zstd the write default.
- [Design proposals](design/metaproc-design-proposals.md): the future-work backlog for
  the design doc. Not implemented; not shipped.
- [`design/backlog/`](design/backlog/): per-document future work, one file per shipped
  document that has any.
  Extracted so the shipped documents describe the system as it is.
- Revision histories: the authoring revisions of
  [metaproc-design.md](design/metaproc-design-revisions.md) and
  [arch-cloud-execution.md](design/arch-cloud-execution-revisions.md).
  These are authoring revisions, not releases; for what shipped when, see
  [CHANGELOG.md](../../CHANGELOG.md).

### Revising a Shipped Document

Use `tbd shortcut revise-architecture-doc`, which prompts you to verify content against
current code and then record future work.
Two rules the shortcut does not know about:

1. Future work goes in [`design/backlog/`](design/backlog/), not into the document.
2. A relative link in `src/metaproc/docs/` must resolve inside `src/metaproc/`, or it is
   dead for everyone reading the installed package.
   `devtools/check_shipped_links.py` enforces this.

Bump the **last updated** date in the document’s header to the UTC date when you make
non-trivial changes.
The freshness check converts commit timestamps to UTC so an author’s timezone does not
change the result after a squash merge.

## Architecture Docs

The architecture documents ship in the package and are indexed with their
`metaproc help` topics in [README § Architecture](../../README.md#architecture).

## Releases

[`releases/`](releases/) holds per-release write-ups.
[CHANGELOG.md](../../CHANGELOG.md) is the canonical, complete history; the files here
are the longer-form notes for the releases that have one.

## Provenance

- [Standalone extraction](provenance/extraction.md) records how the public repository
  was derived and verified

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
