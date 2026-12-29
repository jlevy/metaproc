---
title: Metaproc Feature Guide
description: Find the built-in feature and help topic for a workflow task.
---
# Metaproc Feature Guide

Use this table when designing a process or deciding whether a workflow needs a custom
helper. Run `metaproc help <topic>` to read a manual for the installed version.

| What you need | What Metaproc provides | Help topic |
| --- | --- | --- |
| Plan a workflow | Declare steps, dependencies, and outputs in a Markdown process spec. Inspect the resolved graph with `plan` or preview execution with `run-process --dry-run`. | [design](metaproc-design.md) |
| Run or reuse a step | Run a Python handler, shell command, or agent prompt, or record a human acknowledgment. Compose a child process with `uses` and bind its inputs with `with`. | [concepts](metaproc-concepts.md) |
| Read structured documents | Declare `parse` and `as` to load YAML or Markdown frontmatter as a typed value. Use `extract` to select a frontmatter field. | [design](metaproc-design.md), [arch-file-io](arch-file-io-utilities.md) |
| Organize files and pass them between steps | Anchor output paths to `{{run.dir}}`. Bind the consumer’s input to `ref: producer.output`. Use `metaproc.io` for compressed reads, JSONL streams, and atomic writes or copies, and `xflock` for shared-filesystem directory locks. | [design](metaproc-design.md), [artifacts](artifact-catalog.md), [arch-file-io](arch-file-io-utilities.md) |
| Configure an agent | Assemble instructions and evidence in order with `prompt_paths`. Select a profile, model, tools, and timeout for Claude Code, Codex, Gemini, or pi. | [design](metaproc-design.md) |
| Process a roster and gather results | Fan out with keyed `for_each`. Declare a `collect` input with a manifest `path` to gather outcomes. Use `require: finished` when partial results are usable. Linear code steps over the same roster can advance each item as soon as its predecessor finishes with `align: same_key`. | [design](metaproc-design.md), [arch-execution](arch-execution-model.md) |
| Repeat a step or run an optimization loop | Repeat a scalar agent, code, or composite step in the same workspace with `repeat`. Bound passes with `repeat.max_iterations`, `max_duration_s`, or `deadline`; gate looping with `repeat.condition`; archive overwritten files with `preserve_outputs`; and end early via a JSON `until` output. For outer multi-run optimization loops, compare runs across variants or revised specs with `compare-matrix`. | [design](metaproc-design.md#sequential-iterations), [concepts](metaproc-concepts.md) |
| Check a process or its artifacts | Run `check-headers` and `check-handlers` before launch. Use `structure-report` to inspect declared handoffs and `softschema validate` to check an artifact against a registered contract. | [operator](metaproc-operator-reference.md) |
| Resume or recover | Reuse completed work through fingerprints, code input-file and per-item digests, and output checks, or mark scalar leaf steps `reuse_policy: never` to always re-run on resume. Configure retries with backoff (including transient `for_each.retry` code failures), rerun a selected step, run a single item, or inspect and release stale remote `xflock` locks. | [operator](metaproc-operator-reference.md), [arch-execution](arch-execution-model.md) |
| Bound resource use | Set concurrency limits and let RunPool respond to host pressure. Apply spend caps (`--max-spend-usd`, `max_budget_usd`) and failure thresholds to the step modes that support them, and report handler model calls with `StepContext.record_usage`. | [arch-runpool](arch-runpool.md), [operator](metaproc-operator-reference.md), [design](metaproc-design.md) |
| Authenticate or run in the cloud | Check credentials, use a credential pool, or integrate with Secret Manager. GCP Batch can distribute compatible fan-outs across VMs. Mapped child processes run on one host. | [credentials](credential-setup.runbook.md), [cloud-dispatch](cloud-dispatch.runbook.md) |
| Inspect or compare runs | Use `status`, `tail`, and `trace` to inspect attempts and tool calls. Use `operations summary` for timing, retries, and cost, and `compare-matrix` for variants. Metabrowser displays process graphs and resource reports. | [operator](metaproc-operator-reference.md) |
| Extend or test a workflow | Register domain contracts, process rules, and resource readers through plugins. Exercise wiring with offline smoke tests and provider integration with per-adapter smoke tests. | [developer](metaproc-developer-guide.md), [arch-testing](arch-testing.md) |

For example, a document-review process can read a roster from Markdown frontmatter with
`parse`, run one review per document with `for_each`, and give the summary step a
`collect` manifest.
The summary can identify a document that never reached review without
scanning output folders.
The workflow decides whether that gap affects its conclusion.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
