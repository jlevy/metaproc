# Architecture: RunPool: Future Work

Backlog extracted from [arch-runpool.md](../../../../src/metaproc/docs/arch-runpool.md),
which ships in the wheel and describes the system as it is.
Where it might go is a project record and lives here.

## Active Design

The
[RunPool host-safety plan](../../specs/active/plan-2026-09-01-runpool-host-safety.md)
owns startup-aware host admission, owned launch, existing-process monitoring,
cross-client containment, macOS and Linux telemetry, and the decision to ship the first
process-safety package without a standalone pool.
Any later pool-extraction evaluation also remains in that plan.
Those decisions are not duplicated here.

## Future Considerations

### Open Questions

- How should the auth-pool-aware classifier interaction be resolved?
  When N parallel orchestrators share a 2-label OAuth pool, the resulting 429 failures
  get misclassified by the `claude-startup-exit-1-silent` known-bug regex due to
  debug-log prepend ordering in
  `metaproc.dispatch.pool_dispatch.classify_failure_for_slot`. See
  [arch-claude-code-harness.md § False-positive classifier pitfall](../../../../src/metaproc/docs/arch-claude-code-harness.md)
  for the diagnostic checklist and fix candidates.
  Cost: 16 items permanent-failed on 2026-05-23 batch; ABORT severity prevented retry.

### Potential Improvements

- Build a stable RSS benchmark for `codex-gpt55` and for Linux hosts (Claude and pi-cli
  on macOS are now sampled; see
  [Per-Adapter RSS Benchmarks](../../../../src/metaproc/docs/arch-runpool.md#per-adapter-rss-benchmarks-macos-2026-05-23)
  in `arch-runpool.md`).
- Revisit `codex-gpt55` host cap using observed RSS and swap-growth data from clean
  runs.
- Add Windows support only after a clear telemetry and process-tree design exists.
- Let one run-owned pool serve execution profiles whose resources differ.
  The pool refuses them, which blocks a process that pins one step to a light profile
  while `--variant` selects a heavier one for the rest, such as a Gemini judge in a
  Claude run. Candidates are per-lane RSS-weighted admission, per-lane concurrency
  ceilings for `max_concurrency_hint`, or re-clamping the memory ceiling to the heaviest
  registered lane’s fresh estimate when that lane joins.
  The refusal covers four resolved values, and a per-lane design has to answer for each:
  the pool ceiling, the host-slot limit (`host_max_concurrency`, which sizes one gate
  for the whole pool), the per-process RSS estimate, and the initial memory budget
  fraction.

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
