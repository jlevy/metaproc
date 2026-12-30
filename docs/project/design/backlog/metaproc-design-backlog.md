# Metaproc Design: Future Work

Backlog extracted from
[metaproc-design.md](../../../../src/metaproc/docs/metaproc-design.md), which ships in
the wheel and describes the system as it is.
Where it might go is a project record and lives here.

## Future Considerations

### Open Questions

- The Plan schema is now at `metaproc:Plan/0.6` (adds reporting-only `resource_budgets`;
  0.5 added `lane_matrix` and `ExecutionLane`). The lane execution model is not yet
  documented in this arch doc.
  [unverified] whether lane-based dispatch is fully integrated into `run-process` or
  still under development.
- `overrides.yaml` (operator escape hatches via `metaproc override`) is referenced in
  the runtime state inventory (`File and Subsystem Inventory`) but not covered in its
  own subsection. The interaction between overrides and the resume/fingerprint system
  (`Resumability and Publication Semantics`) is undocumented.
- Several newer CLI commands (`liveness-watch`, `resume-daemon`, `run-manifest`,
  `softschema`, `trace`) lack design-level documentation in this doc.
  Their operational semantics are only in code docstrings.
- The `codex-cli` adapter section (`Reference Adapters`) is thorough but the Codex
  adapter is relatively new.
  [unverified] whether all described auth modes have been validated end-to-end in
  production cloud runs.

### Potential Improvements

- Extract the per-adapter reference into a separate adapter-catalog doc as the adapter
  count grows, keeping `metaproc-design.md` focused on the contract and wire format.
- Consolidate the cloud execution summary further: much of its content is now covered in
  [arch-cloud-execution.md](../../../../src/metaproc/docs/arch-cloud-execution.md), and
  the duplication creates maintenance burden.
- Document the `dispatch` subsystem (slot coordinator, credential pool) which is
  referenced by the adapter registry but not covered in `metaproc-design.md`. See
  `src/metaproc/dispatch/` for the implementation.

See also [metaproc-design-proposals.md](../metaproc-design-proposals.md) for the
original future-work backlog.

## Optional Workspace/State Surface (Future)

An advanced execution-profile feature, not yet implemented.

```yaml
workspace:
  root: .
  isolation: worktree
  writable:
    - train.py
    - experiments/
  commit_policy: explicit
```

Needed for:

- mutation/evaluation loops
- candidate/incumbent comparisons
- autoresearch-style workflows

<!-- This document follows common-doc-guidelines.md.
See github.com/jlevy/practical-prose and review guidelines before editing.
-->
